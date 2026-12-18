"""Single entry point for both agents and unattended vault workflows."""
from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import itertools
import json
from pathlib import Path
import re
import subprocess
import sys

from vault_core import (DEFAULT_AUTOMATION, DEFAULT_BACKUPS, DEFAULT_STATE, DEFAULT_VAULT, Vault, VaultError,
                        ISO_TIME, append_jsonl, atomic_json, brain_config, file_lock, format_note_time, frontmatter,
                        is_daily, model_label, now, parse_note_time, read_text, sha, validate)
from vault_sources import (acknowledged_receipt, matches_source_prefix, source_key, stream_units,
                           verified_receipt, verified_receipts)
from vault_capture import apply_proposal, finish_pending_receipt, prepared_source, validate_checkpoint_input
from vault_hygiene import hygiene, profile_drift, snapshots
from vault_recall import (SESSION_HEADING, consolidate_context, fact_freshness, find_notes, mark_consolidated,
                          recall_eval, session_brief, unfenced_lines)


def load_input(path):
    # Windows PowerShell pipes may prepend a UTF-8 BOM; json.loads rejects it.
    return json.loads((read_text(path) if path else sys.stdin.read()).lstrip("﻿"))


def format_times(vault, apply=False):
    operations, changes = [], []
    for path in vault.notes():
        info = vault.inspect(path)
        fields, _ = frontmatter(info["text"])
        value = fields.get("updated", "")
        if not ISO_TIME.fullmatch(value):
            continue
        changes.append({"path": info["path"], "before": value,
                        "after": format_note_time(parse_note_time(value))})
        operations.append({"path": info["path"], "expected_sha256": info["sha256"], "format_updated": True})
    receipts = []
    if apply:
        for start in range(0, len(operations), 100):
            receipts.append(vault.commit(operations[start:start + 100], "automation", "Format note timestamps without changing their instants or authors"))
    return {"outcome": "formatted" if apply else "preview", "changes": changes,
            "transactions": [r["transaction_id"] for r in receipts if r.get("transaction_id")]}


def daily_context(vault, path):
    """Navigation only, never a substitute for reading requested history.

    The writer independently reads and protects all existing daily bytes.
    Return every session heading, with line numbers, without repeating bodies.
    """
    resolved = vault.path(path)
    if not is_daily(resolved):
        raise VaultError("daily-context requires a dated daily-note path")
    entry = vault.inspect(path)
    text = entry.pop("text")
    entry.update(scope="Navigation only; session bodies omitted",
                 exists=text is not None, open_next=None, sessions=[])
    if text is None:
        return entry
    problems = validate(text, resolved)
    if problems:
        raise VaultError("Invalid daily note: " + "; ".join(problems))
    for number, line in unfenced_lines(text):
        if line.startswith("**Open for tomorrow:**"):
            entry["open_next"] = line
        if SESSION_HEADING.match(line):
            entry["sessions"].append({"line": number, "heading": line})
    return entry


def byline(model):
    """The line a report carries under its title: the real local write time and the model that wrote it."""
    return f"_Written {format_note_time(now().replace(microsecond=0))} by {model_label(model)}_"


def receipt_summary(receipt):
    """Only presentation changes; checkpoint persists and verifies full receipts."""
    return {**{key: receipt.get(key) for key in
               ("id", "disposition", "writer_model", "transaction_id", "tier", "provider")},
            "source_units": len(receipt.get("units", [])),
            "anchors": [{"path": a["path"], "sha256": a["sha256"],
                         "heading": a["text"].splitlines()[0]}
                        for a in receipt.get("anchors", [])]}


def live_units(args):
    units = list(stream_units(args.transcript, args.source, args.session))
    if not units:
        raise VaultError("No transcript evidence")
    turn = units[-1].get("turn_key")
    if not turn:
        raise VaultError("No human-origin turn boundary")
    return [u for u in units if u.get("turn_key") == turn]


def day_times(units):
    """First and last source-local event time for each day in the turn."""
    spans = {}
    for unit in units:
        spans.setdefault(unit["day"], [unit["time"], unit["time"]])[1] = unit["time"]
    return [{"day": day, "first": first, "last": last} for day, (first, last) in sorted(spans.items())]


