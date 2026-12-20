"""Recall quality, consolidation and fact freshness for a Markdown-only vault.

Nothing here adds a database, embedding or index. Every command reads notes on
demand. The only write is the optional retrieval audit line, made through the
shared writer with the `automation` signature.
"""
from __future__ import annotations

import datetime as dt
from functools import cache
import json
from pathlib import Path
import re
import subprocess

from vault_adapters import NATIVE_NAME
from vault_core import (HERE, MONTHS, VaultError, atomic_json, brain_config, format_note_time, frontmatter, is_daily,
                        iso_normalize, now, read_text)

NATIVE = HERE / NATIVE_NAME
EVAL_NOTE = "10 - Resources/Recall Eval.md"
MISS_LOG = "00 - Inbox/Retrieval Misses.md"
VOLATILE_NOTES = ("Machine Inventory.md",)
ARCHIVE_PREFIX = "09 - Archive/"
AS_OF = re.compile(r"\(as of ([^)]{6,40})\)", re.IGNORECASE)
DEAD_END_HINT = re.compile(r"\b(failed|fails|broke|broken|did not work|didn't work|dead end|workaround|reverted|"
                           r"abandoned|do instead)\b", re.IGNORECASE)
INLINE_CODE = re.compile(r"`[^`\n]*`")
FENCE_MARKER = re.compile(r"^ {0,3}(`{3,}|~{3,})")
WIKILINK = re.compile(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")
MAX_ITEM = 300
SESSION_HEADING = re.compile(r"^## Session \d+\b")


def _clip(text):
    text = " ".join(text.split())
    return text if len(text) <= MAX_ITEM else text[:MAX_ITEM - 1] + "…"


def unfenced_lines(text):
    """Yield (line_number, line) outside fenced code blocks."""
    fence = None
    for number, line in enumerate(text.splitlines(), 1):
        marker = FENCE_MARKER.match(line)
        if marker:
            token = marker.group(1)
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence) and not line[marker.end():].strip():
                fence = None
            continue
        if fence is None:
            yield number, line


def parse_day(value):
    """ISO `2026-09-28` or readable `September 28, 2026`."""
    value = value.strip()
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return dt.date.fromisoformat(value)
        match = re.fullmatch(r"([A-Za-z]+) ([1-9]\d?), (\d{4})", value)
        if match and match.group(1).capitalize() in MONTHS:
            return dt.date(int(match.group(3)), MONTHS.index(match.group(1).capitalize()) + 1, int(match.group(2)))
    except ValueError:
        pass
    return None


def _today():
    return now().date()


def _live_notes(vault):
    """Default retrieval scope: visible notes outside Archive."""
    for path in vault.notes():
        rel = path.relative_to(vault.root).as_posix()
        if not rel.startswith(ARCHIVE_PREFIX):
            yield path, rel


# ---------------------------------------------------------------- recall eval

def _eval_cells(line):
    """Only a pipe outside a wikilink and not escaped starts a new cell."""
    line = line.strip()
    if not line.startswith("|"):
        return []
    cells, start = [], 1
    for match in re.finditer(r"\[\[[^\[\]]+\]\]|\\\||\|", line):
        if match[0] == "|" and match.start() >= start:
            cells.append(line[start:match.start()].replace(r"\|", "|").strip())
            start = match.end()
    cells.append(line[start:].replace(r"\|", "|").strip())
    return cells


def load_eval(text):
    """Rows of `| question | expected note | search terms |` from the eval note table."""
    cases = []
    for _, line in unfenced_lines(text):
        cells = _eval_cells(line)
        if len(cells) < 3 or set(cells[0]) <= set("-: ") or cells[0].lower() == "question":
            continue
        expected = WIKILINK.findall(cells[1])
        heading = re.search(r"\[\[[^\]|#]+#([^\]|]+)", cells[1])
        terms = [t.strip().lower() for t in cells[2].split(",") if t.strip()]
        if cells[0] and expected and terms:
            cases.append({"question": cells[0], "expected": expected[0].strip(), "terms": terms,
                          "heading": heading.group(1).strip() if heading else None})
    return cases


