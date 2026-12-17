"""Validated checkpoint commits and durable capture receipts.

Checkpoints are written live by the agent in its own session. There is no
background or scheduled model capture: nothing here starts a model call.
"""
from __future__ import annotations

import contextlib
import copy
import datetime as dt
import json
import re

from vault_core import (VaultError, append_jsonl, atomic_json, daily_operation, daily_path, ensure_new_daily_sections,
                        is_daily, model_label, now, read_text, sha)
from vault_recall import daily_session_blocks, unfenced_lines
from vault_sources import anchor_valid, capture_marker, local_stamp, record_receipt, source_ranges, verified_receipt


def _boundary_digest(capture_id, stamp, units):
    # No transcript text in pending state. Bind metadata that can change without rewriting an evidence line.
    proof = [[u["id"], u["end"], u["fragments"], u["model"], u["day"], u["time"]] for u in units]
    return sha(json.dumps([capture_id, stamp, proof], separators=(",", ":")).encode())


def _pending_path(vault, capture_id):
    if not re.fullmatch(r"live-[0-9a-f]{64}", capture_id):
        raise VaultError("Invalid live checkpoint ID")
    return vault.state / "checkpoint-pending" / (capture_id + ".json")


@contextlib.contextmanager
def prepared_source(vault, capture_id, units):
    """Keep the original transcript boundary across an interrupted write or missing receipt.

    The caller holds the session lock. Only a source-bound note commit needs this temporary proof;
    resume finishes the note transaction but does not certify a transcript.
    """
    pending = _pending_path(vault, capture_id)
    manifest = vault.backups / capture_id / "manifest.json"
    if pending.exists():
        saved = json.loads(read_text(pending))
        count = saved.get("count") if isinstance(saved, dict) else None
        if (type(count) is not int or not 0 < count <= len(units) or not local_stamp(saved.get("at"))
                or saved.get("digest") != _boundary_digest(capture_id, saved["at"], units[:count])):
            raise VaultError("Prepared checkpoint source changed; review the original transcript before retrying")
        units = units[:count]
        stamp = saved["at"]
    else:
        if manifest.exists() and json.loads(read_text(manifest)).get("status") != "abandoned":
            raise VaultError("Missing prepared transcript boundary; review the daily session before using already_covered")
        stamp = now().isoformat()
        atomic_json(pending, {"count": len(units), "at": stamp, "digest": _boundary_digest(capture_id, stamp, units)})
    try:
        yield units, stamp
    except Exception:
        # A failed validation with no transaction has nothing to recover.
        if not manifest.exists():
            pending.unlink(missing_ok=True)
        raise
    else:
        pending.unlink(missing_ok=True)


def _outcome(vault, receipt):
    append_jsonl(vault.state / "outcomes.jsonl", {"id": receipt["id"], "at": now().isoformat(), "kind": "commit",
                 "outcome": receipt["disposition"], "model": receipt["writer_model"], "units": len(receipt["units"])}, vault.state)


def finish_pending_receipt(vault, receipt):
    """If interrupted after recording coverage, complete the journal once and clear the boundary."""
    pending = _pending_path(vault, receipt["id"])
    if not pending.exists():
        return
    journal = vault.state / "outcomes.jsonl"
    recorded = False
    if journal.exists():
        with journal.open("rb") as lines:
            for line in lines:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("id") == receipt["id"] and row.get("kind") == "commit":
                    recorded = True
                    break
    if not recorded:
        _outcome(vault, receipt)
    pending.unlink(missing_ok=True)


def validate_checkpoint_input(payload):
    """Check JSON shapes before defaults, identity calculation or any note transaction."""
    if not isinstance(payload, dict):
        raise VaultError("Checkpoint input must be a JSON object")
    for field in ("days", "evidence", "anchors", "operations"):
        entries = payload.get(field, [])
        if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
            raise VaultError(f"Checkpoint {field} must be an array of objects")
    for day in payload.get("days", []):
        if "day" in day and (not isinstance(day["day"], str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day["day"])):
            raise VaultError("Checkpoint day must be YYYY-MM-DD")
        for field in ("topic", "time", "open_next"):
            if field != "topic" and field not in day:
                continue
            value = day.get(field)
            if not isinstance(value, str) or not value.strip() or value.splitlines() != [value]:
                raise VaultError(f"Invalid session {field}: use a single nonblank line")
        sections = day.get("sections")
        if not isinstance(sections, dict):
            raise VaultError("Daily sections must be an object")
        for entries in sections.values():
            if not isinstance(entries, list) or any(not isinstance(item, str) or item.splitlines() != [item] for item in entries):
                raise VaultError("Each daily section must be an array of single-line bullets")
        if not any(item.strip() for item in sections.get("What Got Done", [])):
            raise VaultError("Capture needs an outcome")
    for op in payload.get("operations", []):
        if not isinstance(op.get("path"), str) or not op["path"].strip():
            raise VaultError("Each checkpoint operation needs a note path")
        if "content" in op and ("append" in op or "edits" in op):
            raise VaultError("Use content or edits/append in an operation, not both")
        if any(key in op and not isinstance(op[key], str) for key in ("content", "append")):
            raise VaultError("Operation content and append must be strings")
        edits = op.get("edits", [])
        if not isinstance(edits, list) or any(not isinstance(edit, dict) or not isinstance(edit.get("old"), str)
                                              or not isinstance(edit.get("new"), str) for edit in edits):
            raise VaultError("Operation edits must be an array of objects with old and new strings")