def fill_days(payload, units):
    """A single-day turn supplies its day; an omitted time is that day's last event."""
    days = sorted({u["day"] for u in units})
    for entry in payload.get("days", []):
        if not entry.get("day") and len(days) == 1:
            entry["day"] = days[0]
        if entry.get("day") and not entry.get("time"):
            times = [u["time"] for u in units if u["day"] == entry["day"]]
            if times:
                entry["time"] = times[-1]


def default_evidence(units):
    unit = next((u for u in units if len(re.sub(r"\s", "", u["text"][:120])) >= 8), units[0])
    return [{"unit_id": unit["id"], "quote": unit["text"][:120]}]


def _codex_transcript_evidence(vault, args, units=None):
    """Writes and durable commands in the latest Codex turn since its last verified checkpoint."""
    from vault_hooks import durable_command
    if units is None:
        units = list(stream_units(args.transcript, "codex", args.session))
    if not units:
        return {"writes": [], "durable": 0}
    last_turn = next((u["turn_key"] for u in reversed(units) if u.get("turn_key")), None)
    if not last_turn:
        return {"writes": [], "durable": 0}
    turn_units = [u for u in units if u.get("turn_key") == last_turn]
    receipt = acknowledged_receipt(vault, "codex", args.session, last_turn)
    through = receipt["ranges"][-1]["end"] if receipt and matches_source_prefix(receipt, turn_units) else 0
    writes, durable = [], 0
    calls = (u for u in turn_units if u["end"] > through and u["role"] == "tool_call")
    # The transcript reader bounds each fragment. Parse the complete call once per source line.
    for _, fragments in itertools.groupby(calls, key=lambda u: u["start"]):
        try:
            payload = json.loads("".join(u["text"] for u in fragments))
        except ValueError:
            continue
        name = payload.get("name") or ""
        raw_args = payload.get("input") or payload.get("arguments") or ""
        if isinstance(raw_args, str) and raw_args.lstrip().startswith("{"):
            try:
                raw_args = json.loads(raw_args)
            except ValueError:
                pass
        if name == "apply_patch":
            from vault_gate import patch_paths
            patch = raw_args
            if isinstance(raw_args, dict):
                patch = raw_args.get("input") or raw_args.get("patch") or raw_args.get("command") or raw_args.get("patch_text")
            writes.extend(p for p in patch_paths(patch) if not re.search(r"(?i)[\\/](?:temp|scratchpad)[\\/]", p))
        elif name in ("shell_command", "exec_command", "shell"):
            cmd = (raw_args.get("command") or raw_args.get("cmd") or "") if isinstance(raw_args, dict) else raw_args
            pieces = [piece for piece in re.split(r"[;\n]|&&|\|\|", str(cmd)) if piece.strip()]
            if any(durable_command(piece) for piece in pieces):
                durable += 1
    return {"writes": writes, "durable": durable}


def _turnlog_evidence(vault, args):
    """Writes and durable commands recorded in state-v2/turnlog since the last verified receipt."""
    if not args.source or not args.session:
        return {"writes": [], "durable": 0}
    from vault_gate import _stamp, turnlog_events_since, turnlog_path
    key = source_key(args.source, args.session)
    log = turnlog_path(vault, key)
    if not log.exists():
        return {"writes": [], "durable": 0}
    receipts = verified_receipts(vault, args.source, args.session)
    covered = max((s for s in (_stamp(r.get("at")) for r in receipts) if s), default=None)
    writes, durable = [], 0
    for row in turnlog_events_since(vault, key, covered):
        writes.extend(row["paths"])
        if row.get("durable"):
            durable += 1
    return {"writes": writes, "durable": durable}


def refuse_trivial(vault, args, units=None):
    """A trivial disposition must not hide durable work done since this turn's last checkpoint."""
    from vault_hooks import antigravity_signals, latest_antigravity_turn, latest_turn, signals, since_acknowledgment
    evidence = {"writes": [], "durable": 0}
    if args.transcript and args.source == "claude":
        turn = latest_turn(args.transcript)
        rows, _ = since_acknowledgment(vault, args.session, turn, provider="claude")
        evidence = signals(rows, turn=turn) if rows else evidence
    elif args.transcript and args.source == "antigravity":
        rows, _ = since_acknowledgment(vault, args.session, latest_antigravity_turn(args.transcript), provider="antigravity")
        evidence = antigravity_signals(rows) if rows else evidence
    elif args.transcript and args.source == "codex":
        evidence = _codex_transcript_evidence(vault, args, units)
    if not evidence["writes"] and not evidence["durable"]:
        evidence = _turnlog_evidence(vault, args)
    if evidence["writes"] or evidence["durable"]:
        raise VaultError(f"--trivial refused: this turn has {len(evidence['writes'])} vault/project writes and "
                         f"{evidence['durable']} durable commands since its last checkpoint; record them as a captured session")