def has_heading(text, heading):
    return any(re.fullmatch(r"#{1,6}\s+" + re.escape(heading) + r"\s*", line) for _, line in unfenced_lines(text))


def _link_key(target):
    return target.strip().replace("\\", "/").strip("/").casefold().removesuffix(".md")


def _note_matches(rel, target):
    """A bare name or a path suffix must match whole path components, with or without .md."""
    return ("/" + _link_key(rel)).endswith("/" + _link_key(target))


def _fields(stem, text):
    headings = "\n".join(line for _, line in unfenced_lines(text) if line.startswith("#")).lower()
    links = " ".join(WIKILINK.findall(text)).lower()
    return stem.lower(), headings, links, text.lower()


def _score(name, headings, links, lowered, terms):
    """Mirror the contract's retrieval order: filename, then headings/links, then body."""
    score = 0
    for term in terms:
        if term in name:
            score += 8
        if term in headings:
            score += 4
        if term in links:
            score += 2
        score += min(lowered.count(term), 3)
    return score


def score_note(stem, text, terms):
    # A single ASCII word cannot span the spaces or newlines between joined links or headings.
    if len(terms) == 1:
        term = terms[0]
        if term.isascii() and " " not in term and "\n" not in term and term not in text.lower():
            return 8 if term in stem.lower() else 0
    return _score(*_fields(stem, text), terms)


def _ranked(rows):
    return sorted((row for row in rows if row[0]), key=lambda row: (-row[0], len(row[1])))


def rank_notes(corpus, terms):
    """Reference ranking for an in-memory corpus of (stem, relative path, text)."""
    return _ranked((score_note(stem, text, terms), rel, stem) for stem, rel, text in corpus)


def native_scan(mode, request):
    # Only run the installed sibling. Never search PATH or the vault.
    if not NATIVE.is_file() or NATIVE.is_symlink():
        return None
    config = brain_config()
    if config.get("native") is not True or (mode == "links-v1" and config.get("native_version") != 2):
        return None
    try:
        result = subprocess.run([str(NATIVE), mode], input=json.dumps(request).encode(), capture_output=True,
                                check=True, timeout=30)
        return json.loads(result.stdout)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return None


def _native_scores(files, queries):
    # Python and Rust can bundle different Unicode case tables.
    if not files or any(not term.isascii() for terms in queries for term in terms):
        return None
    rows = native_scan("rank-v1", [queries, [(path.stem.lower(), str(path)) for path in files.values()]])
    if (isinstance(rows, list) and len(rows) == len(files)
            and all(isinstance(row, list) and len(row) == len(queries)
                    and all(type(n) is int and 0 <= n <= 17 * len(q) for n, q in zip(row, queries))
                    for row in rows)):
        return rows
    return None


def _rank_files(files, queries):
    """Score each note once for a batch. Both engines use the same scope and stable tie-break."""
    read = cache(read_text)
    # shortcut: note count estimates work, remeasure if typical note sizes or launch costs change.
    minimum = 128 if len(queries) == 1 else 64
    rows = _native_scores(files, queries) if len(files) >= minimum else None
    if rows is None:
        if len(queries) == 1:
            corpus = ((path.stem, rel, read(path)) for rel, path in files.items())
            return [rank_notes(corpus, queries[0])], read
        rows = []
        for path in files.values():
            fields = _fields(path.stem, read(path))
            rows.append([_score(*fields, terms) for terms in queries])
    ranks = [_ranked((row[i], rel, path.stem) for (rel, path), row in zip(files.items(), rows))
             for i in range(len(queries))]
    return ranks, read