def validate_proposal(vault, proposal, units, provider=None, signer=None):
    # Also protect direct apply_proposal callers that do not pass through the CLI.
    validate_checkpoint_input(proposal)
    disposition = proposal.get("disposition")
    if disposition not in ("captured", "already_covered", "trivial", "blocked"):
        raise VaultError("Unknown disposition")
    if disposition == "blocked":
        raise VaultError("Capture blocked: " + str(proposal.get("reason", "unspecified")))
    if (not isinstance(proposal.get("reason"), str) or not proposal["reason"].strip()
            or not isinstance(proposal.get("evidence"), list) or not proposal["evidence"]):
        raise VaultError("Disposition needs a reason and source evidence")
    attested = not units  # no transcript: the agent attests, and the receipt says so
    source = {u["id"]: u for u in units}
    for evidence in proposal["evidence"]:
        if not isinstance(evidence, dict):
            raise VaultError("Source evidence must be an object")
        if attested:
            if (evidence.get("kind") != "attested" or not evidence.get("agent")
                    or (provider is not None and evidence["agent"] != provider)):
                raise VaultError("Attested evidence must name the checkpoint agent")
            if signer is not None and "model" in evidence and model_label(evidence["model"]) != signer:
                raise VaultError("Attested evidence must name the checkpoint model")
            continue
        unit = source.get(evidence.get("unit_id")) if isinstance(evidence.get("unit_id"), str) else None
        quote = evidence.get("quote")
        if not unit or not isinstance(quote, str) or len(quote.strip()) < 8 or quote not in unit["text"]:
            raise VaultError("Claimed source evidence does not match")
    if disposition != "captured" and (proposal.get("days") or proposal.get("operations")):
        raise VaultError("Non-capture disposition cannot perform writes")
    if disposition == "trivial" and proposal.get("anchors"):
        raise VaultError("A trivial checkpoint cannot claim daily anchors")
    if disposition == "already_covered":
        if not isinstance(proposal.get("anchors"), list) or not proposal["anchors"]:
            raise VaultError("Already-covered requires daily-section anchors")
        cache = {}
        for anchor in proposal["anchors"]:
            if not isinstance(anchor, dict) or not isinstance(anchor.get("text"), str):
                raise VaultError("Existing daily coverage anchor is invalid")
            fragment = anchor["text"]
            anchor["sha256"] = sha(fragment.encode())
            if len(fragment) < 120 or not anchor_valid(vault, anchor, cache=cache):
                raise VaultError("Existing daily coverage anchor is invalid")
            try:
                ensure_new_daily_sections("\n".join(line for _, line in unfenced_lines(fragment)))
            except VaultError as exc:
                raise VaultError(f"Existing daily coverage anchor is incomplete: {exc}") from exc
    if disposition == "captured":
        days = proposal.get("days", [])
        if not days:
            raise VaultError("Capture requires a daily checkpoint")
        source_days = {u["day"] for u in units}
        valid = ", ".join(sorted(source_days))
        seen = set()
        for day in days:
            if not day.get("day"):
                raise VaultError(f"This turn spans {valid}; give each days entry its day" if not attested else "Give each days entry its day")
            if attested:
                try:
                    dt.date.fromisoformat(str(day["day"]))
                except ValueError:
                    raise VaultError("An attested day must be YYYY-MM-DD")
            if (not attested and day["day"] not in source_days) or day["day"] in seen:
                raise VaultError(f"Daily capture must use distinct source-local dates; valid days: {valid}")
            seen.add(day["day"])
            try:
                dt.datetime.strptime(day.get("time", ""), "%I:%M %p")
            except ValueError:
                raise VaultError(f"Session time for {day['day']} must look like 3:42 PM, or be omitted to use that day's last event")
            if not attested:
                times = [u["time"] for u in units if u["day"] == day["day"]]
                if day["time"] not in times:
                    raise VaultError(f"Session time {day['time']} is not a source event on {day['day']} (first {times[0]}, last {times[-1]}); omit it to use the last")
        if not attested and seen != source_days:
            missing = ", ".join(sorted(source_days - seen))
            raise VaultError(f"Capture must account for every source-local day in this batch; add a days entry for {missing}")
        for op in proposal.get("operations", []):
            path = vault.path(op["path"])
            if is_daily(path):
                raise VaultError("Daily notes must use the structured days field")
            if path.name == "VAULT-INDEX.md" or (path.name == "Decisions.md" and "content" in op):
                raise VaultError("VAULT-INDEX changes or whole-note Decisions rewrites need a separate vaultctl commit")
            if path.name == "Decisions.md":
                for edit in op.get("edits", []):
                    check_decision_edit(edit)