def check_trivial(vault, args, payload, units=None):
    """Check all input modes before reusing or creating a receipt, including on retries."""
    if payload.get("disposition") != "trivial":
        return
    reason = payload.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise VaultError("--trivial needs a reason")
    refuse_trivial(vault, args, units)


def _transcript_signer(units):
    return model_label(next((u["model"] for u in reversed(units) if u.get("model")), None))


def _acknowledge(vault, args, receipt, units, retry):
    live = vault.state / "live" / (source_key(args.source, args.session) + ".json")
    if units:
        turn_key, through = units[-1]["turn_key"], receipt["ranges"][-1]["end"]
        # Retrying an older proposal must not rewind a later checkpoint from this same turn.
        if retry:
            previous = acknowledged_receipt(vault, args.source, args.session, turn_key)
            if previous and previous["ranges"][-1]["end"] >= through and matches_source_prefix(previous, units):
                return
    else:
        turn_key, through = receipt["id"], None
        try:
            previous = json.loads(read_text(live))
        except (OSError, ValueError):
            previous = {}
        # A self-report never replaces the Stop gate's transcript-bound acknowledgment.
        if isinstance(previous, dict) and previous.get("through") is not None:
            return
    atomic_json(live, {"turn_key": turn_key, "receipt_id": receipt["id"], "status": receipt["disposition"],
                       "completed_at": now().isoformat(), "through": through})


def _save_checkpoint(vault, args, payload, capture_id, units):
    """Both tiers check work, verify or create one receipt, then acknowledge it under the session lock."""
    check_trivial(vault, args, payload, units)
    receipt = verified_receipt(vault, args.source, args.session, capture_id)
    retry = receipt is not None
    covered = units
    if retry and units:
        if not matches_source_prefix(receipt, units):
            raise VaultError("Checkpoint source changed; review the transcript and prepare a new checkpoint")
        covered = units[:len(receipt["units"])]
    reason = payload.get("reason", "Interactive checkpoint" if units else "Attested checkpoint")
    disposition = payload.get("disposition", "captured")
    boundary = (prepared_source(vault, capture_id, units) if units and not retry and disposition == "captured"
                else contextlib.nullcontext((covered, None)))
    with boundary as (covered, covered_at):
        signer = _transcript_signer(covered) if units else model_label(args.model)
        evidence = payload.get("evidence") or (default_evidence(covered) if units else None)
        if retry:
            if receipt.get("writer_model") != signer:
                raise VaultError("Checkpoint model changed; review the stored receipt and prepare a new checkpoint")
            if (receipt["disposition"] != disposition or receipt["reason"] != reason
                    or (evidence and receipt["evidence"] != evidence)):
                raise VaultError("Stored receipt does not match the requested checkpoint")
            if units and disposition == "captured":
                finish_pending_receipt(vault, receipt)
        else:
            if units:
                fill_days(payload, covered)
            proposal = {"disposition": disposition, "reason": reason,
                        "evidence": evidence or [workspace_evidence(args.source, args.model)],
                        "days": payload.get("days", []), "operations": payload.get("operations", []),
                        "anchors": payload.get("anchors", [])}
            receipt = apply_proposal(vault, proposal, signer, covered, args.source, args.session, capture_id,
                                     tier="transcript" if units else "attested",
                                     model_source="transcript" if units else "self-report", covered_at=covered_at)
    _acknowledge(vault, args, receipt, units, retry)
    return receipt


def checkpoint(vault, args, payload):
    key = source_key(args.source, args.session)
    # Concurrent retries must see the same committed receipt before they prepare another one.
    with file_lock(vault.state / "locks" / (key + ".checkpoint.lock")):
        units = live_units(args)
        # Verification output grows the transcript between retries. Bind to the human turn, not that tail.
        prepared = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        capture_id = "live-" + sha((key + ":" + units[0]["id"] + ":" + prepared).encode())
        return _save_checkpoint(vault, args, copy.deepcopy(payload), capture_id, units)


