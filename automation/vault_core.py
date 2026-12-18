"""Shared, stdlib-only vault validation, locking, snapshots and verified commits.

Markdown is canonical. State files contain operational receipts, never a second
knowledge store. No provider calls or scheduled tasks are started by importing.
"""
from __future__ import annotations

import codecs
import contextlib
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import uuid

HERE = Path(__file__).resolve().parent


def brain_config():
    """The neutral home's ~/.agent-brain/config.json, or {} when absent or unreadable. Never raises."""
    try:
        data = json.loads((Path.home() / ".agent-brain" / "config.json").read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:  # unreadable config, undeterminable home: the config simply does not take part
        return {}


def _config_vault_root():
    value = brain_config().get("vault_root")
    return value if isinstance(value, str) and value else None


DEFAULT_AUTOMATION = Path(os.environ.get("BRAIN_AUTOMATION_DIR") or os.environ.get("VAULT_AUTOMATION_DIR") or HERE).expanduser()
# Resolution order for the vault: environment, then config.json, then the default folder.
DEFAULT_VAULT = Path(os.environ.get("BRAIN_VAULT_ROOT") or _config_vault_root() or Path.home() / "Documents" / "Brain").expanduser()
DEFAULT_STATE = Path(os.environ.get("BRAIN_STATE_DIR") or DEFAULT_AUTOMATION / "state-v2").expanduser()
DEFAULT_BACKUPS = Path(os.environ.get("BRAIN_BACKUPS_DIR") or DEFAULT_VAULT.parent / (DEFAULT_VAULT.name + " Backups") / "versions").expanduser()
# Packaged defaults. The installed vault-schema.json is the user's file and is never replaced on upgrade,
# so every key the code reads has a default here: a key added in a later release cannot break an older file.
DEFAULT_SCHEMA = {
    "version": 2,
    "required": ["status", "project", "type", "updated_by", "updated"],
    "optional": ["aliases"],
    "status": ["active", "completed", "parked", "idea", "archived"],
    "project": ["example-project", "personal", "meta"],
    "type": ["index", "reference", "guide", "plan", "log"],
    "signature_pattern": "^[a-z0-9][a-z0-9 ._-]{0,79}$",
    "legacy_signatures": ["claude", "codex"],
    "non_model_signatures": ["human", "automation", "unknown-model"],
    "model_labels": {},
    "exempt": ["09 - Archive/Old Memory"],
    "daily_sections": ["What Got Done", "What's Still In Progress", "Decisions Made", "Notes Touched", "Profile Updates"],
    # Written only when they have content; every other daily section always appears.
    "daily_optional_sections": ["Profile Updates"],
    "project_pattern": "^[a-z0-9]+(?:-[a-z0-9]+)*$",
    "project_allowlist": None,
    "folder_projects": {"01": "personal", "02": "example-project", "10": "meta"},
    # Two-digit prefixes of the top-level folders that must carry a same-named index note.
    "index_folders": ["02", "03", "04", "05", "06", "07"],
}


def load_schema(path=None):
    """The user's vault-schema.json laid over the packaged defaults; a missing file means the defaults."""
    path = Path(path) if path else HERE / "vault-schema.json"
    try:
        user = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        user = {}
    if not isinstance(user, dict):
        raise ValueError(f"{path} must hold a JSON object")
    return {**DEFAULT_SCHEMA, **user}


SCHEMA = load_schema()
DAILY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")


class VaultError(Exception):
    pass


class Conflict(VaultError):
    pass


def now():
    return dt.datetime.now().astimezone()


MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December")
ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)")
READABLE_TIME = re.compile(r"([A-Za-z]+) ([1-9]\d?), (\d{4}) at (1[0-2]|[1-9]):([0-5]\d):([0-5]\d)(\.\d+)? (AM|PM) \(UTC([+-](?:[01]\d|2[0-3]):[0-5]\d)\)")


def iso_normalize(value):
    """An ISO timestamp every supported Python parses: Z as +00:00, fractions padded or cut to six digits."""
    value = str(value).replace("Z", "+00:00")
    return re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], value, count=1)


def parse_note_time(value):
    if ISO_TIME.fullmatch(value):
        return dt.datetime.fromisoformat(iso_normalize(value))
    match = READABLE_TIME.fullmatch(value)
    if not match:
        raise ValueError("Invalid note time")
    month, day, year, hour, minute, second, fraction, period, offset = match.groups()
    hour = int(hour) % 12 + (12 if period == "PM" else 0)
    return dt.datetime.fromisoformat(iso_normalize(f"{year}-{MONTHS.index(month) + 1:02}-{int(day):02}T{hour:02}:{minute}:{second}{fraction or ''}{offset}"))


def format_note_time(at=None):
    at = now() if at is None else at
    if at.utcoffset() is None:
        raise ValueError("Note time requires a timezone")
    offset = at.strftime("%z")
    fraction = (f".{at.microsecond:06}".rstrip("0") if at.microsecond else "")
    return (f"{MONTHS[at.month - 1]} {at.day}, {at.year:04} at {at.hour % 12 or 12}:"
            f"{at.minute:02}:{at.second:02}{fraction} {'AM' if at.hour < 12 else 'PM'} "
            f"(UTC{offset[:3]}:{offset[3:5]})")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def text_bytes(text):
    return text.encode("utf-8")


