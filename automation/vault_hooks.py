"""Transcript evidence for the shared Stop gate (vault_gate.stop): the latest human turn, what it wrote and ran,
and what its last verified checkpoint already covers. Callers fail open on any exception."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import re

from vault_core import DEFAULT_AUTOMATION, Vault, iso_normalize, sha
from vault_sources import acknowledged_receipt, blocks

READ_ONLY = re.compile(r"^\s*(?:ls|dir|pwd|cd|cat|type|head|tail|wc|grep|rg|find|which|where|echo|printf|stat|file|du|df|jq|tree|date|whoami|hostname|git\s+(?:status|log|diff|show|branch|remote|rev-parse|describe)|Get-(?:ChildItem|Content|Item|Location|Command|Process|Date|Service)|Test-Path|Select-String|Measure-Object)\b", re.I)
# One successful durable command is substantive work on its own.
DURABLE = re.compile(r"\b(?:git\s+(?:commit|push|merge|rebase|tag|reset)|gh\s+(?:pr|release)\s+(?:create|merge)"
                     r"|(?:pip3?|npm|pnpm|yarn|winget|choco|cargo)\s+(?:install|add)\b)", re.I)
FILE_MUTATION = re.compile(r"\b(?:Set-Content|Out-File|New-Item|Remove-Item|Copy-Item|Move-Item|sed\s+-i)\b|(?:^|[\s;&|(])(?:cp|mv|rm|mkdir)\s", re.I)
TEMP_PATH = re.compile(r"(?i)[\\/](?:temp|tmp|scratchpad)[\\/]")
PENDING_AGENT_MS = 3 * 3600 * 1000


def durable_command(piece):
    if DURABLE.search(piece):
        return True
    if re.search(r"vaultctl", piece, re.I) and re.search(r"(?<![\w-])(?:commit|restore)(?![\w-])", piece):
        return True
    return bool(FILE_MUTATION.search(piece)) and not TEMP_PATH.search(piece)


def latest_turn(path, initial_bytes=256 * 1024):
    """Expand the tail until the genuine human boundary is found, with no cap."""
    with Path(path).open("rb") as transcript:
        transcript.seek(0, 2)
        size = transcript.tell()
        length = min(initial_bytes, size)
        while length:
            start = max(0, size - length)
            transcript.seek(start)
            if start:
                transcript.readline()  # discard the possibly partial first line
            position = transcript.tell()
            rows = []
            for raw in transcript:
                position += len(raw)
                if not raw.endswith(b"\n"):
                    continue
                try:
                    row = json.loads(raw)
                except (ValueError, UnicodeError):
                    continue
                if row.get("type") not in ("user", "assistant") or row.get("isSidechain"):
                    continue
                row["_end"] = position  # absolute byte offset, comparable with receipt ranges
                row["_line_sha256"] = sha(raw)
                rows.append(row)
            boundary = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].get("type") == "user" and rows[i].get("origin", {}).get("kind") == "human"), None)
            if boundary is not None:
                return rows[boundary:]
            if start == 0:
                return []
            length = min(size, length * 2)
    return []


def signals(rows, *, turn=()):
    """Count only new results, using the whole turn to identify calls still pending at checkpoint time."""
    calls, succeeded, text_chars = {}, set(), 0
    for row in rows[1:]:
        content = row.get("message", {}).get("content", [])
        if isinstance(content, str):
            if row.get("type") == "assistant":
                text_chars += len(content)
            continue
        for block in content:
            kind = block.get("type")
            if kind == "text" and row.get("type") == "assistant":
                text_chars += len(block.get("text", ""))
            elif kind == "tool_use":
                calls[block.get("id")] = block
            elif kind == "tool_result" and not block.get("is_error", False):
                succeeded.add(block.get("tool_use_id"))
    missing = succeeded - calls.keys()
    if missing:
        for row in turn:
            content = row.get("message", {}).get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id") in missing:
                    calls[block["id"]] = block
    writes, shells, durable = [], [], []
    for call_id in succeeded:
        call = calls.get(call_id, {})
        name, args = call.get("name"), call.get("input", {})
        if name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            path = args.get("file_path") or args.get("notebook_path")
            if path and not re.search(r"(?i)[\\/](?:temp|scratchpad)[\\/]", path):
                writes.append(path)
        elif name in ("Bash", "PowerShell"):
            command = args.get("command", "")
            # All command segments must be reads. Do not bless a mixed script
            # just because its first line happens to be Get-Content.
            pieces = [piece for piece in re.split(r"[;\n]|&&|\|\|", command) if piece.strip()]
            if pieces and not all(READ_ONLY.match(piece) for piece in pieces):
                shells.append(command)
            if any(durable_command(piece) for piece in pieces):
                durable.append(command)
    # A long answer alone is a reply, not work: prose counts only alongside real tool use,
    # which is several tool calls or a delegated agent.
    delegated = any(call.get("name") in ("Agent", "Task") for call in calls.values())
    return {"writes": writes, "mutating_shells": len(shells), "durable": len(durable), "text_chars": text_chars,
            "tool_calls": len(calls), "delegated": delegated,
            "substantive": bool(writes or durable or len(shells) >= 3 or (text_chars >= 1500 and (len(calls) >= 5 or delegated)))}


def pending_agents(rows, current_ms):
    """Background agents launched in this turn with no completion notice yet (any terminal status resolves)."""
    launched, resolved = {}, set()
    for row in rows:
        result = row.get("toolUseResult")
        content = row.get("message", {}).get("content", [])
        if isinstance(result, dict) and result.get("isAsync") and result.get("status") == "async_launched" and isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    launched[block.get("tool_use_id")] = row.get("timestamp")
        if (row.get("origin") or {}).get("kind") == "task-notification":
            resolved.update(re.findall(r"<tool-use-id>([A-Za-z0-9_-]+)</tool-use-id>", json.dumps(content)))
    pending = []
    for tool_id, stamp in launched.items():
        try:
            launched_ms = int(dt.datetime.fromisoformat(iso_normalize(stamp)).timestamp() * 1000)
        except ValueError:
            continue
        if tool_id not in resolved and current_ms - launched_ms < PENDING_AGENT_MS:
            pending.append(tool_id)
    return pending


AG_SKIPPED_TYPES = {"SYSTEM_MESSAGE", "EPHEMERAL_MESSAGE", "CHECKPOINT", "ERROR_MESSAGE"}
AG_INCOMPLETE_STATUS = re.compile(r"PENDING|RUNNING|ACTIVE|GENERATING|CANCEL", re.I)
AG_FAILED_EXIT = re.compile(r"^Command exited with code (?!0\b)\d+", re.M)


def _ag_type(row):
    return re.sub(r"^CORTEX_STEP_TYPE_", "", str(row.get("type") or ""))


def _ag_source(row):
    return re.sub(r"^CORTEX_STEP_SOURCE_", "", str(row["source"])) if row.get("source") is not None else None


def latest_antigravity_turn(path, initial_bytes=256 * 1024):
    """Expand the tail of an Antigravity transcript.jsonl until the latest USER_EXPLICIT USER_INPUT boundary."""
    with Path(path).open("rb") as transcript:
        transcript.seek(0, 2)
        size = transcript.tell()
        length = min(initial_bytes, size)
        while length:
            start = max(0, size - length)
            transcript.seek(start)
            if start:
                transcript.readline()
            position = transcript.tell()
            rows = []
            for raw in transcript:
                position += len(raw)
                if not raw.endswith(b"\n"):
                    continue
                try:
                    row = json.loads(raw)
                except (ValueError, UnicodeError):
                    continue
                kind = _ag_type(row)
                src = _ag_source(row)
                if not kind or kind in AG_SKIPPED_TYPES:
                    continue
                if kind not in ("USER_INPUT", "PLANNER_RESPONSE", "GENERIC") and src != "MODEL":
                    continue
                row["_end"] = position
                row["_line_sha256"] = sha(raw)
                rows.append(row)
            boundary = next((i for i in range(len(rows) - 1, -1, -1)
                             if _ag_type(rows[i]) == "USER_INPUT" and _ag_source(rows[i]) in (None, "", "USER_EXPLICIT")), None)
            if boundary is not None:
                return rows[boundary:]
            if start == 0:
                return []
            length = min(size, length * 2)
    return []


def _unquote(value):
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        return text[1:-1]
    return text


def _is_temp_write(path, cwd=None):
    parts = [p.lower() for p in Path(path).parts]
    if "scratchpad" in parts:
        return True
    if cwd:
        try:
            import tempfile
            p, c, tmp = Path(path).resolve(), Path(cwd).resolve(), Path(tempfile.gettempdir()).resolve()
            return tmp in p.parents and not (c == tmp or tmp in c.parents)
        except (OSError, RuntimeError, ValueError):
            pass
    return bool(re.search(r"(?i)[\\/](?:temp|scratchpad)[\\/]", path))


def _ag_result_ok(call, row):
    status = str(row.get("status") or "")
    if row.get("error") or "ERROR" in status.upper() or AG_INCOMPLETE_STATUS.search(status):
        return False
    if call.get("name") == "run_command" and AG_FAILED_EXIT.search(str(row.get("content") or "")):
        return False
    return True


def antigravity_signals(rows, cwd=None):
    writes, shells, durable, text_chars, call_count, delegated = [], [], [], 0, 0, False
    pending, resolved = [], []

    def flush_unpaired():
        while pending:
            resolved.append((pending.pop(0), True))

    for row in rows[1:]:
        kind = _ag_type(row)
        status = str(row.get("status") or "")
        if kind == "PLANNER_RESPONSE":
            flush_unpaired()
            if "ERROR" in status.upper() or AG_INCOMPLETE_STATUS.search(status):
                continue
            content = row.get("content")
            if isinstance(content, str):
                text_chars += len(content)
            for call in row.get("tool_calls") or []:
                if isinstance(call, dict):
                    call_count += 1
                    pending.append(call)
        elif pending:
            call = pending.pop(0)
            resolved.append((call, _ag_result_ok(call, row)))
    flush_unpaired()

    for call, ok in resolved:
        if not ok:
            continue
        name, args = call.get("name"), call.get("args") or {}
        if not isinstance(args, dict):
            continue
        if name in ("write_file", "edit_file"):
            path = _unquote(args.get("Path") or args.get("path"))
            if path and not _is_temp_write(path, cwd):
                writes.append(path)
        elif name == "run_command":
            command = _unquote(args.get("CommandLine") or args.get("command"))
            pieces = [piece for piece in re.split(r"[;\n]|&&|\|\|", command) if piece.strip()]
            if pieces and not all(READ_ONLY.match(piece) for piece in pieces):
                shells.append(command)
            if any(durable_command(piece) for piece in pieces):
                durable.append(command)
        elif name in ("invoke_subagent", "run_workflow"):
            delegated = True
    return {"writes": writes, "mutating_shells": len(shells), "durable": len(durable), "text_chars": text_chars,
            "tool_calls": call_count, "delegated": delegated,
            "substantive": bool(writes or durable or len(shells) >= 3 or (text_chars >= 1500 and (call_count >= 5 or delegated)))}


def since_acknowledgment(vault, session_id, rows, provider="claude"):
    """Rows after this turn's verified checkpoint (all rows when none), plus that checkpoint's end offset."""
    if not rows:
        return rows, None
    if provider == "antigravity":
        step = rows[0].get("step_index")
        turn_key = str(step if step is not None else rows[0].get("created_at"))
    else:
        turn_key = str(rows[0].get("uuid") or rows[0].get("timestamp"))
    receipt = acknowledged_receipt(vault, provider, session_id, turn_key)
    if receipt:
        # Rewriting an ignored gap can introduce new work without moving any saved byte offset.
        saved = {span["end"]: span["line_sha256"] for span in receipt["ranges"]}
        through = receipt["ranges"][-1]["end"]
        for row in rows:
            end = row.get("_end", 0)
            if end > through:
                continue
            if end in saved:
                if saved.pop(end) != row.get("_line_sha256"):
                    return rows, None
            elif provider == "claude" and blocks(row.get("message", {}).get("content")).strip():
                return rows, None
            elif (provider == "antigravity" and _ag_type(row) == "PLANNER_RESPONSE" and row.get("tool_calls")
                  and not AG_INCOMPLETE_STATUS.search(str(row.get("status")))):
                return rows, None
        if not saved:
            return [rows[0]] + [r for r in rows[1:] if r.get("_end", 0) > through], through
    return rows, None


def transcript_delta(vault, session_id, transcript, current_ms, provider="claude", cwd=None):
    """What the latest human turn of a transcript still owes a checkpoint, or None when it has no human turn.

    Raises OSError when the transcript cannot be read; the caller then falls back to the turn log and git."""
    if provider == "antigravity":
        rows = latest_antigravity_turn(transcript)
        if not rows:
            return None
        step = rows[0].get("step_index")
        turn_key = str(step if step is not None else rows[0].get("created_at"))
        rows, through = since_acknowledgment(vault, session_id, rows, provider="antigravity")
        evidence = antigravity_signals(rows, cwd=cwd)
        durable = bool(evidence["writes"] or evidence["durable"])
        substantive = evidence["substantive"] and not (through is not None and not durable)
        return {"turn_key": turn_key, "through": through, "substantive": substantive}
    rows = latest_turn(transcript)
    if not rows:
        return None
    turn_key = str(rows[0].get("uuid") or rows[0].get("timestamp"))
    recent, through = since_acknowledgment(vault, session_id, rows, provider="claude")
    evidence = signals(recent, turn=rows)
    durable = bool(evidence["writes"] or evidence["durable"])
    # After this turn's checkpoint, only later writes or durable commands count.
    substantive = evidence["substantive"] and not (through is not None and not durable)
    # An orchestration still waiting on background agents checkpoints once, at the end.
    if substantive and not durable and pending_agents(recent, current_ms):
        substantive = False
    return {"turn_key": turn_key, "through": through, "substantive": substantive}


def stop_gate(payload, vault=None, directory=DEFAULT_AUTOMATION, current_ms=None):
    """The shared Stop gate for a Claude session, as (exit code, request text): (2, text) asks for a checkpoint."""
    import vault_gate  # lazy: vault_gate imports this module's command heuristics
    text = vault_gate.stop(vault or Vault(), "claude", payload, current_ms, directory, transcript_adapter="claude-jsonl")
    return (2, text) if text else (0, "")
