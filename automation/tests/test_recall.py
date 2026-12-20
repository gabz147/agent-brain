"""Recall eval, consolidation digest and fact freshness stay read-only and index-free."""
import datetime as dt
import json
import subprocess
import sys
from unittest.mock import patch

from test_vault import Fixture, HEADER, SECTIONS
import vault_core as core
import vault_recall as recall

EVAL = HEADER.replace("type: log", "type: guide") + """
# Recall Eval

| Question | Expected note | Search terms |
|---|---|---|
| Where is the printer model? | [[Machine Inventory]] | printer, model |
| What did we decide about storage? | [[Decisions]] | storage decision |
| Which note covers the ghost? | [[Ghost Note]] | ghost |

```md
| Fenced example | [[Nowhere]] | ignored |
```
"""


class RecallTests(Fixture):
    def write(self, rel, body, header=HEADER):
        info = self.vault.inspect(rel)
        self.vault.commit([{"path": rel, "expected_sha256": info["sha256"], "content": header + body}], "astra", "fixture")

    def corpus(self):
        self.write("Machine Inventory.md", "\n# Machine Inventory\n\n- Printer model: LX-9 (as of 2026-01-02)\n"
                   "- GPU: RX 9 (as of September 1, 2026)\n- Disk: (as of someday soon)\n"
                   "- Convention: `(as of YYYY-MM-DD)` is documentation, not a fact\n")
        self.write("Decisions.md", "\n# Decisions\n\n| Date | Decision |\n|---|---|\n| 2026-09-01 | Storage decision: Markdown only |\n")
        self.write(recall.EVAL_NOTE, EVAL[len(HEADER.replace("type: log", "type: guide")):],
                   HEADER.replace("type: log", "type: guide"))

    def snapshot(self):
        return {p.relative_to(self.vault.root).as_posix(): p.read_bytes() for p in self.vault.root.rglob("*.md")}

    def test_eval_parses_only_real_rows(self):
        cases = recall.load_eval(EVAL)
        self.assertEqual([c["expected"] for c in cases], ["Machine Inventory", "Decisions", "Ghost Note"])
        self.assertEqual(cases[0]["terms"], ["printer", "model"])

    def test_eval_keeps_pipes_in_wikilinks_and_escaped_cells(self):
        cases = recall.load_eval(r"| One \| two | [[Plans/Work.md#Next\|to do]] | first, second |" + "\n"
                                 "| Plain alias | [[Work|project]] | third |")
        self.assertEqual(cases, [{"question": "One | two", "expected": "Plans/Work.md", "heading": "Next",
                                  "terms": ["first", "second"]},
                                 {"question": "Plain alias", "expected": "Work", "heading": None, "terms": ["third"]}])

    def test_eval_does_not_borrow_a_heading_from_another_note_with_the_same_name(self):
        self.write("A/Plan.md", "\n# Plan\n\n## Signoff\n- quartz\n")
        self.write("B/Plan.md", "\n# Plan\n\n## Quartz\n- quartz quartz\n")
        self.write(recall.EVAL_NOTE, "\n# Recall Eval\n\n"
                   "| Who signs? | [[Plan#Signoff]] | quartz |\n"
                   "| In B? | [[B/Plan.md#Signoff]] | quartz |\n"
                   "| Which path? | [[B/Plan]] | quartz |\n")
        before = self.snapshot()
        report = recall.recall_eval(self.vault, top_k=1)
        self.assertEqual(report["found"], 1)
        misses = {miss["question"]: miss for miss in report["misses"]}
        self.assertEqual(misses["Who signs?"]["rank"], 2)
        self.assertFalse(misses["Who signs?"]["missing_heading"])
        self.assertFalse(misses["In B?"]["missing_note"])
        self.assertTrue(misses["In B?"]["missing_heading"])
        self.assertEqual(recall.recall_eval(self.vault, top_k=2)["found"], 2)
        self.assertEqual(recall.recall_eval(self.vault, top_k=0), report)
        self.assertEqual(before, self.snapshot())
        recall.recall_eval(self.vault, top_k=1, record=True)
        logged = core.read_text(self.vault.path(recall.MISS_LOG))
        self.assertIn("[[B/Plan.md#Signoff]]", logged)
        self.assertIn("heading missing", logged)

    def test_daily_readers_agree_on_real_numbered_sessions(self):
        from vaultctl import daily_context
        _, path = self.daily()
        note = self.vault.path(path)
        extra = ("\n## Session examples\n\n### Decisions Made\n- Not a real session.\n"
                 "\n~~~md\n~~~still-inside\n## Session 77 example\n### Notes Touched\n- [[Ghost]]\n~~~\n")
        note.write_bytes(note.read_bytes() + extra.encode())
        before = note.read_bytes()
        self.assertEqual(len(daily_context(self.vault, path)["sessions"]), 1)
        self.assertEqual(len(recall.latest_daily(self.vault)["sessions"]), 1)
        with patch.object(recall, "_today", return_value=dt.date(2026, 9, 6)):
            report = recall.consolidate_context(self.vault, days=2)
        self.assertEqual(report["sessions"], 1)
        self.assertEqual(report["decisions"], [])
        self.assertEqual(report["unresolved_links"], [])
        self.assertEqual(note.read_bytes(), before)

    def test_eval_ranks_hits_reports_misses_and_stays_read_only(self):
        self.corpus()
        before = self.snapshot()
        report = recall.recall_eval(self.vault, top_k=5)
        self.assertEqual(before, self.snapshot())
        self.assertEqual((report["questions"], report["found"]), (3, 2))
        self.assertEqual(report["outcome"], "needs_review")
        miss = report["misses"][0]
        self.assertEqual(miss["expected"], "Ghost Note")
        self.assertTrue(miss["missing_note"])
        self.assertIsNone(miss["rank"])

        # Daily session logs mentioning search terms in headings/body do not crowd out live notes, matching find().
        for day in range(1, 7):
            sections = dict(SECTIONS, **{"What Got Done": ["Reviewed storage decision details."]})
            op = core.daily_operation(self.vault, f"2026-09-0{day}", "3:00 PM", "Storage decision follow-up",
                                      sections, "astra", f"<!-- d-{day} -->")
            self.vault.commit([op], "astra", f"daily-{day}")
        after_dailies = recall.recall_eval(self.vault, top_k=5)
        self.assertEqual((after_dailies["questions"], after_dailies["found"]), (3, 2))

    def test_record_creates_then_appends_valid_audit_note(self):
        self.corpus()
        recall.recall_eval(self.vault, record=True)
        report = recall.recall_eval(self.vault, record=True)
        text = self.vault.path(recall.MISS_LOG).read_text(encoding="utf-8")
        self.assertEqual(core.validate(text, self.vault.path(recall.MISS_LOG)), [])
        self.assertEqual(core.frontmatter(text)[0]["updated_by"], "automation")
        self.assertEqual(text.count("2/3 found in top 5"), 2)
        self.assertIn("[[Ghost Note]]", text)
        self.assertTrue(report["recorded"]["transaction_id"])

    def test_missing_eval_note_is_an_error(self):
        with self.assertRaises(core.VaultError):
            recall.recall_eval(self.vault)

    def test_consolidation_digest_groups_sessions_and_marks(self):
        self.write("Topic.md", "\n# Topic\n")
        sections = dict(SECTIONS, **{"What Got Done": ["Tried the shell route; it failed, do instead use the API."],
                                     "What's Still In Progress": ["Wire the retry path."],
                                     "Decisions Made": ["Keep Markdown canonical."],
                                     "Notes Touched": ["[[Topic]]", "[[Missing Topic]]"]})
        op = core.daily_operation(self.vault, "2026-09-05", "4:42 PM", "Consolidate me", sections, "astra", "<!-- c -->")
        self.vault.commit([op], "astra", "fixture")
        before = self.snapshot()
        with patch.object(recall, "_today", return_value=dt.date(2026, 9, 6)):
            digest = recall.consolidate_context(self.vault, days=7)
            self.assertEqual(before, self.snapshot())
            self.assertEqual(digest["days_with_notes"], ["2026-09-05"])
            self.assertEqual(digest["touched_notes"][0]["note"], "Topic")
            self.assertEqual(digest["unresolved_links"], ["Missing Topic"])
            self.assertEqual(digest["open_items"][0]["item"], "Wire the retry path.")
            self.assertEqual(digest["decisions"][0]["item"], "Keep Markdown canonical.")
            self.assertEqual(len(digest["dead_end_candidates"]), 1)
            recall.mark_consolidated(self.vault, "2026-09-05")
            later = recall.consolidate_context(self.vault)
            self.assertEqual(later["from"], "2026-09-06")
            self.assertEqual(later["sessions"], 0)
            with self.assertRaises(core.VaultError):
                recall.mark_consolidated(self.vault, "2026-09-30")

    def test_fact_freshness_flags_stale_unparsed_and_unmarked(self):
        self.corpus()
        with patch.object(recall, "_today", return_value=dt.date(2026, 9, 28)):
            report = recall.fact_freshness(self.vault, max_age_days=90)
        self.assertEqual([s["as_of"] for s in report["stale"]], ["2026-01-02"])
        self.assertEqual(report["fresh_markers"], 1)
        self.assertEqual(len(report["unparsed"]), 1)
        self.assertEqual(report["volatile_without_markers"], [])
        self.write("Machine Inventory.md", "\n# Machine Inventory\n\n- Nothing dated\n")
        report = recall.fact_freshness(self.vault)
        self.assertEqual(report["volatile_without_markers"][0]["path"], "Machine Inventory.md")

    def test_freshness_and_handoff_share_unfenced_lines(self):
        self.write("Example.md", "\n~~~\n## Handoff hidden\n(as of 2000-01-01)\n~~~\n"
                   "## Handoff example\nNext step (as of 2001-01-01)\n")
        with patch.object(recall, "unfenced_lines", wraps=recall.unfenced_lines) as parse:
            report = recall.fact_freshness(self.vault)
        self.assertEqual(parse.call_count, len(self.vault.notes()))
        self.assertEqual([row["as_of"] for row in report["stale"]], ["2001-01-01"])
        self.assertEqual(report["handoffs"]["nonstandard_heading"][0]["heading"], "## Handoff example")

    def test_brief_lists_notes_once_per_invocation(self):
        self.drift_vault("2026-10-20T12:00")
        with patch.object(self.vault, "notes", wraps=self.vault.notes) as listing:
            recall.session_brief(self.vault)
            self.assertEqual(listing.call_count, 1)
            self.daily(day="2027-01-02")
            self.assertIn("2027-01-02", recall.session_brief(self.vault))
            self.assertEqual(listing.call_count, 2)

    def test_invalid_calendar_days_cannot_hide_notes_or_move_the_mark(self):
        self.write("Facts.md", "\n# Facts\n- Check this (as of February 30, 2026).\n")
        self.daily(day="2026-12-30")
        broken = self.vault.root / "01 - Daily Notes/2026-12-32.md"
        broken.write_text(HEADER + "\n# Wrong day\n", encoding="utf-8")
        self.assertEqual(recall.latest_daily(self.vault)["day"], "2026-12-30")
        self.assertEqual(recall.fact_freshness(self.vault)["unparsed"][0]["marker"], "(as of February 30, 2026)")
        with patch.object(recall, "_today", return_value=dt.date(2027, 1, 1)):
            self.assertEqual(recall.consolidate_context(self.vault)["days_with_notes"], ["2026-12-30"])
            for bad in ("2026-12-30oops", "2026-12-32", "20261230", "February 30, 2026"):
                with self.subTest(bad=bad), self.assertRaises(core.VaultError):
                    recall.mark_consolidated(self.vault, bad)
        self.assertFalse((self.vault.state / "consolidation.json").exists())

    def test_consolidation_orders_sessions_by_day_and_counts_one_touch_per_session(self):
        self.write("Projects/Plan.md", "\n# Plan\n")
        for day in ("2026-12-31", "2027-01-01"):
            sections = dict(SECTIONS, **{"Notes Touched": ["[[Projects/Plan]]", "[[Projects/Plan.md|topic]]", "[[Plan]]"],
                                        "Decisions Made": ["Decided on " + day]})
            op = core.daily_operation(self.vault, day, "3:00 PM", "Review", sections, "astra", f"<!-- {day} -->")
            self.vault.commit([op], "astra", "fixture")
        before = self.snapshot()
        with patch.object(recall, "_today", return_value=dt.date(2027, 1, 1)):
            report = recall.consolidate_context(self.vault, days=2, note="Plan")
            qualified = recall.consolidate_context(self.vault, days=2, note="Projects/Plan.md")
        self.assertEqual(report["listed_sessions"], qualified["listed_sessions"])
        self.assertEqual(report["sessions"], 2)
        self.assertEqual([entry["item"] for entry in report["decisions"]], ["Decided on 2026-12-31", "Decided on 2027-01-01"])
        self.assertEqual(report["unresolved_links"], [])
        self.assertEqual([row["sessions"] for row in report["touched_notes"]], [2])
        self.assertEqual(report["touched_notes"][0]["refs"], report["listed_sessions"])
        self.assertEqual(before, self.snapshot())

    def test_consolidation_requires_a_path_to_choose_between_duplicate_handoffs(self):
        for name, day in (("A", "2026-01-01"), ("B", "2026-03-02")):
            self.write(name + "/Plan.md", "\n# Plan\n\n~~~\n_Last updated: 2020-01-01_\n~~~\n"
                       f"## Handoff\n_Last updated: {day}_\n")
        with self.assertRaisesRegex(core.VaultError, "ambiguous"):
            recall.note_start(self.vault, "Plan")
        self.assertEqual(recall.note_start(self.vault, "B/Plan.md"), dt.date(2026, 3, 2))

    def test_session_brief_honors_small_byte_caps_and_skips_example_tasks(self):
        self.write("VAULT-INDEX.md", "\n# Index\n")
        self.write("Active Priorities.md", "\n# Priorities\n\n~~~md\n## Active Now\n- Example\n~~~\n"
                   "## Active Now\n- Read notes\n~~~md\n- Example\n~~~\n## Later\n- Other\n")
        self.assertEqual(recall.active_now(self.vault), ["Read notes"])
        for limit in (0, 1, 2, 3, 6, 7, 18, 100):
            with self.subTest(limit=limit):
                clipped = recall._clip_to("🐛" * 200, limit)
                self.assertLessEqual(len(clipped.encode()), limit)
                self.assertNotIn("\ufffd", clipped)
                self.assertLessEqual(len(recall.session_brief(self.vault, cap=limit).encode()), limit)

    def drift_vault(self, marker):
        def note(rel, text):
            path = self.vault.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        note("VAULT-INDEX.md", HEADER + f"\n## Who I Am\n\nWorks on [[Xray]].\n\n## Living Profile\n\nProfile reviewed through: {marker}\n")
        note("Active Priorities.md", HEADER + "\n## Active Now\n\n- Work on [[Xray]]\n\n## Next\n\n- Later [[Yankee]]\n")
        note("Xray.md", HEADER)
        note("Yankee.md", HEADER)
        note("01 - Daily Notes/10 - October 2026/2026-10-20.md", HEADER + "\n# Tuesday, October 20, 2026\n\n## Index\n\n"
             "## Session 1 — 3:42 PM: Topic — `astra`\n\n### Profile Updates\n- I prefer tea.\n\n")

    def test_session_brief_profile_line_with_drift_and_without(self):
        self.drift_vault("2026-10-20T12:00")
        brief = recall.session_brief(self.vault)
        profile = [l for l in brief.splitlines() if l.startswith("Profile:")]
        self.assertEqual(profile, ["Profile: 1 pending profile update(s) since 2026-10-20; 1 active project(s) not in Who I Am (Yankee). "
                                   "Editing VAULT-INDEX needs owner approval."])
        self.assertLessEqual(len(profile[0]), recall.BRIEF_LINE)
        self.drift_vault("2026-10-20T23:00")
        (self.vault.root / "Active Priorities.md").write_text(HEADER + "\n## Active Now\n\n- Work on [[Xray]]\n", encoding="utf-8")
        self.assertNotIn("Profile:", recall.session_brief(self.vault))

    def test_session_brief_profile_line_omits_zero_clause_and_caps_names(self):
        self.drift_vault("2026-10-20T23:00")
        names = ["Yankee", "Zulu", "Quebec", "Romeo", "Sierra"]
        for name in names:
            (self.vault.root / f"{name}.md").write_text(HEADER, encoding="utf-8")
        (self.vault.root / "Active Priorities.md").write_text(
            HEADER + "\n## Active Now\n\n- Work on [[Xray]]\n\n## Next\n\n" + "".join(f"- [[{n}]]\n" for n in names), encoding="utf-8")
        profile = [l for l in recall.session_brief(self.vault).splitlines() if l.startswith("Profile:")][0]
        self.assertTrue(profile.startswith("Profile: 5 active project(s) not in Who I Am (Yankee, Zulu, Quebec, Romeo, ...)"), profile)
        self.assertNotIn("pending", profile)
        self.assertIn("Editing VAULT-INDEX needs owner approval.", profile)

    def test_session_brief_survives_profile_drift_failure(self):
        self.drift_vault("2026-10-20T23:00")
        (self.vault.root / "Active Priorities.md").write_text(HEADER + "\n## Active Now\n\n- Work on [[Xray]]\n", encoding="utf-8")
        baseline = recall.session_brief(self.vault)
        self.drift_vault("2026-10-20T12:00")
        with patch("vault_hygiene.profile_drift", side_effect=core.VaultError("boom")):
            self.assertEqual(recall.session_brief(self.vault), baseline)

    def test_find_returns_the_ranking_the_eval_measures(self):
        self.corpus()
        info = self.vault.inspect(recall.EVAL_NOTE)
        for case in recall.load_eval(info["text"]):
            found = recall.find_notes(self.vault, case["terms"], top=50)
            corpus = [(path.stem, rel, core.read_text(path)) for path, rel in recall._live_notes(self.vault) if rel != recall.EVAL_NOTE]
            expected = [rel for _, rel, _ in recall.rank_notes(corpus, case["terms"])]
            self.assertEqual([row["path"] for row in found["results"] if row["path"] != recall.EVAL_NOTE], expected[:len(found["results"])])
        first = recall.find_notes(self.vault, [recall.load_eval(info["text"])[0]["terms"][0]], top=1)
        self.assertEqual((first["outcome"], len(first["results"])), ("found", 1))
        self.assertTrue(all(set(hit) == {"line", "text"} for hit in first["results"][0]["hits"]))
        self.assertEqual(recall.find_notes(self.vault, ["no-such-term-anywhere"])["outcome"], "none")
        with self.assertRaises(core.VaultError):
            recall.find_notes(self.vault, ["  "])

    def test_find_scope_excludes_daily_and_archive_unless_asked(self):
        def note(rel, body):
            path = self.vault.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(HEADER + body, encoding="utf-8")
        note("02 - Project/Zebra plan.md", "\n# Zebra plan\n")
        note("09 - Archive/Zebra old.md", "\n# Zebra old\n")
        note("01 - Daily Notes/09 - September 2026/2026-09-05.md", "\n# Saturday, September 5, 2026\n\nzebra session\n")
        paths = lambda **kw: [row["path"] for row in recall.find_notes(self.vault, ["zebra"], **kw)["results"]]
        self.assertEqual(paths(), ["02 - Project/Zebra plan.md"])
        self.assertEqual(paths(daily=True), ["01 - Daily Notes/09 - September 2026/2026-09-05.md"])
        self.assertEqual(sorted(paths(archive=True)), ["02 - Project/Zebra plan.md", "09 - Archive/Zebra old.md"])

    def test_cli_exit_codes(self):
        self.corpus()
        args = [sys.executable, str(core.HERE / "vaultctl.py"), "--vault", str(self.vault.root),
                "--state", str(self.vault.state), "--backups", str(self.vault.backups)]
        child = subprocess.run(args + ["recall-eval"], capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(child.returncode, 2, child.stderr)
        self.assertEqual(json.loads(child.stdout)["found"], 2)
        child = subprocess.run(args + ["consolidate-context", "--days", "3"], capture_output=True, text=True,
                               encoding="utf-8", timeout=20)
        self.assertEqual(child.returncode, 0, child.stderr + child.stdout)