def read_text(path):
    return Path(path).read_bytes().decode("utf-8-sig")


def model_label(model_id):
    """Label a VERIFIED runtime model id; never infer it from an agent brand."""
    if not isinstance(model_id, str) or not model_id.strip():
        raise VaultError("Actual model id is required; do not guess from the client name")
    name = model_id.strip().lower()
    if name == "auto":
        raise VaultError("Actual model id is required; 'auto' is a selector, not a verified model")
    if name in SCHEMA["model_labels"]:
        return SCHEMA["model_labels"][name]
    # Client and cloud decorations are not part of the model: a context suffix (`[1m]`), a provider
    # prefix (`us.anthropic.`), a revision (`-v1:0`) and a release date (`-20250514`, `@20250514`).
    core_id = re.sub(r"\[[^\]]*\]$", "", name).strip()
    if core_id in SCHEMA["model_labels"]:
        return SCHEMA["model_labels"][core_id]
    claude = re.search(r"claude-.*", core_id)
    if claude:
        bare = re.sub(r"(?:-v\d+(?::\d+)?)?$", "", claude.group(0))
        bare = re.sub(r"[-@]\d{8}$", "", bare)
        match = (re.fullmatch(r"claude-(?P<family>[a-z]+)-(?P<major>\d{1,2})(?:[.-](?P<minor>\d{1,2}))?", bare)
                 or re.fullmatch(r"claude-(?P<major>\d{1,2})(?:[.-](?P<minor>\d{1,2}))?-(?P<family>[a-z]+)", bare))
        if match:
            return match["family"] + " " + match["major"] + ("." + match["minor"] if match["minor"] else "")
    name = core_id
    if not re.fullmatch(SCHEMA["signature_pattern"], name):
        raise VaultError("Invalid model identifier")
    if name in SCHEMA["legacy_signatures"]:
        raise VaultError("New model-authored entries need the model, not claude/codex")
    return name


def scalar(raw):
    raw = raw.strip()
    if raw.startswith('"'):
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise VaultError("Malformed quoted scalar") from exc
        if not isinstance(value, str):
            raise VaultError("Expected a scalar string")
        return value
    if raw.startswith("'"):
        if not raw.endswith("'") or len(raw) < 2:
            raise VaultError("Unclosed quoted scalar")
        return raw[1:-1].replace("''", "'")
    value = re.split(r"\s+#", raw, maxsplit=1)[0].rstrip()
    if not value or value[0] in "[{|>" or value in ("null", "~"):
        raise VaultError("Required fields must be nonempty scalar strings")
    return value


def frontmatter(text):
    """Parse this vault's deliberately flat YAML contract, rejecting ambiguity.

    Required fields are scalars. Aliases accepts an inline string list or an
    indented/block sequence. General YAML nesting/tags are outside this schema.
    """
    text = text.lstrip("\ufeff")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise VaultError("Missing opening frontmatter fence")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise VaultError("Missing closing frontmatter fence")
    fields = {}
    alias_sequence = False
    for line in lines[1:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if alias_sequence and re.match(r"^\s*-\s+", line):
            fields["aliases"].append(scalar(re.sub(r"^\s*-\s+", "", stripped)))
            continue
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*):\s*(.*?)\s*$", line)
        if not match:
            raise VaultError("Unsupported or malformed YAML line: " + stripped[:80])
        key, raw = match.groups()
        if key in fields:
            raise VaultError("Duplicate frontmatter key: " + key)
        alias_sequence = False
        if key == "aliases":
            if not raw:
                fields[key] = []
                alias_sequence = True
            elif raw.startswith("[") and raw.endswith("]"):
                inner = raw[1:-1].strip()
                # Existing aliases are simple strings. Reject nested syntax.
                fields[key] = [scalar(x) for x in re.split(r",\s*(?=(?:[^\"]*\"[^\"]*\")*[^\"]*$)", inner)] if inner else []
            else:
                fields[key] = [scalar(raw)]
        else:
            fields[key] = scalar(raw)
    return fields, "".join(lines[end + 1:])


def is_daily(path):
    p = Path(path)
    return "01 - Daily Notes" in p.parts and bool(DAILY_RE.fullmatch(p.name))


def validate(text, path="note.md"):
    issues = []
    try:
        fields, body = frontmatter(text)
    except VaultError as exc:
        return [str(exc)]
    missing = set(SCHEMA["required"]) - fields.keys()
    extra = fields.keys() - set(SCHEMA["required"] + SCHEMA["optional"])
    if missing:
        issues.append("Missing required keys: " + ", ".join(sorted(missing)))
    if extra:
        issues.append("Undeclared keys: " + ", ".join(sorted(extra)))
    for key in ("status", "type"):
        if key in fields and fields[key] not in SCHEMA[key]:
            issues.append("Invalid " + key + ": " + fields[key])
    if "project" in fields:
        allowlist = SCHEMA.get("project_allowlist")
        if not re.fullmatch(SCHEMA["project_pattern"], fields["project"]) or (allowlist is not None and fields["project"] not in allowlist):
            issues.append("Invalid project: " + fields["project"])
    if "updated_by" in fields and not re.fullmatch(SCHEMA["signature_pattern"], fields["updated_by"]):
        issues.append("Invalid model signature")
    if "updated" in fields:
        try:
            manual_template = str(path).replace("\\", "/").endswith("10 - Resources/Templates/Manual Daily Note Template.md")
            if manual_template and fields["updated"] == "{{date:YYYY-MM-DD}}":
                pass  # The single output template is expanded by Obsidian.
            elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", fields["updated"]):
                dt.date.fromisoformat(fields["updated"])
            else:
                parse_note_time(fields["updated"])
        except ValueError:
            issues.append("updated must be a readable local timestamp with timezone, a legacy ISO timestamp, or a YYYY-MM-DD date")
    if is_daily(path):
        for key, value in (("status", "active"), ("project", "personal"), ("type", "log")):
            if fields.get(key) != value:
                issues.append("Daily note requires " + key + ": " + value)
    return issues


