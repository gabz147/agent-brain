"""The one hook gate for every agent: session start, write guard, write check and the Stop checkpoint request.

Stop uses the agent's transcript when it has a readable one (Claude Code) and otherwise a turn log fed by the
post-tool hook plus cheap git and vault deltas. Every entry point fails open. A request never claims capture:
only a verified receipt does.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from vault_core import (DEFAULT_AUTOMATION, HERE, SCHEMA, Vault, VaultError, append_jsonl, atomic_json, file_lock,
                        frontmatter, is_daily, iso_normalize, now, read_text, sha, validate)

PREFIX = "Vault checkpoint requested for session "
WINDOW_MS = 10 * 60 * 1000  # one request per session per ten minutes
TEXT_CHARS, TOOL_EVENTS = 1500, 5  # a long answer counts only beside real tool use
MTIME_FALLBACK_SECONDS = 10
TURNLOG_DAYS = 7


def _resolve_workspace_entry(entry):
    if not isinstance(entry, str) or not entry.strip():
        return None
    raw = entry.strip()
    if raw.lower().startswith("file://"):
        import urllib.parse
        import urllib.request

        parsed = urllib.parse.urlparse(raw)
        path_part = urllib.request.url2pathname(parsed.path or "")
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return f"//{parsed.netloc}{path_part}"
        return path_part or None
    return raw


def _workspace_from_payload(payload):
    paths = payload.get("workspacePaths")
    if not isinstance(paths, list):
        return None
    resolved = [p for p in (_resolve_workspace_entry(item) for item in paths) if p]
    for candidate in resolved:
        try:
            if Path(candidate).is_dir():
                return str(Path(candidate).resolve())
        except OSError:
            continue
    return resolved[0] if resolved else None


def _antigravity_transcript_state(transcript_path, max_lines=32):
    """'user' when the head has a USER_EXPLICIT USER_INPUT, 'subagent' when steps exist without one, else 'unknown'."""
    if not transcript_path:
        return "unknown"
    parsed_steps = 0
    try:
        with Path(transcript_path).open("rb") as handle:
            for _ in range(max_lines):
                raw = handle.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n") and len(raw) > 4 * 1024 * 1024:
                    continue
                if not raw.strip():
                    continue
                try:
                    step = json.loads(raw)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(step, dict) or ("type" not in step and "step_index" not in step):
                    continue
                parsed_steps += 1
                kind = re.sub(r"^CORTEX_STEP_TYPE_", "", str(step.get("type") or ""))
                source = re.sub(r"^CORTEX_STEP_SOURCE_", "", str(step.get("source") or "")) if step.get("source") is not None else None
                if kind == "USER_INPUT" and source in (None, "", "USER_EXPLICIT"):
                    return "user"
    except OSError:
        return "unknown"
    return "subagent" if parsed_steps > 0 else "unknown"


def _is_antigravity_subagent(payload):
    """Subagents share workspace hooks under their own conversationId; only the user's conversation recalls or checkpoints."""
    parent = payload.get("parentConversationId")
    if isinstance(parent, str) and parent.strip():
        return True
    tx_state = _antigravity_transcript_state(payload.get("transcript_path") or payload.get("transcriptPath"))
    if tx_state == "user":
        return False
    if tx_state == "subagent":
        return True
    last_input = payload.get("lastUserInput")
    return isinstance(last_input, str) and not last_input.strip()


def _normalize_payload(payload):
    """Map camelCase Antigravity hook payloads onto the canonical snake_case fields without dropping originals."""
    if not isinstance(payload, dict):
        raise TypeError("Hook payload must be a JSON object")
    ag_keys = ("conversationId", "transcriptPath", "modelName", "continuationActive", "toolCall",
               "parentConversationId", "workspacePaths", "lastUserInput")
    if not any(k in payload for k in ag_keys):
        return payload
    data = dict(payload)
    if not data.get("session_id") and data.get("conversationId"):
        data["session_id"] = data["conversationId"]
    if not data.get("transcript_path") and data.get("transcriptPath"):
        data["transcript_path"] = data["transcriptPath"]
    if not data.get("cwd"):
        ws = _workspace_from_payload(data)
        if ws:
            data["cwd"] = ws
    if not data.get("model") and isinstance(data.get("modelName"), str):
        model = data["modelName"].strip()
        if model and model.lower() != "auto":
            data["model"] = model
    if "stop_hook_active" not in data and "continuationActive" in data:
        data["stop_hook_active"] = bool(data["continuationActive"])
    tool_call = data.get("toolCall")
    if isinstance(tool_call, dict):
        if not data.get("tool_name") and tool_call.get("name"):
            data["tool_name"] = tool_call["name"]
        if not data.get("tool_input") and isinstance(tool_call.get("args"), dict):
            data["tool_input"] = tool_call["args"]
    return data


