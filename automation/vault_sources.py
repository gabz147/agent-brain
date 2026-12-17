"""Streaming Claude/Codex transcript adapters and verifiable coverage receipts."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import re

from vault_core import VaultError, atomic_json, file_lock, is_daily, iso_normalize, model_label, read_text, sha
from vault_recall import daily_session_blocks

AGENT_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
PLACEHOLDER_VALUE = re.compile(
    r"^(?:\[REDACTED(?::[^\]]+)?\]|<[^>]+>|\$\{[^}]+\}|\{\{[^}]+\}\}|\$[A-Z_][A-Z0-9_]*"
    r"|(?:your|example|placeholder|replace|insert|changeme|redacted)(?:[-_ ].*)?"
    r"|password|token|api[-_]key|secret|dummy|\*+|\.+)$", re.I)
CREDENTIAL_ASSIGNMENT = re.compile(
    r"\b((?:[A-Z0-9]+_)*(?:API_?KEY|ACCESS_?KEY_?ID|SECRET_?ACCESS_?KEY|ACCESS_?TOKEN|AUTH_?TOKEN"
    r"|TOKEN|PASSWORD|PASSWD|SECRET|CLIENT_?SECRET|PRIVATE_?KEY))([\"']?\s*[:=]\s*)"
    r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[^\s,;\"'`<>]+)", re.I)
PEM_BLOCK = re.compile(r"-----BEGIN ((?:[A-Z0-9]+ )*" + r"PRIVATE KEY)-----[\s\S]*?(?:-----END \1-----|$)")
URL_CREDENTIALS = re.compile(r"(\b[a-z][a-z0-9+.-]*://)([^\s/<>\"'`]*:[^\s/<>\"'`]*?)@", re.I)
BEARER_TOKEN = re.compile(r"\bBearer\s+([A-Za-z0-9._~+/=-]{16,})(?![A-Za-z0-9._~+/=-])", re.I)
PROVIDER_TOKENS = re.compile(
    r"(?<![A-Za-z0-9_])(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}|sm_[A-Za-z0-9_-]{20,}|AIza[A-Za-z0-9_-]{35}"
    r"|gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|xapp-[A-Za-z0-9-]{10,}|(?:AKIA|ASIA)[A-Z0-9]{16})(?![A-Za-z0-9_-])")
JWT_TOKEN = re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{16,}\b")
AG_SKIPPED_TYPES = {"SYSTEM_MESSAGE", "EPHEMERAL_MESSAGE", "CHECKPOINT", "ERROR_MESSAGE"}
AG_INCOMPLETE_STATUS = re.compile(r"PENDING|RUNNING|ACTIVE|GENERATING|CANCEL", re.I)


def local_stamp(value):
    try:
        stamp = dt.datetime.fromisoformat(iso_normalize(value))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=dt.timezone.utc)
        return stamp.astimezone()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _is_placeholder(value):
    return bool(PLACEHOLDER_VALUE.fullmatch(str(value or "").strip()))


def _redact_assignment(match):
    name, sep, raw = match.group(1), match.group(2), match.group(3)
    quote = raw[0] if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ('"', "'") else ""
    inner = raw[1:-1] if quote else raw
    core_key = bool(re.search(r"(?i)(?:api_?key|access_?token|password|passwd|secret|private_?key)$", name))
    if (not core_key and len(inner) < 8) or _is_placeholder(inner):
        return match.group(0)
    return f"{name}{sep}{quote}[REDACTED]{quote}"


def clean_text(value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    # Defense in depth; callers must still avoid putting credentials in notes.
    text = re.sub(r"(?is)<private>.*?</private>", "[REDACTED]", text)
    text = re.sub(r"(?is)<private>.*$", "[REDACTED]", text)
    text = PEM_BLOCK.sub("[REDACTED:private_key]", text)
    text = URL_CREDENTIALS.sub(
        lambda m: m.group(0) if _is_placeholder(m.group(2).split(":", 1)[1]) else f"{m.group(1)}[REDACTED:url_credentials]@",
        text)
    text = CREDENTIAL_ASSIGNMENT.sub(_redact_assignment, text)
    text = BEARER_TOKEN.sub(lambda m: m.group(0) if _is_placeholder(m.group(1)) else "Bearer [REDACTED]", text)
    text = PROVIDER_TOKENS.sub("[REDACTED]", text)
    text = JWT_TOKEN.sub("[REDACTED:jwt]", text)
    return text


def _extract_antigravity_user(content):
    if not isinstance(content, str):
        return blocks(content)
    req = re.search(r"<USER_REQUEST>\n?([\s\S]*?)\n?</USER_REQUEST>", content)
    body = req.group(1) if req else content
    body = re.sub(r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>", "", body)
    body = re.sub(r"<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>", "", body)
    body = re.sub(r"The following is a <SYSTEM_MESSAGE>[^\n]*\n*<SYSTEM_MESSAGE>[\s\S]*?</SYSTEM_MESSAGE>", "", body)
    body = re.sub(r"<SYSTEM_MESSAGE>[\s\S]*?</SYSTEM_MESSAGE>", "", body)
    body = re.sub(r"<system-reminder>[\s\S]*?</system-reminder>", "", body)
    return body.strip()


def _extract_antigravity_tool_result(item):
    raw = item.get("content") if isinstance(item.get("content"), str) else str(item.get("error") or "")
    raw = re.sub(r"^Created At:[^\n]*\n?", "", raw)
    raw = re.sub(r"^Completed At:[^\n]*\n?", "", raw)
    return raw.strip()


def blocks(content):
    if isinstance(content, str):
        return content
    output = []
    for block in content or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind in ("text", "input_text", "output_text"):
            output.append(block.get("text", ""))
        elif kind == "tool_use":
            output.append(json.dumps({k: block.get(k) for k in ("type", "id", "name", "input")}, ensure_ascii=False))
        elif kind == "tool_result":
            output.append(json.dumps({"tool_result": block.get("tool_use_id"), "is_error": block.get("is_error", False),
                                      "content": blocks(block.get("content"))}, ensure_ascii=False))
        elif kind in ("image", "image_url", "input_image"):
            output.append("[Image attachment; binary content omitted]")
        # Never retain hidden reasoning, encrypted reasoning, or analysis.
    return "\n".join(output)


def _unit_id(provider, start, digest, fragment):
    return sha(f"{provider}:{start}:{digest}:{fragment}".encode())


def stream_units(path, provider, session_id=None, fragment_chars=16000):
    """All main-thread evidence, including tool results, in bounded fragments.

    A unit id includes its source line hash and fragment position. Appending to
    a source preserves earlier ids; rewriting a line invalidates its receipt.
    Partial final JSONL records are retried after the source finishes writing.
    """
    offset = 0
    actual_model = None
    actual_session = None
    inherited_sessions = set()
    last_stamp = None
    turn_key = None
    last_user = None
    with Path(path).open("rb") as source:
        for raw in source:
            start, end = offset, offset + len(raw)
            offset = end
            if not raw.endswith(b"\n"):
                break
            if not raw.strip():
                continue
            try:
                item = json.loads(raw)
            except (ValueError, UnicodeError) as exc:
                raise VaultError(f"Malformed transcript JSON at byte {start}") from exc
            kind = item.get("type")
            stamp = local_stamp(item.get("timestamp") or item.get("created_at")) or last_stamp
            if stamp:
                last_stamp = stamp
            role = None
            text = ""
            if provider == "codex":
                payload = item.get("payload", {})
                if kind == "session_meta":
                    if actual_session is None:
                        actual_session = payload.get("id")
                    elif payload.get("id") != actual_session and payload.get("id") not in inherited_sessions:
                        raise VaultError("Unexpected embedded Codex session identity")
                    if payload.get("forked_from_id"):
                        inherited_sessions.add(payload["forked_from_id"])
                elif kind == "turn_context":
                    actual_model = payload.get("model") or actual_model
                elif kind == "event_msg" and payload.get("type") == "user_message":
                    role, text = "user", payload.get("message", "")
                    if last_user and text == last_user[0] and stamp and last_user[1] and abs((stamp - last_user[1]).total_seconds()) < 2:
                        continue  # CLI can mirror a response_item user event.
                    turn_key = str(start)
                    last_user = (text, stamp)
                elif kind == "response_item":
                    subtype = payload.get("type")
                    if subtype == "message" and payload.get("role") == "user":
                        metadata = payload.get("internal_chat_message_metadata_passthrough") or {}
                        kinds = metadata.get("content_item_kinds", [])
                        if kinds and not any(k.startswith("user.") for k in kinds):
                            continue  # Desktop boot/environment injection, not human input.
                        text = blocks(payload.get("content"))
                        if not kinds and text.startswith(("# AGENTS.md instructions", "<environment_context>")):
                            continue
                        if last_user and text == last_user[0] and stamp and last_user[1] and abs((stamp - last_user[1]).total_seconds()) < 2:
                            continue
                        role = "user"
                        turn_key = str(metadata.get("turn_id") or payload.get("id") or start)
                        last_user = (text, stamp)
                    elif subtype == "message" and payload.get("role") == "assistant" and payload.get("channel") != "analysis":
                        role, text = "assistant", blocks(payload.get("content"))
                    elif subtype in ("function_call", "custom_tool_call"):
                        role, text = "tool_call", json.dumps(payload, ensure_ascii=False)
                    elif subtype in ("function_call_output", "custom_tool_call_output"):
                        role, text = "tool_result", json.dumps(payload, ensure_ascii=False)
            elif provider == "claude":
                actual_session = item.get("sessionId") or actual_session
                if item.get("isSidechain") or kind not in ("user", "assistant"):
                    continue
                message = item.get("message", {})
                actual_model = message.get("model") or actual_model
                role, text = kind, blocks(message.get("content"))
                if kind == "user" and item.get("origin", {}).get("kind") == "human":
                    turn_key = str(item.get("uuid") or item.get("timestamp") or start)
            elif provider == "antigravity":
                ag_kind = re.sub(r"^CORTEX_STEP_TYPE_", "", str(kind or ""))
                ag_src = re.sub(r"^CORTEX_STEP_SOURCE_", "", str(item["source"])) if item.get("source") is not None else None
                ag_status = str(item.get("status") or "")
                if not ag_kind or ag_kind in AG_SKIPPED_TYPES or AG_INCOMPLETE_STATUS.search(ag_status):
                    continue
                if ag_kind == "USER_INPUT":
                    if ag_src not in (None, "", "USER_EXPLICIT"):
                        continue
                    role = "user"
                    text = _extract_antigravity_user(item.get("content"))
                    step = item.get("step_index")
                    turn_key = str(step if step is not None else (item.get("created_at") or start))
                elif ag_kind == "PLANNER_RESPONSE":
                    model = item.get("model")
                    if isinstance(model, str) and model.strip() and model.strip().lower() != "auto":
                        actual_model = model.strip()
                    parts = []
                    if isinstance(item.get("content"), str) and item["content"].strip():
                        parts.append(item["content"])
                    if item.get("tool_calls"):
                        parts.append(json.dumps(item["tool_calls"], ensure_ascii=False))
                    # Never retain thinking / hidden reasoning.
                    role, text = "assistant", "\n".join(parts)
                elif ag_kind == "GENERIC" or ag_src == "MODEL":
                    role, text = "tool_result", _extract_antigravity_tool_result(item)
                else:
                    continue
            else:
                raise VaultError("Unknown source provider")
            if session_id and actual_session and actual_session != session_id:
                raise VaultError("Transcript session id does not match queue entry")
            if not role or not text.strip():
                continue
            if not stamp:
                raise VaultError("Evidence has no event timestamp")
            text = clean_text(text)
            fragments = max(1, (len(text) + fragment_chars - 1) // fragment_chars)
            digest = sha(raw)
            for number in range(fragments):
                yield {"id": _unit_id(provider, start, digest, number), "start": start, "end": end,
                       "line_sha256": digest, "fragment": number, "fragments": fragments,
                       "day": stamp.date().isoformat(), "time": stamp.strftime("%I:%M %p").lstrip("0"),
                       "model": actual_model, "role": role, "turn_key": turn_key,
                       "text": text[number * fragment_chars:(number + 1) * fragment_chars]}


def source_key(provider, session_id):
    """Receipts are keyed by agent id and session: claude and codex for transcripts, any lowercase id otherwise."""
    if not isinstance(provider, str) or not AGENT_ID.fullmatch(provider) or not session_id:
        raise VaultError("An agent id (lowercase, such as claude, codex or opencode) and a session id are required")
    return sha((provider + ":" + session_id).encode())


def receipt_path(vault, provider, session_id):
    return vault.state / "coverage" / (source_key(provider, session_id) + ".json")


def source_ranges(units):
    return [{key: u[key] for key in ("start", "end", "line_sha256", "fragment", "fragments")} for u in units]


def matches_source_prefix(receipt, units):
    """Allow appended verification output, never reordered, rewritten or missing source evidence."""
    ids = receipt.get("units")
    if not isinstance(ids, list) or not ids or len(ids) > len(units):
        return False
    covered = units[:len(ids)]
    return ids == [u["id"] for u in covered] and receipt.get("ranges") == source_ranges(covered)


def _valid_proof(receipt):
    """Check the stored proof's own identity even when a transcript is unavailable."""
    ids, ranges, evidence = (receipt.get(key) for key in ("units", "ranges", "evidence"))
    if not all(isinstance(items, list) for items in (ids, ranges, evidence)) or not evidence:
        return False
    if not all(isinstance(item, dict) for item in evidence):
        return False
    provider = receipt["provider"]
    writer = receipt.get("writer_model")
    if (not isinstance(writer, str) or not writer.strip()
            or not isinstance(receipt.get("at"), str) or not local_stamp(receipt["at"])):
        return False
    if receipt.get("tier") == "attested":
        try:
            return (not ids and not ranges and receipt.get("model_source") == "self-report"
                    and all(e.get("kind") == "attested" and e.get("agent") == provider
                            and ("model" not in e or model_label(e["model"]) == writer) for e in evidence))
        except VaultError:
            return False
    # Earlier transcript receipts predate the tier and model_source labels.
    if (receipt.get("tier", "transcript") != "transcript" or receipt.get("model_source", "transcript") != "transcript"
            or not ids or len(ids) != len(ranges)):
        return False
    # A live checkpoint covers whole lines. Historical queue batches could split a line.
    live = receipt["id"].startswith("live-")
    previous = None
    for unit_id, span in zip(ids, ranges):
        if not isinstance(span, dict) or any(type(span.get(k)) is not int for k in ("start", "end", "fragment", "fragments")):
            return False
        digest = span.get("line_sha256")
        if (not 0 <= span["start"] < span["end"] or not 0 <= span["fragment"] < span["fragments"]
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or _unit_id(provider, span["start"], digest, span["fragment"]) != unit_id):
            return False
        if previous and span["start"] < previous["end"]:
            # Multiple fragments of one line have identical byte spans.
            if (any(span[key] != previous[key] for key in ("start", "end", "line_sha256", "fragments"))
                    or span["fragment"] <= previous["fragment"]
                    or (live and span["fragment"] != previous["fragment"] + 1)):
                return False
        elif live and (span["fragment"] != 0 or (previous and previous["fragment"] + 1 != previous["fragments"])):
            return False
        previous = span
    if live and previous["fragment"] + 1 != previous["fragments"]:
        return False
    known = set(ids)
    return len(known) == len(ids) and all(isinstance(e.get("unit_id"), str) and e["unit_id"] in known
                                         and isinstance(e.get("quote"), str) and len(e["quote"].strip()) >= 8
                                         for e in evidence)