def check_decision_edit(edit):
    """Inside checkpoints a Decisions edit may only change a non-locked row's Enforced in/Status cells."""
    old, new = edit.get("old", ""), edit.get("new", "")
    if not (old.startswith("| ") and new.startswith("| ")) or "\n" in old or "\n" in new:
        raise VaultError("A Decisions edit must replace exactly one table row")
    old_cells, new_cells = old.strip().strip("|").split("|"), new.strip().strip("|").split("|")
    if len(old_cells) != len(new_cells) or old_cells[:-2] != new_cells[:-2]:
        raise VaultError("A Decisions edit may change only the Enforced in and Status cells; original wording stays")
    if old_cells[-1].strip().startswith("locked"):
        raise VaultError("Superseding a locked decision needs the owner's words and an interactive vaultctl commit")


def _captured_session(vault, path, marker):
    text = vault.inspect(path)["text"] or ""
    matches = [part for part in daily_session_blocks(text) if part.splitlines()[1:2] == [marker]]
    if len(matches) != 1:
        raise VaultError("Daily capture marker did not identify exactly one session")
    return matches[0]


def apply_proposal(vault, proposal, signer, units, provider, session_id, capture_id, transaction_id=None,
                   tier="transcript", model_source="transcript", covered_at=None):
    validate_proposal(vault, proposal, units, provider, signer)
    marker = capture_marker(capture_id)
    operations = copy.deepcopy(proposal.get("operations", []))
    for operation in operations:
        for edit in operation.get("edits", []):
            edit["new"] = edit["new"].replace("`(unknown-model)`", f"`({signer})`")
        if operation.get("append"):
            operation["append"] = operation["append"].replace("`(unknown-model)`", f"`({signer})`")
        if "content" in operation:
            old_lines = set((vault.inspect(operation["path"])["text"] or "").splitlines())
            operation["content"] = "".join(line if line.rstrip("\r\n") in old_lines else line.replace("`(unknown-model)`", f"`({signer})`") for line in operation["content"].splitlines(keepends=True))
    daily_paths = []
    for day in proposal.get("days", []):
        op = daily_operation(vault, day["day"], day["time"], day["topic"], day["sections"], signer, marker, day.get("open_next"))
        if op:
            operations.append(op)
            daily_paths.append(op["path"])
        else:
            # A quoted marker must not suppress the daily append while allowing unrelated edits.
            path = daily_path(day["day"])
            _captured_session(vault, path, marker)
            daily_paths.append(path)
    result = None
    if proposal["disposition"] == "captured":
        transaction_id = transaction_id or capture_id
        manifest = vault.backups / transaction_id / "manifest.json"
        if operations or manifest.exists():
            result = vault.commit(operations or [{"path": daily_paths[0]}], signer, "Capture " + provider + "/" + session_id, transaction_id)
        anchors = []
        for path in daily_paths:
            block = _captured_session(vault, path, marker)
            anchors.append({"path": path, "text": block, "sha256": sha(block.encode())})
    else:
        anchors = proposal.get("anchors", [])
    receipt = {"id": capture_id, "at": covered_at or now().isoformat(), "provider": provider, "session_id": session_id,
               "tier": tier, "model_source": model_source,
               "disposition": proposal["disposition"], "reason": proposal["reason"], "evidence": proposal["evidence"],
               "units": [u["id"] for u in units], "ranges": source_ranges(units),
               "anchors": anchors, "writer_model": signer, "transaction_id": (result or {}).get("transaction_id")}
    if daily_paths:
        # Preserve the expected set independently of the anchor list, including for attested backfills.
        receipt["days"] = [day["day"] for day in proposal["days"]]
    record_receipt(vault, provider, session_id, receipt)
    persisted = verified_receipt(vault, provider, session_id, capture_id)
    if persisted != receipt:
        raise VaultError("Receipt read-back verification failed")
    _outcome(vault, persisted)
    return persisted