def restamp(text, signer, date=None):
    if not re.fullmatch(SCHEMA["signature_pattern"], signer):
        raise VaultError("Invalid signer")
    fields, _ = frontmatter(text)
    newline = "\r\n" if "\r\n" in text else "\n"
    # Replace only the leading fenced block, never matches in body examples.
    lines = text.splitlines(keepends=True)
    fence = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    header = "".join(lines[:fence + 1])
    for key, value in (("updated_by", signer), ("updated", date or format_note_time(now().replace(microsecond=0)))):
        pattern = re.compile(r"^" + key + r":[^\r\n]*", re.M)
        if key in fields:
            header = pattern.sub(key + ": " + value, header, count=1)
        else:
            pos = header.rfind("---")
            header = header[:pos] + key + ": " + value + newline + header[pos:]
    return header + "".join(lines[fence + 1:])


def ensure_new_daily_sections(text):
    if text.strip() and not text.lstrip().startswith("## Session"):
        raise VaultError("Only complete new session sections may be appended")
    blocks = re.split(r"(?=^## Session\b)", text, flags=re.M)
    for block in blocks:
        if not block.startswith("## Session"):
            continue
        heading = block.splitlines()[0]
        if not re.search(r"\d{1,2}:\d{2}(?:\s*[AP]M)?", heading, re.I):
            raise VaultError("New session heading requires local time")
        if not re.search(r"`[a-z0-9][a-z0-9 ._-]*`\s*$", heading):
            raise VaultError("New session heading requires model signature")
        found = re.findall(r"^### (.+?)\r?$", block, re.M)
        optional = SCHEMA.get("daily_optional_sections", [])
        ordered = [name for name in SCHEMA["daily_sections"] if name in found]
        missing = [name for name in SCHEMA["daily_sections"] if name not in optional and name not in found]
        # Known sections, each once, in schema order; only the optional ones may be left out.
        if found != ordered or missing:
            raise VaultError("New session must contain the ordered daily sections; only "
                             + (", ".join(optional) or "none") + " may be omitted")


def assert_daily_append(before, after):
    """Existing session bytes are immutable; only frontmatter and the Open line may change.

    Daily notes written before November 2026 carry a `## Index` block; its lines stay as they are."""
    if not before:
        _, body = frontmatter(after)
        match = re.search(r"^## Session\b", body, re.M)
        if not match:
            raise VaultError("New daily note requires a session")
        ensure_new_daily_sections(body[match.start():])
        return
    _, old_body = frontmatter(before)
    _, new_body = frontmatter(after)
    old_match = re.search(r"^## Session\b", old_body, re.M)
    new_match = re.search(r"^## Session\b", new_body, re.M)
    old_prefix = old_body[:old_match.start()] if old_match else old_body
    new_prefix = new_body[:new_match.start()] if new_match else new_body
    old_sessions = old_body[old_match.start():] if old_match else ""
    new_sessions = new_body[new_match.start():] if new_match else ""
    if not new_sessions.startswith(old_sessions):
        raise VaultError("Existing daily session bytes changed")
    added = new_sessions[len(old_sessions):]
    ensure_new_daily_sections(added.lstrip("\r\n"))

    def prefix_parts(prefix):
        prefix = re.sub(r"^\*\*Open for tomorrow:\*\*[^\r\n]*", "**Open for tomorrow:**", prefix, flags=re.M)
        match = re.search(r"^## Index[ \t]*\r?$", prefix, re.M)
        if not match:
            return prefix, None  # no legacy Index block: the whole header is compared
        return prefix[:match.end()], prefix[match.end():].splitlines(keepends=True)
    old_head, old_index = prefix_parts(old_prefix)
    new_head, new_index = prefix_parts(new_prefix)
    if old_head != new_head or (old_index is None) != (new_index is None):
        raise VaultError("Daily header outside frontmatter/Open changed")
    if old_index is None:
        return
    pos = 0
    for line in new_index:
        if pos < len(old_index) and line == old_index[pos]:
            pos += 1
        elif line.strip() and not (line.startswith("- **") and re.search(r"`\([a-z0-9][a-z0-9 ._-]*\)`\s*$", line)):
            raise VaultError("Only signed Index bullets may be inserted")
    if pos != len(old_index):
        raise VaultError("An existing daily Index line changed or disappeared")