SUMMARY_FLAGS = (("done", "What Got Done"), ("next", "What's Still In Progress"), ("decision", "Decisions Made"),
                 ("touched", "Notes Touched"), ("profile", "Profile Updates"))


def event_time(value):
    """3:42 PM, 3:42 pm or 15:42 as the daily heading's 3:42 PM; anything else is left for validation to name."""
    for form in ("%I:%M %p", "%H:%M"):
        try:
            return dt.datetime.strptime(value.strip().upper(), form).strftime("%I:%M %p").lstrip("0")
        except ValueError:
            pass
    return value


def flags_payload(args):
    """The checkpoint JSON an agent would otherwise write, built from repeatable flags."""
    if args.input is not None:
        raise VaultError("Use the summary flags or --input, not both")
    if not args.topic or not args.done:
        raise VaultError("The summary flags need --topic and at least one --done")
    sections = {heading: list(getattr(args, flag)) for flag, heading in SUMMARY_FLAGS if getattr(args, flag)}
    day = {"topic": args.topic, "sections": sections}
    for key, value in (("day", args.day), ("time", args.time and event_time(args.time)), ("open_next", args.open)):
        if value:
            day[key] = value
    return {"reason": args.reason or "Checkpoint: " + args.topic, "days": [day], "operations": []}


def workspace_evidence(agent, model):
    """What an attested checkpoint can measure without a transcript: the agent's claim plus cheap git facts."""
    evidence = {"kind": "attested", "agent": agent, "model": model, "cwd": str(Path.cwd()), "at": now().isoformat()}
    try:
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5)
        if head.returncode == 0:
            status = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, timeout=10)
            evidence["git"] = {"head": head.stdout.strip(),
                               "dirty_files": len([l for l in status.stdout.splitlines() if l.strip()]) if status.returncode == 0 else None}
    except (OSError, subprocess.SubprocessError):
        pass
    return evidence


def attested_checkpoint(vault, args, payload):
    """A checkpoint for an agent with no transcript: the agent names itself and its model, the receipt says it is attested."""
    if not args.model:
        raise VaultError("Without --transcript, pass --model with the verified runtime model id (and --source as the agent id)")
    agent = args.source or "agent"
    payload = copy.deepcopy(payload)
    stamp = now()
    today = stamp.date().isoformat()
    for entry in payload.get("days", []):
        entry.setdefault("day", today)
    # A retry of the same flags must find the same receipt, so the id binds the
    # agent's content and day, never the clock time or a generated session.
    session = args.session or "day-" + (payload["days"][0]["day"] if payload.get("days") else today)
    key = source_key(agent, session)
    prepared = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    capture_id = "attested-" + sha((key + ":" + prepared).encode())
    for entry in payload.get("days", []):
        entry.setdefault("time", stamp.strftime("%I:%M %p").lstrip("0"))
    resolved = argparse.Namespace(source=agent, session=session, model=args.model, transcript=None)
    with file_lock(vault.state / "locks" / (key + ".checkpoint.lock")):
        return _save_checkpoint(vault, resolved, payload, capture_id, [])


CONTRACT = "10 - Resources/Vault Workflow Contract.md"


def contract_sections(vault, names):
    """The vault's own Contract, one `## ` section at a time; with no names, the section list with line ranges."""
    text = read_text(vault.path(CONTRACT))
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("## ")]
    sections = {lines[s][3:].strip(): (s, (starts[k + 1] if k + 1 < len(starts) else len(lines))) for k, s in enumerate(starts)}
    if not names:
        return "Contract sections (vaultctl.py help write \"<section>\"):\n" + "\n".join(
            f"- {name} (lines {a + 1}-{b})" for name, (a, b) in sections.items())
    chosen = []
    for name in names:
        match = next((key for key in sections if key.lower() == name.strip().lower()), None)
        if match is None:
            raise VaultError(f"No Contract section {name!r}; sections: " + ", ".join(sections))
        a, b = sections[match]
        chosen.append("\n".join(lines[a:b]).rstrip())
    return "\n\n".join(chosen)


class HookResult(tuple):
    """(exit code, stdout, stderr) printed verbatim, in the agent's hook dialect."""