def _key(agent, payload):
    from vault_sources import source_key

    payload = _normalize_payload(payload)
    session = payload.get("session_id")
    return (source_key(agent, str(session)), str(session)) if session else (None, None)


def _stamp(value):
    try:
        stamp = dt.datetime.fromisoformat(iso_normalize(value))
        return stamp if stamp.tzinfo else stamp.astimezone()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def git_fingerprint(cwd):
    """HEAD, remote-tracking refs and the dirty-file count; never hashes file contents."""
    try:
        cwd = Path(cwd).resolve()
        if cwd == Path(cwd.anchor) or cwd == Path.home().resolve():
            return "unavailable"
        def git(*args):
            result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=5)
            return result.stdout if result.returncode == 0 else None
        head = git("rev-parse", "HEAD")
        if head is None:
            return "none"
        remotes = git("for-each-ref", "--format=%(objectname)", "refs/remotes") or ""
        status = git("status", "--porcelain") or ""
        return f"{head.strip()}:{sha(remotes.encode())[:12]}:{len([l for l in status.splitlines() if l.strip()])}"
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):  # RuntimeError: Path.home() with no HOME
        return "unavailable"


def patch_paths(command):
    """Files an apply_patch envelope adds, updates, deletes or moves to."""
    return re.findall(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+?)\s*$", str(command or ""), re.M)


def written_paths(payload, extractors):
    """Paths a post-tool payload names, by the manifest's extractors (dotted keys, `[]` for lists, `apply_patch:` envelopes)."""
    found = []
    for extractor in extractors or []:
        patch = extractor.startswith("apply_patch:")
        keys = (extractor.split(":", 1)[1] if patch else extractor).split(".")
        values = [payload]
        for key in keys:
            many = key.endswith("[]")
            key = key[:-2] if many else key
            values = [v.get(key) for v in values if isinstance(v, dict)]
            if many:
                values = [item for v in values if isinstance(v, list) for item in v]
        for value in values:
            if isinstance(value, str) and value:
                found.extend(patch_paths(value) if patch else [value])
    cwd = Path(payload.get("cwd") or ".")
    return list(dict.fromkeys(str(p if Path(p).is_absolute() else cwd / p) for p in found))


def scratch(path, cwd):
    """A throwaway write: in a scratchpad folder, or under the system temp dir while the session works elsewhere."""
    try:
        path, cwd, temp = Path(path).resolve(), Path(cwd).resolve(), Path(tempfile.gettempdir()).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    if any(part.lower() == "scratchpad" for part in path.parts):
        return True
    return temp in path.parents and not (cwd == temp or temp in cwd.parents)


def recent_vault_writes(vault, seconds=MTIME_FALLBACK_SECONDS):
    """Markdown notes modified in the last few seconds, for payloads that name no path."""
    cutoff = time.time() - seconds
    recent = []
    for path in vault.root.rglob("*.md"):
        try:
            if ".obsidian" not in path.parts and path.stat().st_mtime >= cutoff:
                recent.append(str(path))
        except OSError:
            continue
    return recent


def turnlog_path(vault, key):
    return vault.state / "turnlog" / (key + ".jsonl")


def turnlog_events_since(vault, key, covered):
    """Read each complete event independently; a torn row must not hide later work."""
    log = turnlog_path(vault, key)
    if not log.exists():
        return
    with log.open("rb") as lines:
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            at = _stamp(row.get("at"))
            if at and (covered is None or at > covered):
                paths = row.get("paths")
                row["paths"] = [p for p in paths if isinstance(p, str) and p] if isinstance(paths, list) else []
                yield row


