"""Streaming Claude/Codex transcript adapters and verifiable coverage receipts."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import re

from vault_core import VaultError, atomic_json, file_lock, iso_normalize, read_text, sha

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
    except (TypeError, ValueError):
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
                yield {"id": sha(f"{provider}:{start}:{digest}:{number}".encode()), "start": start, "end": end,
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


def verified_receipts(vault, provider, session_id):
    path = receipt_path(vault, provider, session_id)
    if not path.exists():
        return []
    data = json.loads(read_text(path))
    valid = []
    for receipt in data.get("receipts", []):
        disposition = receipt.get("disposition")
        if disposition == "trivial":
            if receipt.get("reason") and receipt.get("evidence"):
                valid.append(receipt)
        elif disposition in ("captured", "already_covered"):
            anchors = receipt.get("anchors", [])
            if anchors and all(anchor_valid(vault, anchor) for anchor in anchors):
                valid.append(receipt)
    return valid


def anchor_valid(vault, anchor):
    try:
        info = vault.inspect(anchor["path"])
        text = info["text"] or ""
        fragment = anchor["text"]
        if not isinstance(fragment, str) or len(fragment) < 24:
            return False
        # Proof is a complete daily session fragment, not an mtime or note name.
        return "01 - Daily Notes/" in info["path"] and fragment in text and sha(fragment.encode()) == anchor["sha256"]
    except (KeyError, OSError, VaultError):
        return False


def record_receipt(vault, provider, session_id, receipt):
    path = receipt_path(vault, provider, session_id)
    with file_lock(vault.state / "locks" / (source_key(provider, session_id) + ".receipt.lock")):
        state = json.loads(read_text(path)) if path.exists() else {"version": 2, "provider": provider, "session_id": session_id, "receipts": []}
        if not any(x.get("id") == receipt["id"] for x in state["receipts"]):
            state["receipts"].append(receipt)
            atomic_json(path, state)