def find_notes(vault, terms, top=8, daily=False, archive=False, lines=3):
    """Ranked live notes for the terms, with a few matching lines each. A locator: read the chosen note in full.

    Default scope is every visible note outside the daily notes and Archive; --daily searches only the daily
    notes (chronology), --archive adds Archive. Nothing is indexed or cached: the notes are read on each call."""
    terms = [term.strip().lower() for term in terms if term.strip()]
    if not terms:
        raise VaultError("find needs at least one search term")
    files = {}
    for path in sorted(vault.root.rglob("*.md")):
        rel = path.relative_to(vault.root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        rel = rel.as_posix()
        if is_daily(path) != daily or (rel.startswith(ARCHIVE_PREFIX) and not archive):
            continue
        files[rel] = path
    (ranked,), read = _rank_files(files, [terms])
    results = []
    for score, rel, _ in ranked[:max(top, 1)]:
        hits = [{"line": number, "text": _clip(line)} for number, line in enumerate(read(files[rel]).splitlines(), 1)
                if any(term in line.lower() for term in terms)]
        results.append({"path": rel, "score": score, "matching_lines": len(hits), "hits": hits[:lines]})
    return {"outcome": "found" if results else "none", "terms": terms,
            "scope": ("daily notes" if daily else "live notes") + (" and Archive" if archive else ""),
            "notes_scanned": len(files), "notes_matching": len(ranked), "results": results,
            "next": "These are locators, not evidence: read the chosen note in full before relying on it."}


def recall_eval(vault, top_k=5, record=False):
    top_k = max(top_k, 1)
    info = vault.inspect(EVAL_NOTE)
    if info["text"] is None:
        raise VaultError("Missing eval note: " + EVAL_NOTE)
    cases = load_eval(info["text"])
    if not cases:
        raise VaultError("Eval note has no | question | [[expected note]] | terms | rows")
    files = {rel: path for path, rel in _live_notes(vault) if rel != EVAL_NOTE and not is_daily(path)}
    rankings, read = _rank_files(files, [case["terms"] for case in cases])
    results = []
    for case, ranked in zip(cases, rankings):
        candidates = {rel for rel in files if _note_matches(rel, case["expected"])}
        hits = {rel for rel in candidates if not case["heading"] or has_heading(read(files[rel]), case["heading"])}
        # If the requested heading is absent, still show the note's rank for diagnosis.
        rank = next((i for i, (_, rel, _) in enumerate(ranked, 1) if rel in (hits or candidates)), None)
        missing_heading = bool(case["heading"]) and not hits
        results.append({**case, "rank": rank, "found": rank is not None and rank <= top_k and not missing_heading,
                        "missing_note": not candidates, "missing_heading": missing_heading,
                        "top": [stem for _, _, stem in ranked[:top_k]]})
    misses = [r for r in results if not r["found"]]
    report = {"outcome": "needs_review" if misses else "passed", "questions": len(results),
              "found": len(results) - len(misses), "top_k": top_k,
              "recall_at_k": round((len(results) - len(misses)) / len(results), 3),
              "misses": [{k: r[k] for k in ("question", "expected", "heading", "rank", "missing_note", "missing_heading", "top")} for r in misses],
              "method": "The ranking `vaultctl.py find` returns: filename, headings, wikilinks, body over live notes (no index)"}
    if record:
        report["recorded"] = record_eval(vault, report)
    return report


def record_eval(vault, report):
    """Append one dated result line to the Inbox retrieval audit through the shared writer."""
    info = vault.inspect(MISS_LOG)
    stamp = format_note_time()
    line = f"- {stamp.split(' at ')[0]}: {report['found']}/{report['questions']} found in top {report['top_k']}"
    if report["misses"]:
        details = []
        for miss in report["misses"]:
            target = miss["expected"] + ("#" + miss["heading"] if miss.get("heading") else "")
            issue = ", note missing" if miss["missing_note"] else ", heading missing" if miss["missing_heading"] else ""
            details.append(f"\"{miss['question']}\" (expected [[{target}]], rank {miss['rank'] or 'none'}{issue})")
        line += "; misses: " + "; ".join(details)
    line += " `(automation)`"
    text = info["text"]
    if text is None:
        op = {"path": MISS_LOG, "expected_sha256": None, "content": (
            "---\nstatus: active\nproject: meta\ntype: log\nupdated_by: automation\n"
            f"updated: {stamp}\n---\n\n# Retrieval Misses\n\n"
            "Results of `vaultctl.py recall-eval --record`, newest last. Each line is one run of the questions in "
            "[[Recall Eval]]. A database or index is justified only by a persistent, non-trivial miss list here.\n\n"
            "## Runs\n\n" + line + "\n")}
    else:
        op = {"path": MISS_LOG, "expected_sha256": info["sha256"],
              "append": ("" if text.endswith("\n") else "\n") + line + "\n"}
    receipt = vault.commit([op], "automation", "Record retrieval eval result")
    return {"path": MISS_LOG, "transaction_id": receipt.get("transaction_id")}


# ------------------------------------------------------------- consolidation

def daily_session_blocks(text):
    """Yield complete numbered sessions, preserving internal newlines and ignoring fenced headings."""
    lines = text.splitlines(keepends=True)
    start = None
    for number, line in unfenced_lines(text):
        if not line.startswith(("# ", "## ")):
            continue
        if start is not None:
            yield "".join(lines[start:number - 1]).rstrip()
        start = number - 1 if SESSION_HEADING.match(line) else None
    if start is not None:
        yield "".join(lines[start:]).rstrip()


def daily_sessions(text):
    """Split a daily note into sessions with their `###` sections as item lists."""
    sessions, current, section = [], None, None
    for _, line in unfenced_lines(text):
        if SESSION_HEADING.match(line):
            current = {"heading": line.strip(), "sections": {}}
            sessions.append(current)
            section = None
        elif line.startswith(("# ", "## ")):
            current = section = None
        elif current is not None and line.startswith("### "):
            section = line[4:].strip()
            current["sections"].setdefault(section, [])
        elif current is not None and section and line.lstrip().startswith("- "):
            item = line.lstrip()[2:].strip()
            if item and item.lower().rstrip(".") != "none":
                current["sections"][section].append(item)
    return sessions


def consolidation_state(vault):
    path = vault.state / "consolidation.json"
    return path, (json.loads(read_text(path)) if path.exists() else {})


def _leading_day(value):
    match = re.match(r"\s*(\d{4}-\d{2}-\d{2}|[A-Za-z]+ [1-9]\d?, \d{4})", value or "")
    return parse_day(match.group(1)) if match else None


def note_start(vault, note):
    """Default window for --note: the older of its handoff `_Last updated:` date and frontmatter `updated`."""
    matches = [p for p, rel in _live_notes(vault) if not is_daily(p) and _note_matches(rel, note)]
    if not matches:
        raise VaultError("--note: no live note named " + note)
    if len(matches) > 1:
        raise VaultError("--note: ambiguous name; include the folder path for " + note)
    text = read_text(matches[0])
    fields, _ = frontmatter(text)
    handoff = next((line.partition(":")[2] for _, line in unfenced_lines(text) if line.startswith("_Last updated:")), "")
    dates = [d for d in (_leading_day(fields.get("updated", "")), _leading_day(handoff)) if d]
    return min(dates) if dates else None


def _touched_links(session, by_stem):
    """One entry per touched note, retaining qualified paths where bare names collide."""
    links = {}
    for item in session["sections"].get("Notes Touched", []):
        for link in WIKILINK.findall(item):
            key = link.strip()
            names = by_stem.get(_link_key(key).rsplit("/", 1)[-1], [])
            matches = [name for name in names if _note_matches(name, key)]
            if len(matches) == 1:
                key = Path(matches[0]).stem if len(names) == 1 else matches[0][:-3]
            links[key] = matches
    return links


def consolidate_context(vault, days=None, since=None, note=None):
    """Digest of daily sessions for a consolidation pass or a project resume. Read-only.

    Window precedence: --since, then an explicit --days, then (with --note) the
    note's own handoff/update date, then the stored mark, then seven days.
    """
    state_path, state = consolidation_state(vault)
    today = _today()
    start = None
    if since:
        start = parse_day(since)
        if start is None:
            raise VaultError("--since needs YYYY-MM-DD")
    elif days is not None:
        start = today - dt.timedelta(days=max(days, 1) - 1)
    elif note:
        start = note_start(vault, note)
    if start is None:
        if state.get("through"):
            start = dt.date.fromisoformat(state["through"]) + dt.timedelta(days=1)
        else:
            start = today - dt.timedelta(days=6)
    by_stem, dailies = {}, []
    for path, rel in _live_notes(vault):
        by_stem.setdefault(path.stem.casefold(), []).append(rel)
        day = parse_day(path.stem) if is_daily(path) else None
        if day and start <= day <= today:
            dailies.append((day, path, rel))
    listed = []
    touched, open_items, decisions, dead_ends, unresolved, sessions_seen = {}, [], [], [], set(), 0
    covered = []
    # Month folders sort by month first. Order the actual sessions, not just the date summary.
    for _, path, rel in sorted(dailies):
        covered.append(path.stem)
        for session in daily_sessions(read_text(path)):
            links = _touched_links(session, by_stem)
            if (note and _link_key(note) not in session["heading"].casefold()
                    and not any(_note_matches(paths[0] if len(paths) == 1 else key, note)
                                for key, paths in links.items())):
                continue
            sessions_seen += 1
            ref = {"daily": rel, "session": session["heading"]}
            if note:
                listed.append(ref)
            sections = session["sections"]
            for key, paths in links.items():
                touched.setdefault(key, []).append(ref)
                if not paths:
                    unresolved.add(key)
            open_items += [{**ref, "item": _clip(i)} for i in sections.get("What's Still In Progress", [])]
            decisions += [{**ref, "item": _clip(i)} for i in sections.get("Decisions Made", [])]
            dead_ends += [{**ref, "item": _clip(i)} for s in ("What Got Done", "What's Still In Progress")
                          for i in sections.get(s, []) if DEAD_END_HINT.search(i)]
    result = {"outcome": "context", "from": start.isoformat(), "through": today.isoformat(),
              "days_with_notes": covered, "sessions": sessions_seen,
              "last_marked": state.get("through"), "state_file": str(state_path),
              "touched_notes": sorted(({"note": k, "sessions": len(v), "refs": v[:5]} for k, v in touched.items()),
                                      key=lambda row: -row["sessions"]),
              "open_items": open_items, "decisions": decisions, "dead_end_candidates": dead_ends,
              "unresolved_links": sorted(unresolved),
              "next": "Fully read the listed sessions before proposing topic, Active Priorities, Decisions or Dead Ends "
                      "updates; write through commit/checkpoint, then run consolidate-context --mark <through>."}
    if note:
        result.update(note=note, listed_sessions=listed,
                      next=f"Read only these {len(listed)} sessions with daily-context and the matching session bodies; "
                           "the --note view is stateless and never moves the consolidation mark.")
    return result


def mark_consolidated(vault, through):
    day = parse_day(through)
    if day is None or day > _today():
        raise VaultError("--mark needs a past or current YYYY-MM-DD")
    path, state = consolidation_state(vault)
    state.update(through=day.isoformat(), marked_at=now().isoformat())
    atomic_json(path, state)
    return {"outcome": "marked", "through": day.isoformat(), "state_file": str(path)}


# ------------------------------------------------------------- fact freshness

HANDOFF_HEADING = "## Handoff — resume here"
HANDOFF_LIMIT = 3000  # the cap the handoff skill, template and Contract state


def handoff_report(rel, text, report, lines=None):
    """Measurement only: a handoff older than its note, oversized, or under a nonstandard heading."""
    if "## Handoff" not in text:
        return
    if lines is None:
        lines = [line for _, line in unfenced_lines(text)]
    start = next((i for i, line in enumerate(lines) if line.startswith("## Handoff")), None)
    if start is None:
        return
    if lines[start].strip() != HANDOFF_HEADING:
        report["nonstandard_heading"].append({"path": rel, "heading": lines[start][:60]})
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    block = "\n".join(lines[start:end])
    if len(block) > HANDOFF_LIMIT:
        report["oversized"].append({"path": rel, "chars": len(block)})
    stamp = re.search(r"^_Last updated:\s*(.+)$", block, re.M)
    fields, _ = frontmatter(text)
    written, refreshed = _leading_day(fields.get("updated", "")), _leading_day(stamp.group(1) if stamp else "")
    if written and refreshed and (written - refreshed).days > 2:
        report["stale"].append({"path": rel, "handoff": refreshed.isoformat(), "note_updated": written.isoformat()})


def fact_freshness(vault, max_age_days=90):
    """Stale `(as of <date>)` markers and volatile notes that carry none. Read-only."""
    today = _today()
    stale, unparsed, fresh, unmarked = [], [], 0, []
    handoffs = {"stale": [], "oversized": [], "nonstandard_heading": []}
    for path, rel in _live_notes(vault):
        if is_daily(path):
            continue  # Daily history is dated by construction.
        text = read_text(path)
        markers, lines = 0, []
        for number, line in unfenced_lines(text):
            lines.append(line)
            if "(" not in line:
                continue
            # Inline code shows the convention; it is not a dated fact.
            for match in AS_OF.finditer(INLINE_CODE.sub("", line)):
                markers += 1
                day = parse_day(match.group(1))
                if day is None:
                    unparsed.append({"path": rel, "line": number, "marker": match.group(0)})
                elif (today - day).days > max_age_days:
                    stale.append({"path": rel, "line": number, "as_of": day.isoformat(),
                                  "age_days": (today - day).days, "text": _clip(line)})
                else:
                    fresh += 1
        if path.name in VOLATILE_NOTES and markers == 0:
            fields, _ = frontmatter(text)
            unmarked.append({"path": rel, "updated": fields.get("updated")})
        handoff_report(rel, text, handoffs, lines)
    issues = stale or unparsed or unmarked
    return {"outcome": "needs_review" if issues else "passed", "max_age_days": max_age_days,
            "fresh_markers": fresh, "stale": stale, "unparsed": unparsed, "volatile_without_markers": unmarked,
            "handoffs": handoffs,
            "convention": "Suffix a fact that can change with (as of YYYY-MM-DD) or (as of Month D, YYYY); "
                          "re-verify before relying on a stale one."}


# -------------------------------------------------------------- session brief

BRIEF_CAP = 700
BRIEF_LINE = 160
HOOK_ERROR_DAYS = 7


def _byte_cap(text, limit):
    """Cut once at a UTF-8 boundary, without repeatedly encoding an oversized note."""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    if limit < 3:
        return raw[:max(0, limit)].decode("utf-8", errors="ignore")
    return raw[:limit - 3].decode("utf-8", errors="ignore") + "…"


def _clip_to(text, limit):
    return _byte_cap(" ".join(text.split()), limit)


def latest_daily(vault, notes=None):
    """The newest dated daily note: day, Open line and session headings, read without the bodies."""
    if notes is None:
        notes = vault.notes()
    dailies = [p for p in notes if is_daily(p) and parse_day(p.stem)]
    if not dailies:
        return None
    path = max(dailies, key=lambda p: p.stem)  # stems are ISO dates; month folders sort by month, not year
    open_line, sessions = None, []
    for _, line in unfenced_lines(read_text(path)):
        if line.startswith("**Open for tomorrow:**"):
            open_line = line[len("**Open for tomorrow:**"):].strip()
        elif SESSION_HEADING.match(line):
            sessions.append(line[3:].strip())
    return {"day": path.stem, "open": open_line, "sessions": sessions}


def active_now(vault):
    """Actionable bullets under Active Now, without their touched markers."""
    info = vault.inspect("Active Priorities.md")
    if info["text"] is None:
        return []
    items, active = [], False
    for _, line in unfenced_lines(info["text"]):
        if line.startswith(("# ", "## ")):
            active = line.strip() == "## Active Now"
        elif active and line.startswith("- ") and line.strip() != "- None":
            items.append(re.sub(r"\s*`touched: \d{4}-\d{2}-\d{2}`", "", line[2:]).strip())
    return items


def recent_hook_errors(automation_dir, days=HOOK_ERROR_DAYS):
    """Fail-open hook errors nobody would otherwise see."""
    path = Path(automation_dir) / "hook-errors.jsonl"
    if not path.exists():
        return 0
    since = now() - dt.timedelta(days=days)
    count = 0
    for line in read_text(path).splitlines():
        try:
            stamp = json.loads(line)["at"]
            at = (dt.datetime.fromtimestamp(stamp, dt.timezone.utc) if type(stamp) is int
                  else dt.datetime.fromisoformat(iso_normalize(stamp)))
            if at.tzinfo is None:
                at = at.astimezone()
            if at >= since:
                count += 1
        except (ValueError, KeyError, TypeError, OSError, OverflowError):
            continue
    return count


def session_brief(vault, automation_dir=None, cap=BRIEF_CAP):
    """Plain-text continuity for the start of a session: navigation, never evidence. Reads only; never raises."""
    if not (vault.root / "VAULT-INDEX.md").is_file():
        return _byte_cap(f"Brain: no vault at {vault.root}; run the Agent Brain setup.", cap)
    lines = []  # (priority, text); the lowest priority is dropped first under the cap

    def add(priority, text):
        lines.append((priority, _clip_to(text, BRIEF_LINE)))

    notes = None
    try:
        notes = vault.notes()
        daily, failure = latest_daily(vault, notes), None
    except Exception as exc:
        daily, failure = None, exc
    if failure is not None:
        add(9, f"Brain: could not read the latest daily note ({type(failure).__name__}: {failure}); check it before relying on history.")
    elif daily is None:
        add(9, "Brain: no sessions recorded yet.")
    else:
        add(9, f"Brain: last day {daily['day']}" + (f"; open: {daily['open']}" if daily["open"] else ""))
        for index, heading in enumerate(reversed(daily["sessions"][-2:])):
            add(6 - index, ("Last session: " if index == 0 else "Before that: ") + heading)
    try:
        items = active_now(vault)
    except Exception:
        items = []
    if items:
        add(5, "Active Now: " + " · ".join(_clip_to(item, 80) for item in items[:5]))
    if automation_dir:
        try:
            errors = recent_hook_errors(automation_dir)
        except Exception:
            errors = 0
        if errors:
            add(7, f"Hook errors: {errors} in the last {HOOK_ERROR_DAYS} days; see {Path(automation_dir) / 'hook-errors.jsonl'}")
    try:
        from vault_hygiene import profile_drift  # lazy: keeps imports acyclic; any failure adds nothing
        drift = profile_drift(vault, notes)
        if drift["outcome"] == "needs_review":
            pending, names = len(drift["pending_profile_updates"]), [m["name"] for m in drift["missing_from_profile"]]
            tail = " Editing VAULT-INDEX needs owner approval."
            parts = []
            if pending:
                parts.append(f"{pending} pending profile update(s) since {drift['baseline'][:10]}")
            line = None
            for shown in range(min(len(names), 4), -1, -1):
                clause = ""
                if names:
                    listed = ", ".join(names[:shown]) + (", ..." if shown < len(names) else "") if shown else "..."
                    clause = f"{len(names)} active project(s) not in Who I Am ({listed})"
                line = "Profile: " + "; ".join(parts + ([clause] if clause else [])) + "." + tail
                if len(line) <= BRIEF_LINE:
                    break
            if parts or names:
                add(7, line)
    except Exception:
        pass
    add(8, "Read VAULT-INDEX.md once before substantive work; checkpoint through vaultctl.py before handing back. This brief is navigation, not evidence.")
    kept = set(range(len(lines)))

    def size():
        return len("\n".join(lines[i][1] for i in sorted(kept)).encode("utf-8"))

    for i in sorted(range(len(lines)), key=lambda i: lines[i][0]):
        if size() <= cap:
            break
        if lines[i][0] < 8:
            kept.discard(i)
    return _byte_cap("\n".join(lines[i][1] for i in sorted(kept)), cap)