def gate_path(vault, key):
    return vault.state / "gate" / (key + ".json")


def python_command():
    """The interpreter name an agent can type: `python` or `python3` when on PATH, else this interpreter's quoted path."""
    for name in ("python", "python3"):
        if shutil.which(name):
            return name
    return f'"{sys.executable}"'


def session_line(agent, payload, transcript_adapter=None):
    """The checkpoint identity of this session, so the agent never has to search for its own transcript."""
    session = payload.get("session_id")
    if not session:
        return ""
    flags = f"--source {agent} --session {session}"
    transcript, model = payload.get("transcript_path"), payload.get("model")
    if transcript and transcript_adapter:
        flags += f' --transcript "{transcript}"'
    elif model:
        flags += f" --model {model}"
    return "This session's checkpoint flags: " + flags


def mark_seen(vault, agent):
    """Remember that this agent's hooks really run; hygiene reports installed hooks that never did."""
    path = vault.state / "hooks-seen.json"
    try:
        seen = json.loads(read_text(path))
    except (OSError, ValueError):
        seen = {}
    last = _stamp(seen.get(agent))
    if last is None or (now() - last).total_seconds() > 86400:
        seen[agent] = now().isoformat()
        atomic_json(path, seen)


def session_start(vault, agent, payload, transcript_adapter=None):
    """Record the session's git baseline once and prune old per-session state; return the brief for the agent's context."""
    from vault_recall import session_brief
    try:
        mark_seen(vault, agent)
    except Exception:
        pass
    key, _ = _key(agent, payload)
    if key:
        path = gate_path(vault, key)
        state = json.loads(read_text(path)) if path.exists() else {}
        if "baseline_git" not in state:
            state.update(baseline_git=git_fingerprint(payload.get("cwd") or "."), baseline_at=now().isoformat())
            atomic_json(path, state)
        cutoff = time.time() - TURNLOG_DAYS * 86400
        for folder, pattern in (("turnlog", "*.jsonl"), ("gate", "*.json"), ("requested", "*.json"),
                                ("locks", "*.gate.lock"), ("locks", "*.receipt.lock"), ("locks", "*.checkpoint.lock")):
            for old in (vault.state / folder).glob(pattern) if (vault.state / folder).is_dir() else []:
                try:
                    if old.stat().st_mtime < cutoff and old != path:
                        old.unlink()
                except OSError:
                    pass
    line = session_line(agent, payload, transcript_adapter)
    return session_brief(vault, HERE) + ("\n" + line if line else "")


def _clean_win_part(part):
    """Strip NTFS Alternate Data Stream suffixes (`::$DATA`) and Win32 trailing dots/spaces."""
    return part.split(":", 1)[0].rstrip(". ")


def pre_tool(vault, payload, extractors, config=None):
    """Refusal text when a file tool is about to write a vault note or Obsidian plugin directly, else ''.

    Only the controller checks the hash, snapshots, signs and timestamps a note, and only it keeps old daily
    sessions immutable; the post-tool check can report a bad write but cannot undo it."""
    if ((config or {}).get("hooks") or {}).get("direct_writes") == "allow":
        return ""
    refused, plugins = [], []
    for value in written_paths(payload, extractors):
        try:
            relative = Path(value).resolve().relative_to(vault.root)
        except (OSError, RuntimeError, ValueError):
            continue  # outside the vault
        clean_parts = tuple(_clean_win_part(part) for part in relative.parts)
        lower_parts = tuple(part.lower() for part in clean_parts)
        if len(lower_parts) >= 2 and lower_parts[0] == ".obsidian" and lower_parts[1] in ("plugins", "community-plugins.json"):
            plugins.append("/".join(clean_parts))
            continue
        if clean_parts and clean_parts[-1].lower().endswith(".md") and not any(part.startswith(".") for part in clean_parts):
            refused.append("/".join(clean_parts))
    messages = []
    if refused:
        messages.append(
            "Direct write to a vault note refused: " + ", ".join(refused) + ". Vault notes change only through the shared controller, "
            "which checks the hash, snapshots, signs and timestamps them. Write {\"operations\": [...]} to a scratch file and run "
            f'{python_command()} "{HERE / "vaultctl.py"}" commit --model <runtime model id> --reason "<change>" --input <file> '
            "(a daily session: checkpoint). The Contract's Shared writer section has the format."
        )
    if plugins:
        messages.append(
            "Direct write to Obsidian plugin files refused: " + ", ".join(plugins) + ". "
            "Plugin code and community-plugins.json inside .obsidian/ require explicit user action outside vault hooks."
        )
    return ("\n".join(messages) + "\n") if messages else ""