def _coverage(vault, provider, session_id):
    path = receipt_path(vault, provider, session_id)
    if not path.exists():
        return {"version": 2, "provider": provider, "session_id": session_id, "receipts": []}
    data = json.loads(read_text(path))
    if (not isinstance(data, dict) or data.get("provider") != provider or data.get("session_id") != session_id
            or not isinstance(data.get("receipts"), list)):
        raise VaultError("Coverage file does not match this session")
    ids = set()
    for row in data["receipts"]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] or row["id"] in ids:
            raise VaultError("Invalid or duplicate receipt ID in coverage file")
        ids.add(row["id"])
    return data


def _valid_receipt(vault, receipt, provider, session_id, cache=None):
    if receipt.get("provider") != provider or receipt.get("session_id") != session_id:
        return False
    reason = receipt.get("reason")
    if not isinstance(reason, str) or not reason.strip() or not _valid_proof(receipt):
        return False
    anchors = receipt.get("anchors", [])
    if receipt.get("disposition") == "trivial":
        return anchors == []
    if receipt.get("disposition") not in ("captured", "already_covered") or not isinstance(anchors, list) or not anchors:
        return False
    capture_id = receipt["id"] if receipt["disposition"] == "captured" else None
    if not all(anchor_valid(vault, anchor, capture_id, cache) for anchor in anchors):
        return False
    if capture_id:
        days = [Path(anchor["path"]).stem for anchor in anchors]
        # Older receipts have no separate day list; never accept duplicate days in either format.
        return len(set(days)) == len(days) and receipt.get("days", days) == days
    return True