@contextlib.contextmanager
def file_lock(path, timeout=15):
    """OS-held advisory lock; a terminated process releases it automatically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    if handle.seek(0, 2) == 0:
        handle.write(b"0")
        handle.flush()
    deadline = time.monotonic() + timeout
    while True:
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() >= deadline:
                handle.close()
                raise Conflict("Lock timeout: " + path.name)
            time.sleep(0.05)
    try:
        yield
    finally:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def atomic_bytes(path, data, *, create_only=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temp.open("xb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        # On Windows an editor, indexer or scanner can hold the target for a moment.
        for attempt in range(6):
            try:
                if create_only:
                    # Atomic no-clobber publication, even against an editor outside our lock.
                    # Windows rename refuses an existing destination; POSIX rename would replace it.
                    if os.name == "nt":
                        os.rename(temp, path)
                    else:
                        os.link(temp, path)
                else:
                    os.replace(temp, path)
                break
            except FileExistsError as exc:
                if create_only:
                    raise Conflict("Restore or resume target appeared before publication") from exc
                raise
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        temp.unlink(missing_ok=True)


def atomic_json(path, data):
    atomic_bytes(path, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))


def append_jsonl(path, data, state=DEFAULT_STATE):
    path = Path(path)
    lock = Path(state) / "locks" / (sha(str(path.resolve()).encode()) + ".lock")
    with file_lock(lock):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab") as out:
            out.write((json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())


SNAPSHOT_ID = re.compile(r"[A-Za-z0-9_-]{1,120}")
SNAPSHOT_HASH = re.compile(r"[0-9a-f]{64}")


def _snapshot_stat(path, *, directory=False):
    """Reject links, junctions and non-regular files before opening any snapshot data."""
    info = path.lstat()
    plain = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not plain or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise VaultError("Not a plain snapshot directory or file")
    return info


def _snapshot_object(pairs):
    data = dict(pairs)
    if len(pairs) != len(data):
        raise VaultError("Duplicate snapshot manifest key")
    return data


def _read_snapshot(directory):
    """Read a single bounded, ordinary manifest, never through a linked directory."""
    path = directory / "manifest.json"
    try:
        _snapshot_stat(directory, directory=True)
        info = _snapshot_stat(path)
    except FileNotFoundError as exc:
        raise VaultError("No such transaction or missing manifest: " + directory.name) from exc
    if info.st_size > 2 * 1024 * 1024:
        raise VaultError("Oversized snapshot manifest")
    try:
        data = json.loads(read_text(path), object_pairs_hook=_snapshot_object)
    except (ValueError, RecursionError) as exc:
        raise VaultError("Unreadable snapshot manifest") from exc
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 2:
        raise VaultError("Unknown snapshot format")
    return data


def _snapshot_record(vault, txid):
    if not isinstance(txid, str) or not SNAPSHOT_ID.fullmatch(txid):
        raise VaultError("Invalid snapshot id")
    data = _read_snapshot(vault.backups / txid)
    if data.get("root") != str(vault.root) or data.get("transaction_id") != txid:
        raise VaultError("Snapshot belongs to another vault or transaction")
    return data


def snapshot_manifest(vault, txid):
    """Recognize the writer's v2 format. Never guess ownership, file names or age."""
    data = _snapshot_record(vault, txid)
    _validate_snapshot(data)
    return data


def _snapshot_text(value):
    # JSON permits escaped lone surrogates which the UTF-8 writer cannot emit or re-save.
    return isinstance(value, str) and not re.search(r"[\ud800-\udfff]", value)


def _validate_snapshot(data):
    known = {"version", "transaction_id", "root", "time", "signer", "reason", "status", "files", "completed_at", "error"}
    if data.keys() - known:
        raise VaultError("Unknown snapshot manifest fields")
    if (data.get("status") not in ("committed", "prepared", "interrupted", "abandoned")
            or not _snapshot_text(data.get("signer")) or not _snapshot_text(data.get("reason"))
            or not _snapshot_text(data.get("error", ""))):
        raise VaultError("Unknown snapshot status or identity")
    for field in ("time", "completed_at"):
        if field == "completed_at" and field not in data and data["status"] != "committed":
            continue
        value = data.get(field)
        if not isinstance(value, str) or not ISO_TIME.fullmatch(value):
            raise VaultError("Invalid snapshot timestamp")
        try:
            parse_note_time(value)
        except ValueError as exc:
            raise VaultError("Invalid snapshot timestamp") from exc

    files = data.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= 100:
        raise VaultError("Invalid snapshot file list")
    seen = set()
    for i, item in enumerate(files):
        if not isinstance(item, dict) or set(item) != {"path", "before", "after", "before_sha256", "after_sha256"}:
            raise VaultError("Invalid snapshot file entry")
        note = item["path"]
        if not _snapshot_text(note) or "\0" in note or "\\" in note or note in seen:
            raise VaultError("Invalid or duplicate snapshot note path")
        path = Path(note)
        if (path.as_posix() != note or path.anchor or re.match(r"^[A-Za-z]:", note)
                or any(part.startswith(".") for part in path.parts) or path.suffix.lower() != ".md"):
            raise VaultError("Invalid snapshot note path")
        seen.add(note)
        before, after = item["before_sha256"], item["after_sha256"]
        if (item["before"] != f"{i}.before" or item["after"] != f"{i}.after"
                or not isinstance(after, str) or not SNAPSHOT_HASH.fullmatch(after) or before == after
                or (before is not None and (not isinstance(before, str) or not SNAPSHOT_HASH.fullmatch(before)))):
            raise VaultError("Invalid snapshot file name or hash")