def post_tool(vault, agent, payload, extractors, shell_log=False):
    """Validate vault notes the tool wrote and append the write to the turn log; returns feedback text or ''."""
    paths = written_paths(payload, extractors)
    tool = str(payload.get("tool_name") or "")
    command = (payload.get("tool_input") or {}).get("command") if isinstance(payload.get("tool_input"), dict) else None
    durable = False
    if tool == "Bash" and isinstance(command, str):
        if not shell_log:
            return ""
        from vault_hooks import durable_command

        durable = any(durable_command(piece) for piece in re.split(r"[;\n]|&&|\|\|", command) if piece.strip())
    elif not paths:
        paths = recent_vault_writes(vault)
    key, _ = _key(agent, payload)
    writes = [p for p in paths if not scratch(p, payload.get("cwd") or ".")]
    if key and (writes or tool == "Bash" or paths):
        append_jsonl(turnlog_path(vault, key), {"at": now().isoformat(), "tool": tool[:60], "paths": writes[:50],
                                                "durable": durable}, vault.state)
    violations = []
    for value in paths:
        try:
            path = vault.path(value)
        except VaultError:
            continue  # outside the vault, not Markdown, or frozen: out of scope
        if not path.is_file():
            continue
        text = read_text(path)
        problems = validate(text, path)
        if not problems:
            fields, _ = frontmatter(text)
            if fields.get("updated_by") in SCHEMA["legacy_signatures"]:
                problems.append("This new write needs the actual runtime model signature; historical body tags must stay unchanged")
        if not problems and is_daily(path):
            from vault_hygiene import daily_structure
            problems = daily_structure(text, path)
        violations.extend(str(path) + ": " + problem for problem in problems)
    if violations:
        return "Vault validation failed:\n" + "\n".join(violations) + "\nUse the shared controller to prepare a valid targeted correction.\n"
    return ""


def controller_commits_since(vault, since):
    """Count completed non-checkpoint transactions for this vault, not attempts or copied manifests."""
    count = 0
    if not vault.backups.is_dir():
        return 0
    cutoff = since.timestamp() if since else 0
    for entry in os.scandir(vault.backups):
        try:
            # Directory mtime is only a cheap prefilter. Allow for coarse filesystem clocks.
            if not entry.is_dir(follow_symlinks=False) or entry.stat().st_mtime < cutoff - 2:
                continue
            path = Path(entry.path) / "manifest.json"
            if path.is_symlink() or not path.is_file():
                continue
            manifest = json.loads(read_text(path))
            if (not isinstance(manifest, dict) or manifest.get("status") != "committed"
                    or manifest.get("root") != str(vault.root) or manifest.get("transaction_id") != entry.name
                    or not isinstance(manifest.get("files"), list) or not manifest["files"]):
                continue
            completed = _stamp(manifest.get("completed_at"))
            reason = manifest.get("reason")
            if (completed and (since is None or completed > since) and isinstance(reason, str)
                    and reason.strip() and not reason.startswith("Capture ")):
                count += 1
        except (OSError, ValueError):
            continue
    return count