def verified_receipts(vault, provider, session_id):
    # A session with many receipts often points at the same daily. Parse each note once per check.
    cache = {}
    return [row for row in _coverage(vault, provider, session_id)["receipts"]
            if _valid_receipt(vault, row, provider, session_id, cache)]


def verified_receipt(vault, provider, session_id, capture_id):
    """An existing ID that no longer verifies must not be silently reused for a new capture."""
    rows = _coverage(vault, provider, session_id)["receipts"]
    receipt = next((r for r in rows if r["id"] == capture_id), None)
    if receipt is not None and not _valid_receipt(vault, receipt, provider, session_id):
        raise VaultError("Stored checkpoint no longer verifies; review the receipt and its daily anchors")
    return receipt


def acknowledged_receipt(vault, provider, session_id, turn_key):
    """A live offset is a pointer to a verified transcript receipt, never evidence on its own."""
    path = vault.state / "live" / (source_key(provider, session_id) + ".json")
    try:
        ack = json.loads(read_text(path))
        if not isinstance(ack, dict) or ack.get("turn_key") != turn_key or type(ack.get("through")) is not int:
            return None
        receipt = verified_receipt(vault, provider, session_id, ack.get("receipt_id"))
    except (OSError, ValueError, VaultError):
        return None
    if (receipt and receipt["ranges"] and receipt["ranges"][-1]["end"] == ack["through"]
            and receipt["disposition"] == ack.get("status")):
        return receipt
    return None