def hook_mode(vault, agent, event):
    try:
        import vault_adapters
        import vault_gate
        adapter = vault_adapters.load()[agent]
        return HookResult(vault_gate.hook(agent, event, json.loads(sys.stdin.read() or "{}"), adapter, vault, brain_config()))
    except Exception as exc:  # a hook never blocks or continues a session on an internal error
        try:
            append_jsonl(DEFAULT_AUTOMATION / "hook-errors.jsonl", {"at": now().isoformat(), "hook": f"{agent} {event}", "error": str(exc)[:800]}, vault.state)
        except Exception:
            pass
        return HookResult((0, "", ""))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", default=str(DEFAULT_VAULT))
    parser.add_argument("--state", default=str(DEFAULT_STATE))
    parser.add_argument("--backups", default=str(DEFAULT_BACKUPS))
    sub = parser.add_subparsers(dest="command", required=True)
    inspect = sub.add_parser("inspect")
    inspect.add_argument("paths", nargs="+")
    inspect.add_argument("--hash", action="store_true", help="Return path, sha256 and size only; read the note natively after this")
    daily = sub.add_parser("daily-context", help="Daily navigation without session bodies")
    daily.add_argument("path")
    formatting = sub.add_parser("format-times", help="Preview readable timestamps while preserving original times/authors")
    formatting.add_argument("--apply", action="store_true")
    commit = sub.add_parser("commit")
    commit.add_argument("--input")
    commit.add_argument("--model", required=True, help="Verified runtime model id, not client name")
    commit.add_argument("--reason", required=True)
    check = sub.add_parser("validate")
    check.add_argument("paths", nargs="*")
    check.add_argument("--hook", metavar="AGENT", help="Post-tool hook mode: read the agent's payload on stdin, validate the notes it wrote, log the write; fails open")
    gate = sub.add_parser("gate", help="Stop hook mode: read the agent's payload on stdin and request a checkpoint for an unrecorded delta; fails open")
    gate.add_argument("--agent", required=True)
    guard = sub.add_parser("guard", help="Pre-tool hook mode: read the agent's payload on stdin and refuse a direct write to a vault note; fails open")
    guard.add_argument("--agent", required=True)
    finder = sub.add_parser("find", help="Rank live notes for search terms (filename, headings, links, body); read-only, no index")
    finder.add_argument("terms", nargs="+", help="One term or quoted phrase per argument")
    finder.add_argument("--top", type=int, default=8)
    finder.add_argument("--daily", action="store_true", help="Search only the daily notes, for chronology")
    finder.add_argument("--archive", action="store_true", help="Include 09 - Archive")
    stamp = sub.add_parser("stamp", help="Print the byline a report carries under its title: real local write time and model label")
    stamp.add_argument("--model", required=True, help="Verified runtime model id, not client name")
    snaps = sub.add_parser("snapshots", help="Snapshot inventory; --prune previews what is safe to drop, --apply removes it")
    snaps.add_argument("--note", metavar="PATH", help="Read-only lookup of verified restore points for one note, newest first")
    snaps.add_argument("--prune", action="store_true")
    snaps.add_argument("--keep-days", type=int, help="Minimum retention in days when pruning (default 30)")
    snaps.add_argument("--apply", action="store_true")
    resume = sub.add_parser("resume", help="Finish a commit that wrote only some of its notes, from its prepared bytes")
    resume.add_argument("transaction")
    maintenance = sub.add_parser("hygiene", help="Records state-v2/hygiene-latest.json and an outcomes row even without --fix; only --fix edits notes")
    maintenance.add_argument("--fix", action="store_true")
    maintenance.add_argument("--no-parity", action="store_true")
    evaluation = sub.add_parser("recall-eval", help="Measure retrieval against the Recall Eval note; no index")
    evaluation.add_argument("--top", type=int, default=5)
    evaluation.add_argument("--record", action="store_true", help="Append the result to the Inbox retrieval audit")
    consolidate = sub.add_parser("consolidate-context", help="Read-only digest of recent sessions to consolidate")
    consolidate.add_argument("--days", type=int, help="Window in days; default: since the last mark, else 7 days")
    consolidate.add_argument("--since")
    consolidate.add_argument("--note", help="Only sessions whose heading names this note or whose Notes Touched links it")
    consolidate.add_argument("--mark", help="Record consolidation through this day, after the updates are written")
    freshness = sub.add_parser("fact-freshness", help="Stale (as of <date>) facts; read-only")
    freshness.add_argument("--max-age-days", type=int, default=90)
    sub.add_parser("profile-drift", help="Profile Updates newer than the Who I Am review marker, and active projects Who I Am omits; read-only")
    sub.add_parser("session-brief", help="Plain-text startup continuity: Open line, last sessions, Active Now, recent hook errors; read-only")
    links = sub.add_parser("links", help="Read-only wikilink audit: missing targets, ambiguous names, unmatched headings/blocks, orphan candidates")
    links.add_argument("--full", action="store_true", help="Every finding, not the first 20 per kind")
    helper = sub.add_parser("help", help="`help write [section ...]`: list the Contract's sections, or print the named ones")
    helper.add_argument("topic", choices=("write",))
    helper.add_argument("sections", nargs="*")
    context = sub.add_parser("checkpoint-context", help="Event days and times of the current transcript turn")
    context.add_argument("--source", choices=("claude", "codex", "antigravity"), required=True)
    context.add_argument("--session", required=True)
    context.add_argument("--transcript", required=True)
    command = sub.add_parser("checkpoint", help="Append a verified daily session: from a transcript (claude, codex, antigravity) or attested by any agent")
    command.add_argument("--source", "--agent", dest="source", help="Agent id: claude, codex or antigravity with --transcript; any lowercase id otherwise")
    command.add_argument("--session", help="Client session id; generated when omitted without a transcript")
    command.add_argument("--transcript", help="Transcript path; binds the receipt to source evidence and verifies the model")
    command.add_argument("--model", help="Verified runtime model id; required without --transcript")
    command.add_argument("--input", help="JSON file; default reads stdin (pipe a file under Windows PowerShell 5.1)")
    command.add_argument("--trivial", metavar="REASON", help="Record a reasoned trivial disposition without JSON input")
    command.add_argument("--summary", action="store_true", help="Print compact verified receipt; retain full receipt on disk")
    command.add_argument("--topic", help="Summary flags instead of JSON: the session topic")
    for flag, heading in SUMMARY_FLAGS:
        command.add_argument("--" + flag, action="append", metavar="TEXT", help=f"One bullet under {heading}; repeatable")
    command.add_argument("--open", help="Replace the day's Open for tomorrow line")
    command.add_argument("--day", help="Event day YYYY-MM-DD; default today, or the transcript's day")
    command.add_argument("--time", help="Event time like 3:42 PM or 15:42; default now, or the transcript's last event")
    command.add_argument("--reason", help="Why this checkpoint exists; default from --topic")
    restore = sub.add_parser("restore", help="Restore a verified note version listed by snapshots --note")
    restore.add_argument("snapshot")
    restore.add_argument("path")
    guard_version = restore.add_mutually_exclusive_group(required=True)
    guard_version.add_argument("--expected-sha256", help="Hash of the current note to restore over")
    guard_version.add_argument("--expect-missing", action="store_true", help="Recreate an absent note only; never replace a file")
    restore.add_argument("--image", choices=("before", "after"), default="before",
                         help="Use the prior bytes (default) or the committed result (after, only with --expect-missing)")
    error = sub.add_parser("report-error")
    error.add_argument("--kind", required=True)
    error.add_argument("--error", required=True)
    sub.add_parser("snapshot-runtime")
    args = parser.parse_args(argv)
    vault = Vault(args.vault, args.state, args.backups)
    if args.command == "inspect":
        if args.hash:
            return [{"path": info["path"], "sha256": info["sha256"],
                     "bytes": None if info["text"] is None else len(info["text"].encode("utf-8"))}
                    for info in (vault.inspect(path) for path in args.paths)]
        return [vault.inspect(path) for path in args.paths]
    if args.command == "daily-context":
        return daily_context(vault, args.path)
    if args.command == "format-times":
        return format_times(vault, apply=args.apply)
    if args.command == "commit":
        payload = load_input(args.input)
        return vault.commit(payload["operations"], model_label(args.model), args.reason, payload.get("transaction_id"))
    if args.command in ("gate", "guard") or (args.command == "validate" and args.hook):
        event = {"gate": "Stop", "guard": "PreToolUse", "validate": "PostToolUse"}[args.command]
        return hook_mode(vault, args.hook if args.command == "validate" else args.agent, event)
    if args.command == "find":
        return find_notes(vault, args.terms, top=args.top, daily=args.daily, archive=args.archive)
    if args.command == "stamp":
        return byline(args.model)
    if args.command == "snapshots":
        if args.note is not None:
            if args.prune or args.apply or args.keep_days is not None:
                raise VaultError("--note is read-only and cannot be combined with pruning options")
            return vault.restore_points(args.note)
        keep_days = 30 if args.keep_days is None else args.keep_days
        return snapshots(vault, prune=args.prune, keep_days=keep_days, apply=args.apply)
    if args.command == "resume":
        return vault.resume(args.transaction)
    if args.command == "validate":
        paths = [vault.path(path) for path in args.paths] if args.paths else vault.notes()
        issues = [{"path": str(path), "problems": validate(read_text(path), path)} for path in paths]
        return {"outcome": "invalid" if any(row["problems"] for row in issues) else "valid", "notes": len(paths),
                "issues": [row for row in issues if row["problems"]]}
    if args.command == "hygiene":
        with file_lock(vault.state / "locks" / "scheduled.lock", timeout=1):
            return hygiene(vault, fix=args.fix, check_parity=not args.no_parity)
    if args.command == "recall-eval":
        return recall_eval(vault, top_k=args.top, record=args.record)
    if args.command == "consolidate-context":
        if args.mark:
            return mark_consolidated(vault, args.mark)
        return consolidate_context(vault, days=args.days, since=args.since, note=args.note)
    if args.command == "fact-freshness":
        return fact_freshness(vault, max_age_days=args.max_age_days)
    if args.command == "profile-drift":
        return profile_drift(vault)
    if args.command == "session-brief":
        return session_brief(vault, DEFAULT_AUTOMATION)
    if args.command == "links":
        from vault_links import audit
        return audit(vault, full=args.full)
    if args.command == "help":
        return contract_sections(vault, args.sections)
    if args.command == "checkpoint-context":
        units = live_units(args)
        return {"source": args.source, "session_id": args.session, "turn_key": units[-1]["turn_key"],
                "model": next((u["model"] for u in reversed(units) if u.get("model")), None),
                "days": sorted({u["day"] for u in units}), "latest_event": {k: units[-1][k] for k in ("day", "time", "end")},
                "day_times": day_times(units), "units": len(units), "first_evidence": default_evidence(units)[0]}
    if args.command == "checkpoint":
        flagged = (any(value is not None for value in (args.topic, args.open, args.day, args.time, args.reason))
                   or any(getattr(args, flag) for flag, _ in SUMMARY_FLAGS))
        if args.trivial is not None:
            if args.input is not None or flagged:
                raise VaultError("Use --trivial instead of --input or the summary flags, not both")
            payload = {"disposition": "trivial", "reason": args.trivial.strip()}
        elif flagged:
            payload = flags_payload(args)
        else:
            payload = load_input(args.input)
        validate_checkpoint_input(payload)
        if args.transcript:
            if not args.source or not args.session:
                raise VaultError("--transcript needs --source claude|codex|antigravity and --session")
            receipt = checkpoint(vault, args, payload)
        else:
            receipt = attested_checkpoint(vault, args, payload)
        return receipt_summary(receipt) if args.summary else receipt
    if args.command == "restore":
        expected = None if args.expect_missing else args.expected_sha256
        return vault.restore(args.snapshot, args.path, expected, image=args.image)
    if args.command == "report-error":
        result = {"at": now().isoformat(), "kind": args.kind, "outcome": "failed", "error": args.error[:800],
                  "model": None, "usage": None, "cost_usd": None}
        append_jsonl(vault.state / "outcomes.jsonl", result, vault.state)
        return result
    if args.command == "snapshot-runtime":
        try:
            from vault_runtime import write_baseline
        except ImportError:
            raise VaultError("The runtime baseline is optional: copy contrib/windows-audit/ into the controller folder first")
        return write_baseline()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stdin.reconfigure(encoding="utf-8")
    try:
        result = main()
        if isinstance(result, HookResult):
            code, out, err = result
            sys.stdout.write(out + ("\n" if out and not out.endswith("\n") else ""))
            sys.stderr.write(err)
            sys.exit(code)
        print(result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        sys.exit(2 if isinstance(result, dict) and result.get("outcome") in ("invalid", "needs_review") else 0)
    except Exception as exc:
        print(json.dumps({"outcome": "failed", "error": str(exc)}))
        sys.exit(1)