def stop(vault, agent, payload, current_ms=None, directory=DEFAULT_AUTOMATION, transcript_adapter=None):
    """The checkpoint request text when this session has an unrecorded delta, else ''."""
    from vault_hooks import transcript_delta
    from vault_sources import verified_receipts

    payload = _normalize_payload(payload)
    if os.environ.get("VAULT_AUTOMATION") == "1" or payload.get("stop_hook_active"):
        return ""
    if transcript_adapter == "antigravity-jsonl" and _is_antigravity_subagent(payload):
        return ""
    reason = payload.get("terminationReason")
    if isinstance(reason, str) and reason and reason != "NO_TOOL_CALL":
        return ""
    directory = Path(directory)
    toggle = directory / "automation-state.json"
    if toggle.exists():
        state = json.loads(read_text(toggle))
        if state.get("paused") and state.get("scope") == "all":
            return ""
    key, session = _key(agent, payload)
    if not key:
        return ""
    current_ms = current_ms if current_ms is not None else int(time.time() * 1000)
    # A readable transcript is the precise evidence. Without one (no adapter, a missing file, a turn with no
    # human boundary) the turn log and git deltas decide, and the request asks for an attested checkpoint.
    turn = None
    transcript = payload.get("transcript_path")
    if transcript and transcript_adapter in ("claude-jsonl", "antigravity-jsonl"):
        provider = "antigravity" if transcript_adapter == "antigravity-jsonl" else "claude"
        try:
            turn = transcript_delta(vault, session, transcript, current_ms, provider=provider, cwd=payload.get("cwd"))
        except OSError:
            turn = None
    path = gate_path(vault, key)
    with file_lock(vault.state / "locks" / (key + ".gate.lock"), timeout=0.2):
        state = json.loads(read_text(path)) if path.exists() else {}
        if turn is not None:
            if not turn["substantive"]:
                return ""
            same_turn = state.get("turnKey") == turn["turn_key"]
            # Never twice for the same unrecorded delta; a later delta of the same turn waits out the window.
            # A new human turn is always asked for: it is new work, not a repeat.
            if same_turn and (state.get("through") == turn["through"] or current_ms - state.get("lastFiredMs", 0) < WINDOW_MS):
                return ""
            # Persist only the loop guard; this does NOT claim capture.
            state.update(turnKey=turn["turn_key"], through=turn["through"], lastFiredMs=current_ms)
            atomic_json(path, state)
        else:
            receipts = verified_receipts(vault, agent, session)
            covered = max((s for s in (_stamp(r.get("at")) for r in receipts) if s), default=None)
            fingerprint = git_fingerprint(payload.get("cwd") or ".")
            if covered and state.get("ack_at") != covered.isoformat():
                # A receipt landed since the last look: the work so far is recorded.
                state.update(ack_at=covered.isoformat(), ack_git=fingerprint)
            reference = state.get("ack_git") or state.get("baseline_git")
            if reference is None:
                state.update(baseline_git=fingerprint, baseline_at=now().isoformat())
                reference = fingerprint
            events = list(turnlog_events_since(vault, key, covered))
            since = covered or _stamp(state.get("baseline_at"))
            commits = controller_commits_since(vault, since)
            git_changed = "unavailable" not in (fingerprint, reference) and fingerprint != reference
            text = len(str(payload.get("last_assistant_message") or ""))
            work = [row for row in events if row.get("paths") or row.get("durable")]
            substantive = bool(work or commits or git_changed or (text >= TEXT_CHARS and len(events) >= TOOL_EVENTS))
            delta = sha(json.dumps([fingerprint if git_changed else None, len(events), events[-1]["at"] if events else None, commits]).encode())
            if not substantive or state.get("last_delta") == delta or current_ms - state.get("last_fired_ms", 0) < WINDOW_MS:
                atomic_json(path, state)
                return ""
            # Persist only the loop guard; this does NOT claim capture.
            state.update(last_delta=delta, last_fired_ms=current_ms)
            atomic_json(path, state)
    activity_feed(vault, directory, session, turn["turn_key"] if turn else None, current_ms)
    has_transcript = turn is not None or bool(transcript and transcript_adapter and Path(transcript).is_file())
    return instruction(vault, agent, session, payload, use_transcript=has_transcript)