def snapshot_time(manifest):
    """A resumed transaction may finish long after its bytes were prepared."""
    return manifest["completed_at"] if manifest["status"] == "committed" else manifest["time"]


def _current_hash(path):
    try:
        return sha(path.read_bytes())
    except FileNotFoundError:
        return None


def _snapshot_bytes(directory, entry, side):
    path = directory / entry[side]
    _snapshot_stat(path)
    data = path.read_bytes()
    if sha(data) != entry[side + "_sha256"]:
        raise VaultError("Snapshot hash mismatch")
    return data


def _verified_size(path, digest, *, raw=False):
    size = _snapshot_stat(path).st_size
    actual = hashlib.sha256()
    decoder = None if raw else codecs.getincrementaldecoder("utf-8")()
    try:
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(128 * 1024), b""):
                actual.update(block)
                if decoder:
                    decoder.decode(block)
            if decoder:
                decoder.decode(b"", final=True)
    except UnicodeDecodeError as exc:
        raise VaultError("Unreadable UTF-8 snapshot image") from exc
    if actual.hexdigest() != digest:
        raise VaultError("Snapshot hash mismatch")
    return size


def verify_snapshot(directory, manifest, *, exact=True, allow_raw_before=False):
    """Check every payload and, for destructive operations, the exact flat layout."""
    expected = {item[side]: item[side + "_sha256"] for side in ("after", "before")
                for item in manifest["files"] if item[side + "_sha256"] is not None}
    if exact and {p.name for p in directory.iterdir()} != expected.keys() | {"manifest.json"}:
        raise VaultError("Unexpected or missing snapshot files")
    # Recovery can preserve a damaged current file byte-for-byte. It is not a
    # usable text restore point and must not displace an older good copy at prune.
    sizes = {name: _verified_size(directory / name, digest, raw=allow_raw_before and name.endswith(".before"))
             for name, digest in expected.items()}
    sizes["manifest.json"] = _snapshot_stat(directory / "manifest.json").st_size
    return sizes