def capture_marker(capture_id):
    return f"<!-- vault-capture:{capture_id} -->"


def anchor_valid(vault, anchor, capture_id=None, cache=None):
    """Proof is one whole real session, never a substring, example or neighboring section."""
    if not isinstance(anchor, dict) or not isinstance(anchor.get("path"), str):
        return False
    try:
        fragment = anchor["text"]
        if not isinstance(fragment, str) or len(fragment) < 24 or sha(fragment.encode()) != anchor["sha256"]:
            return False
        if capture_id and fragment.splitlines()[1:2] != [capture_marker(capture_id)]:
            return False
        path = anchor["path"]
        cache = {} if cache is None else cache
        if path not in cache:
            info = vault.inspect(path)
            rel = Path(info["path"])
            if not is_daily(rel) or rel.parts[0] != "01 - Daily Notes":
                return False
            dt.date.fromisoformat(rel.stem)
            cache[path] = {sha(block.encode()) for block in daily_session_blocks(info["text"] or "")}
        # A later append may have added blank lines to the preceding session.
        return sha(fragment.rstrip().encode()) in cache[path]
    except (KeyError, OSError, ValueError, VaultError):
        return False


def record_receipt(vault, provider, session_id, receipt):
    if not _valid_receipt(vault, receipt, provider, session_id):
        raise VaultError("Cannot record a receipt without valid source evidence and coverage")
    path = receipt_path(vault, provider, session_id)
    with file_lock(vault.state / "locks" / (source_key(provider, session_id) + ".receipt.lock")):
        state = _coverage(vault, provider, session_id)
        existing = next((r for r in state["receipts"] if r["id"] == receipt["id"]), None)
        if existing is not None:
            if existing != receipt:
                raise VaultError("Checkpoint ID already belongs to a different receipt")
            return
        state["receipts"].append(receipt)
        atomic_json(path, state)