def activity_feed(vault, directory, session, turn_key, current_ms):
    """Compatibility feed for the optional Agent Pulse plugin. It is never read as coverage and never fails the gate."""
    try:
        with file_lock(vault.state / "locks" / "activity-feed.lock", timeout=0.2):
            feed_path = Path(directory) / "stop-state.json"
            feed = json.loads(read_text(feed_path)) if feed_path.exists() else {}
            feed[session] = {"turnKey": turn_key, "lastFiredMs": current_ms, "status": "requested"}
            feed = {k: v for k, v in feed.items() if isinstance(v, dict) and current_ms - v.get("lastFiredMs", 0) < 7 * 86400000}
            atomic_json(feed_path, feed)
    except Exception:
        pass


def instruction(vault, agent, session, payload, use_transcript=False):
    transcript, model = payload.get("transcript_path"), payload.get("model")
    command = f'{python_command()} "{HERE / "vaultctl.py"}" checkpoint --summary --source {agent} --session {session}'
    if use_transcript and transcript:
        command += f' --transcript "{transcript}"'
    else:
        command += f" --model {model or '<runtime model id>'}"
    contract = vault.root / "10 - Resources/Vault Workflow Contract.md"
    return (f"{PREFIX}{session}. Successful work or substantial findings need a durable checkpoint; a request is not a capture and authorizes no code changes.\n"
            f'If its format is not already in context, load only the "Daily checkpoints and coverage" section of "{contract}"; topic or ledger edits also need its "Shared writer" and "Related notes and ledgers" sections.\n'
            f"Record it in one call: {command} --topic '...' --done '...' (repeat --done; add --next, --decision, --touched, --open as needed; "
            "--profile only for a fact the user stated about themselves this turn). Single-quote each value. Text holding quotes, note operations, "
            "or a turn spanning several days (checkpoint-context lists each day's times) go in a JSON file passed with --input.\n"
            "Nothing durable: the same command with --trivial '<reason>' instead of the summary flags. Verify the printed receipt.\n")


def emit(dialect, text):
    """(exit code, stdout, stderr) for a Stop request in the agent's hook dialect."""
    if not text:
        return (0, "{}", "") if dialect == "json-decision-continue" else (0, "", "")
    if dialect == "exit2-stdout-async":
        return 2, text, ""
    if dialect in ("json-decision-block", "json-decision-deny"):
        return 0, json.dumps({"decision": "block", "reason": text}), ""
    if dialect == "json-decision-continue":
        return 0, json.dumps({"decision": "continue", "reason": text}), ""
    if dialect == "json-followup":
        return 0, json.dumps({"followup_message": text}), ""
    if dialect == "exit1-stderr":
        return 1, "", text
    return 0, "", ""


def hook(agent, event, payload, adapter, vault=None, config=None):
    """One hook invocation for an agent manifest: (exit code, stdout, stderr). Callers fail open on any exception."""
    vault = vault or Vault()
    payload = _normalize_payload(payload)
    hooks = adapter.get("hooks") or {}
    antigravity = hooks.get("format") == "antigravity-hooks-json"
    subagent = antigravity and _is_antigravity_subagent(payload)
    transcript_adapter = adapter.get("transcript_adapter")
    if event == "SessionStart":
        if subagent:
            return 0, "{}", ""
        brief = session_start(vault, agent, payload, transcript_adapter)
        if antigravity:
            out = json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": brief}}]}) if brief else "{}"
            return 0, out, ""
        return 0, brief, ""
    if event == "PreToolUse":
        refusal = pre_tool(vault, payload, hooks.get("paths"), config)
        if antigravity:
            out = json.dumps({"decision": "deny", "reason": refusal.strip()}) if refusal else json.dumps({"decision": "allow"})
            return 0, out, ""
        return (2, "", refusal) if refusal else (0, "", "")
    if event == "PostToolUse":
        if subagent:
            return 0, "{}", ""
        shell_log = bool(((config or {}).get("hooks") or {}).get("shell_log"))
        feedback = post_tool(vault, agent, payload, hooks.get("paths"), shell_log)
        if antigravity:
            return 0, "{}", ""
        return (2, "", feedback) if feedback else (0, "", "")
    if event == "Stop":
        if subagent:
            return emit(hooks.get("gate_output", "none"), "")
        return emit(hooks.get("gate_output", "none"), stop(vault, agent, payload, transcript_adapter=transcript_adapter))
    return 0, "", ""