class Vault:
    def __init__(self, root=DEFAULT_VAULT, state=DEFAULT_STATE, backups=DEFAULT_BACKUPS):
        self.root = Path(root).resolve()
        self.state = Path(state).resolve()
        self.backups = Path(backups).resolve()

    def path(self, value, frozen=False):
        value = str(value).replace("\\", "/")
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        candidate = candidate.resolve()
        try:
            relative = candidate.relative_to(self.root)
        except ValueError as exc:
            raise VaultError("Path escapes vault") from exc
        if candidate.suffix.lower() != ".md" or any(p.startswith(".") for p in relative.parts):
            raise VaultError("Only visible Markdown notes are writable")
        if not frozen and any(relative.as_posix().startswith(p + "/") for p in SCHEMA["exempt"]):
            raise VaultError("Frozen archive is read-only")
        return candidate

    def inspect(self, value):
        path = self.path(value)
        data = path.read_bytes() if path.exists() else None
        return {"path": path.relative_to(self.root).as_posix(), "sha256": sha(data) if data is not None else None,
                "text": data.decode("utf-8-sig") if data is not None else None}

    def notes(self):
        return sorted(p for p in self.root.rglob("*.md") if not any(x.startswith(".") for x in p.relative_to(self.root).parts)
                      and not any(p.relative_to(self.root).as_posix().startswith(x + "/") for x in SCHEMA["exempt"]))

    def commit(self, operations, signer, reason, transaction_id=None, restore=False):
        if not operations:
            raise VaultError("Empty commit is not a verified write")
        if len(operations) > 100:
            raise VaultError("Commit exceeds the 100-note bound")
        if signer in SCHEMA["legacy_signatures"] and not restore:
            raise VaultError("New writes require the runtime model signature")
        txid = transaction_id or (now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex)
        if not isinstance(txid, str) or not SNAPSHOT_ID.fullmatch(txid):
            raise VaultError("Invalid transaction id")
        directory = self.backups / txid
        with file_lock(self.state / "locks" / "commits.lock"):
            previous = None
            if os.path.lexists(directory):
                previous = snapshot_manifest(self, txid)
                if previous["signer"] != signer or previous["reason"] != reason:
                    raise VaultError("Transaction identity does not match the prepared commit")
                if previous["status"] != "abandoned":
                    return self._finish(previous)

            # Prepare in a private staging area. A refusal must never erase an existing
            # folder, even if its name happens to match the requested transaction id.
            self.backups.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.backups, prefix=".prepare-") as temp:
                stage = Path(temp) / "snapshot"
                prepared = self._prepare(operations, signer, restore, stage)
                if not prepared:
                    return {"status": "unchanged", "files": [], "transaction_id": None}
                manifest = {"version": 2, "transaction_id": txid, "root": str(self.root), "time": now().isoformat(),
                            "signer": signer, "reason": reason, "status": "prepared", "files": prepared}
                _validate_snapshot(manifest)
                atomic_json(stage / "manifest.json", manifest)
                if _read_snapshot(stage) != manifest:
                    raise VaultError("Prepared snapshot manifest changed")
                verify_snapshot(stage, manifest, allow_raw_before=restore)
                self._publish_snapshot(stage, directory, previous)
            return self._finish(manifest, fresh=True, restoring=restore)

    def _publish_snapshot(self, stage, directory, previous):
        archived = None
        if previous is not None:
            # Older writers could mislabel a partial write as abandoned. Preserve
            # those bytes on an explicit same-id retry rather than deleting them.
            if snapshot_manifest(self, directory.name) != previous:
                raise Conflict("Abandoned snapshot changed during preparation")
            verify_snapshot(directory, previous)
            archived = self.backups / (".abandoned-" + uuid.uuid4().hex)
            directory.rename(archived)
        if os.path.lexists(directory):
            raise Conflict("Snapshot directory already exists")
        try:
            stage.rename(directory)
        except OSError:
            if archived is not None and not os.path.lexists(directory):
                archived.rename(directory)
            raise

    def _snapshot_target(self, relative):
        path = self.path(relative)
        if path.relative_to(self.root).as_posix() != relative:
            raise Conflict("Snapshot note now resolves to a different target: " + relative)
        return path

    def _finish(self, manifest, *, fresh=False, restoring=False):
        """Apply one prepared transaction while holding commits.lock. A retry never re-prepares it."""
        txid, prepared = manifest["transaction_id"], manifest["files"]
        directory = self.backups / txid
        receipt = {"status": "committed", "transaction_id": txid, "files": prepared}
        if manifest["status"] == "committed":
            return receipt
        if manifest["status"] == "abandoned":
            raise VaultError("Abandoned transaction; review the current notes and rebuild the commit")
        if not fresh:
            # Check every before and after image before applying even the first member.
            # Unrelated files left by a crash are neither required nor removed by resume.
            verify_snapshot(directory, manifest, exact=False, allow_raw_before=True)

        # A prior process may have died after replace but before recording progress.
        # An editor can then change the note again; zero matching hashes proves nothing.
        may_have_written = not fresh
        try:
            for entry in prepared:
                actual = _current_hash(self._snapshot_target(entry["path"]))
                if actual not in (entry["before_sha256"], entry["after_sha256"]):
                    raise Conflict("Concurrent edit detected: " + entry["path"])
            for entry in prepared:
                path = self._snapshot_target(entry["path"])
                actual = _current_hash(path)
                if actual == entry["after_sha256"]:
                    if restoring and entry["before_sha256"] is None:
                        raise Conflict("Restore target already exists")
                    continue
                if actual != entry["before_sha256"]:
                    raise Conflict("Concurrent edit detected before replace")
                after = _snapshot_bytes(directory, entry, "after")
                may_have_written = True
                if entry["before_sha256"] is None and (restoring or not fresh):
                    atomic_bytes(path, after, create_only=True)
                else:
                    atomic_bytes(path, after)
                if _current_hash(path) != entry["after_sha256"]:
                    raise Conflict("Write verification failed")
            manifest.pop("error", None)
            manifest.update(status="committed", completed_at=now().isoformat())
            atomic_json(directory / "manifest.json", manifest)
            return receipt
        except Exception as exc:
            matched = 0
            for entry in prepared:
                try:
                    matched += _current_hash(self._snapshot_target(entry["path"])) == entry["after_sha256"]
                except (OSError, VaultError):
                    may_have_written = True
            interrupted = may_have_written or matched > 0
            manifest.pop("completed_at", None)
            manifest["status"] = "interrupted" if interrupted else "abandoned"
            manifest["error"] = f"{type(exc).__name__}: {exc}"[:400]
            try:
                atomic_json(directory / "manifest.json", manifest)
            except OSError as error:
                raise VaultError(f"Commit {txid} stopped; could not record its status. "
                                 f"Review the notes before `vaultctl.py resume {txid}`") from error
            if not interrupted:
                raise
            kind = Conflict if isinstance(exc, Conflict) else VaultError
            raise kind(f"Commit {txid} stopped after {matched} of {len(prepared)} notes matched the prepared bytes "
                       f"({type(exc).__name__}: {exc}). Review conflicts before `vaultctl.py resume {txid}`") from exc

    def _prepare(self, operations, signer, restore, directory):
        """Validate every operation and snapshot its before/after bytes; nothing in the vault changes here."""
        prepared = []
        seen = set()
        for op in operations:
            path = self._snapshot_target(op["path"]) if restore else self.path(op["path"])
            rel = path.relative_to(self.root).as_posix()
            if rel in seen:
                raise VaultError("Duplicate operation path")
            seen.add(rel)
            before = path.read_bytes() if path.exists() else None
            expected = op.get("expected_sha256")
            if expected != (sha(before) if before is not None else None):
                raise Conflict("File changed before commit: " + rel)
            old = before.decode("utf-8-sig") if before is not None and not (restore and "content" in op) else ""
            formatting_time = op.get("format_updated") is True
            if formatting_time:
                if restore or before is None or set(op) != {"path", "expected_sha256", "format_updated"}:
                    raise VaultError("Timestamp formatting requires only an existing path, hash and format_updated")
                fields, _ = frontmatter(old)
                new = restamp(old, fields["updated_by"], format_note_time(parse_note_time(fields["updated"])))
            elif "content" in op:
                if before is not None and is_daily(path) and not restore:
                    raise VaultError("Existing daily notes require targeted edits/append")
                new = op["content"]
            else:
                new = old
                for edit in op.get("edits", []):
                    find = edit["old"]
                    if not find or new.count(find) != 1:
                        raise Conflict("Targeted edit must match exactly once: " + rel)
                    new = new.replace(find, edit["new"], 1)
                new += op.get("append", "")
            if not restore:
                if formatting_time:
                    pass  # Preserve the original writer and instant; only format metadata.
                elif rel != "10 - Resources/Templates/Manual Daily Note Template.md":
                    # An untouched note keeps its writer and time, whoever asks.
                    if before is not None and new == old:
                        continue
                    new = restamp(new, signer)
                else:
                    template_fields, _ = frontmatter(new)
                    if template_fields.get("updated_by") != "human" or template_fields.get("updated") != "{{date:YYYY-MM-DD}}":
                        raise VaultError("Manual output template requires human and the date token")
                problems = validate(new, path)
                if problems:
                    raise VaultError(rel + ": " + "; ".join(problems))
                if is_daily(path):
                    assert_daily_append(old, new)
            after = new.encode("utf-8")
            if before == after:
                continue
            entry = {"path": rel, "before_sha256": sha(before) if before is not None else None,
                     "after_sha256": sha(after), "before": str(len(prepared)) + ".before",
                     "after": str(len(prepared)) + ".after"}
            prepared.append(entry)
            directory.mkdir(parents=True, exist_ok=True)
            if before is not None:
                atomic_bytes(directory / entry["before"], before)
            atomic_bytes(directory / entry["after"], after)
        return prepared

    def _snapshot_records(self):
        """Only locally owned manifests. Keep unrelated folders out of note-level lookups."""
        try:
            entries = os.scandir(self.backups)
        except FileNotFoundError:
            return
        with entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        yield Path(entry.path), _snapshot_record(self, entry.name)
                except (OSError, VaultError):
                    continue

    def unfinished(self):
        """Both prepared and interrupted transactions may have reached the vault before a stop."""
        found = []
        for directory, manifest in self._snapshot_records():
            if manifest.get("status") not in ("interrupted", "prepared"):
                continue
            row = {"transaction_id": directory.name, "status": manifest["status"], "time": None, "reason": None, "notes": []}
            try:
                _validate_snapshot(manifest)
                row.update(time=manifest["time"], reason=manifest["reason"], notes=[item["path"] for item in manifest["files"]])
                verify_snapshot(directory, manifest, exact=False, allow_raw_before=True)
            except (OSError, VaultError) as exc:
                row["problem"] = str(exc) if isinstance(exc, VaultError) else type(exc).__name__
            found.append(row)
        return sorted(found, key=lambda row: (str(row["time"]), row["transaction_id"]))

    def restore_points(self, relative_path):
        """Read-only lookup. Verify only the requested payloads and return metadata, never contents."""
        path = self.path(relative_path)
        rel = path.relative_to(self.root).as_posix()
        current = _current_hash(path)
        versions, unavailable = [], []
        for directory, manifest in self._snapshot_records():
            try:
                _validate_snapshot(manifest)
            except VaultError:
                continue
            if current is None and manifest["status"] != "committed":
                continue
            entry = next((item for item in manifest["files"] if item["path"] == rel), None)
            if not entry:
                continue
            for image in ("after", "before") if current is None else ("before",):
                digest = entry[image + "_sha256"]
                if digest is None:
                    continue
                item = {"transaction_id": directory.name, "time": snapshot_time(manifest),
                        "status": manifest["status"], "image": image}
                try:
                    size = _verified_size(directory / entry[image], digest)
                except (OSError, VaultError) as exc:
                    item["reason"] = str(exc) if isinstance(exc, VaultError) else type(exc).__name__
                    unavailable.append(item)
                else:
                    versions.append({**item, "sha256": digest, "bytes": size})
        for rows in (versions, unavailable):
            rows.sort(key=lambda item: (parse_note_time(item["time"]), item["transaction_id"]), reverse=True)
        return {"outcome": "report", "path": rel, "current_sha256": current, "versions": versions, "unavailable": unavailable}

    def resume(self, transaction_id):
        """Finish a transaction from its immutable prepared bytes, never from new instructions."""
        with file_lock(self.state / "locks" / "commits.lock"):
            return self._finish(snapshot_manifest(self, transaction_id))

    def restore(self, snapshot_id, relative_path, expected_sha256, *, image="before"):
        if image not in ("before", "after"):
            raise VaultError("Unknown snapshot image")
        if image == "after" and expected_sha256 is not None:
            raise VaultError("--image after requires --expect-missing")
        # A single verified image can still rescue a note in a damaged transaction.
        with file_lock(self.state / "locks" / "commits.lock"):
            manifest = snapshot_manifest(self, snapshot_id)
            rel = self.path(relative_path).relative_to(self.root).as_posix()
            if expected_sha256 is None:
                if manifest["status"] != "committed":
                    raise VaultError("Recreating a missing note requires a committed snapshot")
                if os.path.lexists(self.root / str(relative_path).replace("\\", "/")):
                    raise Conflict("Expected the restore target to be missing")
            entry = next((x for x in manifest["files"] if x["path"] == rel), None)
            if not entry or entry[image + "_sha256"] is None:
                raise VaultError("Snapshot has no matching version; restore never deletes notes")
            old = _snapshot_bytes(self.backups / snapshot_id, entry, image)
        reason = "Explicit restore from " + snapshot_id + (" (after)" if image == "after" else "")
        try:
            content = old.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise VaultError("Unreadable UTF-8 snapshot image") from exc
        return self.commit([{"path": rel, "expected_sha256": expected_sha256, "content": content}], "human", reason, restore=True)


def daily_path(day):
    day = dt.date.fromisoformat(str(day)) if not isinstance(day, dt.date) else day
    return "01 - Daily Notes/" + day.strftime("%m - %B %Y/%Y-%m-%d.md")


def daily_operation(vault, day, local_time, topic, sections, signer, marker, open_next=None):
    """Construct a targeted daily append. Source marker makes retries idempotent."""
    rel = daily_path(day)
    info = vault.inspect(rel)
    old = info["text"]
    if old and marker in old:
        return None
    if not topic.strip() or any(c in topic for c in "\r\n"):
        raise VaultError("Invalid session topic")
    if any(key not in SCHEMA["daily_sections"] for key in sections):
        raise VaultError("Unknown daily section")
    number = max([int(n) for n in re.findall(r"^## Session (\d+)\b", old or "", re.M)], default=0) + 1
    newline = "\r\n" if old and "\r\n" in old else "\n"
    if old:
        index_ending = re.search(r"^## Index[^\r\n]*(\r?\n)", old, re.M)
        if index_ending:
            newline = index_ending.group(1)
    body = [f"## Session {number} — {local_time}: {topic} — `{signer}`", marker, ""]
    optional = SCHEMA.get("daily_optional_sections", [])
    for heading in SCHEMA["daily_sections"]:
        entries = sections.get(heading) or []
        for entry in entries:
            if not isinstance(entry, str) or "\n" in entry or "\r" in entry:
                raise VaultError("Daily bullets must be single lines")
        # An optional section with nothing to record is left out instead of written as None.
        if heading in optional and not [e for e in entries if e.strip().rstrip(".").lower() != "none"]:
            continue
        body.append("### " + heading)
        body.extend("- " + entry for entry in entries or ["None"])
        body.append("")
    session = newline.join(body)
    # The session heading carries number, time, topic and signer, so a daily note has no Index block.
    # Notes written before November 2026 keep theirs untouched.
    if old is None:
        day_date = dt.date.fromisoformat(day)
        title = day_date.strftime("%A, %B ") + str(day_date.day) + day_date.strftime(", %Y")
        template_path = vault.root / "01 - Daily Notes" / "Daily Note Template.md"
        if not template_path.exists():
            raise VaultError("Canonical daily template is missing")
        template = read_text(template_path)
        # The template's frontmatter remains valid on disk. These explicit
        # placeholders also support the human Daily Notes UI template.
        replacements = {"{{date:dddd, MMMM D, YYYY}}": title, "{{date:YYYY-MM-DD}}": now().date().isoformat(),
                        "{{time:h:mm A}}": local_time, "{{model}}": signer}
        for token, replacement in replacements.items():
            template = template.replace(token, replacement)
        template = re.sub(r"<!--.*?-->", "", template, flags=re.S)
        fields, _ = frontmatter(template)
        # Keep template authority for schema and required body layout; remove
        # its human session stub (and any legacy Index block) and render the verified capture's session.
        prefix = re.split(r"^## (?:Index|Session)\b", template, maxsplit=1, flags=re.M)[0]
        # A function replacement keeps backslashes (Windows paths) literal.
        open_line = "**Open for tomorrow:** " + (open_next or "See Active Priorities.")
        prefix = re.sub(r"^\*\*Open for tomorrow:\*\*[^\n]*", lambda _: open_line, prefix, flags=re.M)
        content = prefix.rstrip() + "\n\n" + session
        return {"path": rel, "expected_sha256": None, "content": content}
    edits = []
    if open_next:
        # Backfills must not overwrite a later recorded session's handoff.
        proposed_time = dt.datetime.strptime(local_time, "%I:%M %p").time()
        times = []
        for match in re.finditer(r"^## Session[^\n]*?(\d{1,2}:\d{2}\s*[AP]M)", old, re.M | re.I):
            try:
                times.append(dt.datetime.strptime(match.group(1).upper(), "%I:%M %p").time())
            except ValueError:
                pass
        if not times or proposed_time >= max(times):
            line = re.search(r"^\*\*Open for tomorrow:\*\*[^\r\n]*", old, re.M)
            if line:
                edits.append({"old": line.group(0), "new": "**Open for tomorrow:** " + open_next})
    return {"path": rel, "expected_sha256": info["sha256"], "edits": edits,
            "append": (newline if old.endswith(newline) else newline * 2) + session}
