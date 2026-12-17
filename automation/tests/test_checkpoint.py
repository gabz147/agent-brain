"""Checkpoint input modes and evidence, using disposable vaults and synthetic transcripts."""
import datetime as dt
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from test_vault import Fixture, HEADER
import vault_capture as capture
import vault_core as core
import vault_hooks as hooks
import vault_sources as sources
from vaultctl import main


class CheckpointFixture(Fixture):
    def setUp(self):
        super().setUp()
        self.base_args = ["--vault", str(self.vault.root), "--state", str(self.vault.state),
                          "--backups", str(self.vault.backups), "checkpoint"]
        self.session = ["--source", "codex", "--session", "session-1"]
        self.key = sources.source_key("codex", "session-1")
        self.ack = self.vault.state / "live" / (self.key + ".json")
        self.coverage = sources.receipt_path(self.vault, "codex", "session-1")
        self.outcomes = self.vault.state / "outcomes.jsonl"
        self.capture = ["--topic", "Release prep", "--done", "Checked the working change."]

    def cli(self, args, *, stdin=None):
        result = subprocess.run([sys.executable, str(core.HERE / "vaultctl.py"), *self.base_args, *args],
                                input=stdin, capture_output=True, text=True, encoding="utf-8",
                                cwd=self.base, timeout=15)
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return result.returncode, json.loads(result.stdout)

    def append_rows(self, transcript, *rows):
        with transcript.open("a", encoding="utf-8") as output:
            for row in rows:
                output.write(json.dumps(row) + "\n")

    def codex_command(self, transcript, command):
        self.append_rows(transcript, {"type": "response_item", "timestamp": "2026-09-05T21:42:10Z",
                                      "payload": {"type": "function_call", "name": "exec_command",
                                                  "arguments": json.dumps({"cmd": command})}})


class TrivialCheckpointTests(CheckpointFixture):
    def test_trivial_cli_refuses_unrecorded_work_in_every_input_mode(self):
        transcript = self.transcript()
        with transcript.open("a", encoding="utf-8") as output:
            output.write(json.dumps({"type": "response_item", "timestamp": "2026-09-05T21:42:10Z",
                                     "payload": {"type": "custom_tool_call", "name": "apply_patch",
                                                 "input": "*** Begin Patch\n*** Add File: work.py\n+x\n*** End Patch\n"}}) + "\n")
        args = self.session + ["--transcript", str(transcript)]
        reason = "Read-only explanation."
        payload = json.dumps({"disposition": "trivial", "reason": reason})
        source = self.base / "proposal.json"
        source.write_text(payload, encoding="utf-8-sig")
        for flags, stdin in ((["--trivial", reason], None), (["--input", str(source)], None), ([], payload)):
            with self.subTest(flags=flags):
                code, result = self.cli(args + flags, stdin=stdin)
                self.assertEqual(code, 1)
                self.assertEqual(result["outcome"], "failed")
                self.assertIn("trivial refused", result["error"])
                self.assertFalse(self.coverage.exists())
                self.assertFalse(self.ack.exists())
                self.assertFalse(self.outcomes.exists())
                self.assertFalse(list(self.vault.root.rglob("2026-*.md")))

    def test_attested_trivial_checks_session_log_even_for_json(self):
        log = self.vault.state / "turnlog" / (self.key + ".jsonl")
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps({"at": core.now().isoformat(), "durable": True}) + "\n", encoding="utf-8")
        args = self.session + ["--model", "gpt-6"]
        code, result = self.cli(args, stdin=json.dumps({"disposition": "trivial", "reason": "Just looking."}))
        self.assertEqual(code, 1)
        self.assertIn("1 durable commands", result["error"])
        self.assertFalse(self.coverage.exists())
        self.assertFalse(self.ack.exists())

    def test_attested_default_session_uses_its_own_turn_log(self):
        stamp = dt.datetime(2026, 9, 5, 16, 0, tzinfo=dt.timezone.utc)
        key = sources.source_key("agent", "day-2026-09-05")
        log = self.vault.state / "turnlog" / (key + ".jsonl")
        log.parent.mkdir(parents=True)
        log.write_text(json.dumps({"at": stamp.isoformat(), "paths": ["app.py"]}) + "\n", encoding="utf-8")
        with mock.patch("vaultctl.now", return_value=stamp), self.assertRaisesRegex(core.VaultError, "trivial refused"):
            main(self.base_args + ["--model", "gpt-6", "--trivial", "Just looking."])
        self.assertFalse(sources.receipt_path(self.vault, "agent", "day-2026-09-05").exists())

    def test_trivial_json_cannot_claim_unverified_anchors(self):
        payload = {"disposition": "trivial", "reason": "Just looking.",
                   "anchors": [{"path": "example.md", "text": "No such daily entry", "sha256": "unknown"}]}
        code, result = self.cli(self.session + ["--model", "gpt-6", "--summary"], stdin=json.dumps(payload))
        self.assertEqual(code, 1)
        self.assertIn("anchors", result["error"])
        self.assertFalse(self.coverage.exists())
        self.assertFalse(self.ack.exists())

    def test_trivial_requires_an_explicit_nonblank_string_reason(self):
        args = self.base_args + self.session + ["--transcript", str(self.transcript())]
        path = self.base / "proposal.json"
        for fields in ({}, {"reason": ""}, {"reason": "  \t "}, {"reason": 3}):
            with self.subTest(fields=fields):
                path.write_text(json.dumps({"disposition": "trivial", **fields}), encoding="utf-8")
                with self.assertRaisesRegex(core.VaultError, "reason"):
                    main(args + ["--input", str(path)])
        self.assertFalse(self.coverage.exists())
        self.assertFalse(self.ack.exists())

    def test_read_only_turn_is_trivial_and_idempotent_across_modes(self):
        args = self.session + ["--transcript", str(self.transcript())]
        reason = "Read-only explanation."
        code, first = self.cli(args, stdin=json.dumps({"disposition": "trivial", "reason": reason}))
        self.assertEqual(code, 0)
        self.assertEqual(first["disposition"], "trivial")
        self.assertEqual(first["reason"], reason)
        self.assertTrue(first["evidence"])
        self.assertEqual(self.cli(args + ["--trivial", reason]), (0, first))
        self.assertEqual(sources.verified_receipts(self.vault, "codex", "session-1"), [first])
        self.assertFalse(list(self.vault.root.rglob("2026-*.md")))

    def test_trivial_does_not_silently_discard_capture_input(self):
        args = self.base_args + self.session + ["--model", "gpt-6", "--trivial", "Just looking."]
        for other in (["--input", "proposal.json"], ["--topic", "Work", "--done", "Updated a note"]):
            with self.subTest(other=other), self.assertRaisesRegex(core.VaultError, "trivial"):
                main(args + other)
        self.assertFalse(self.coverage.exists())
        self.assertFalse(self.ack.exists())

    def test_trivial_retry_does_not_hide_new_durable_commands(self):
        transcript = self.transcript()
        args = self.base_args + self.session + ["--transcript", str(transcript)]
        reason = "Read-only explanation."
        main(args + ["--trivial", reason])
        before = self.coverage.read_bytes(), self.ack.read_bytes()
        self.codex_command(transcript, "git commit -m work")
        path = self.base / "proposal.json"
        path.write_text(json.dumps({"disposition": "trivial", "reason": reason}), encoding="utf-8")
        with self.assertRaisesRegex(core.VaultError, "trivial refused"):
            main(args + ["--input", str(path)])
        self.assertEqual(before, (self.coverage.read_bytes(), self.ack.read_bytes()))


class ProposalTests(CheckpointFixture):
    def test_json_cannot_silently_discard_summary_modifiers(self):
        args = self.base_args + self.session + ["--model", "gpt-6", "--input", "checkpoint.json"]
        for flag in ("--day", "--time", "--reason", "--open"):
            with self.subTest(flag=flag), self.assertRaisesRegex(core.VaultError, "not both"):
                main(args + [flag, "ignored"])

    def test_bad_input_never_creates_a_daily_or_a_receipt(self):
        day = {"topic": "Release", "sections": {"What Got Done": ["Checked the build."]}}
        source = self.base / "checkpoint.json"
        for change, message in (
            ({"days": "today"}, "days"), ({"days": [None]}, "days"),
            ({"days": [dict(day, day="20260905")]}, "YYYY-MM-DD"),
            ({"days": [dict(day, day="2026-02-30")]}, "YYYY-MM-DD"),
            ({"days": [dict(day, time=12)]}, "time"),
            ({"days": [dict(day, topic=None)]}, "topic"),
            ({"days": [dict(day, open_next="One line\nNext line")]}, "open_next"),
            ({"days": [dict(day, sections={"What Got Done": "Not one bullet per character"})]}, "array"),
            ({"days": [dict(day, sections={"What Got Done": ["   "]})]}, "outcome"),
            ({"operations": [{"path": "Release.md", "content": HEADER, "append": "ignored"}]}, "content"),
            ({"operations": [{"path": "Release.md", "edits": [None]}]}, "edits"),
            ({"anchors": {}}, "anchors"), ({"evidence": {}}, "evidence"),
        ):
            source.write_text(json.dumps({"days": [day], **change}), encoding="utf-8")
            with self.subTest(change=change), self.assertRaisesRegex(core.VaultError, message):
                main(self.base_args + self.session + ["--model", "gpt-6", "--input", str(source)])
        self.assertFalse(self.coverage.exists())
        self.assertFalse(self.outcomes.exists())
        self.assertFalse(self.ack.exists())
        self.assertFalse((self.vault.root / "Release.md").exists())
        self.assertFalse(list(self.vault.root.rglob("2026-*.md")))

    def test_transcript_and_attested_inputs_reject_scalar_bullets_before_writing(self):
        body = json.dumps({"days": [{"topic": "Release", "sections": {"What Got Done": "One item"}}]})
        for flags in (["--transcript", str(self.transcript())], ["--model", "gpt-6"]):
            code, result = self.cli(self.session + flags, stdin=body)
            self.assertEqual(code, 1)
            self.assertIn("array", result["error"])
        self.assertFalse(self.coverage.exists())
        self.assertFalse(list(self.vault.root.rglob("2026-*.md")))


class ReceiptTests(CheckpointFixture):
    def test_parallel_cli_retries_share_one_outcome(self):
        args = self.session + ["--transcript", str(self.transcript())] + self.capture
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self.cli, [args] * 4))
        code, first = results[0]
        self.assertEqual(code, 0, first)
        self.assertEqual(results, [(0, first)] * 4)
        self.assertEqual(json.loads(core.read_text(self.coverage))["receipts"], [first])
        self.assertEqual(len(core.read_text(self.outcomes).splitlines()), 1)
        self.assertEqual(self.vault.inspect(first["anchors"][0]["path"])["text"].count("## Session "), 1)

    def test_rewritten_later_unit_is_not_a_retry(self):
        transcript = self.transcript()
        args = self.session + ["--transcript", str(transcript)] + self.capture
        code, first = self.cli(args)
        self.assertEqual(code, 0)
        daily = self.vault.path(first["anchors"][0]["path"])
        tracked = (daily, self.coverage, self.ack, self.outcomes)
        before = [file.read_bytes() for file in tracked]
        # Leave the first user record and all checkpoint flags untouched.
        original = transcript.read_bytes()
        transcript.write_bytes(original.replace(b"Verified the working change with evidence.", b"Revised outcome."))
        code, error = self.cli(args)
        self.assertEqual(code, 1)
        self.assertIn("changed", error["error"])
        self.assertEqual([file.read_bytes() for file in tracked], before)
        transcript.write_bytes(original)
        self.assertEqual(self.cli(args), (0, first))

    def test_append_only_retry_acknowledges_only_persisted_ranges(self):
        transcript = self.transcript()
        args = self.base_args + self.session + ["--transcript", str(transcript)] + self.capture
        first = main(args)
        end = transcript.stat().st_size
        with transcript.open("a", encoding="utf-8") as output:
            output.write(json.dumps({"type": "response_item", "timestamp": "2026-09-05T21:43:00Z",
                                     "payload": {"type": "function_call_output", "output": "Verified."}}) + "\n")
        self.assertEqual(main(args), first)
        self.assertGreater(transcript.stat().st_size, end)
        self.assertEqual(json.loads(core.read_text(self.ack))["through"], end)
        self.assertEqual(json.loads(core.read_text(self.coverage))["receipts"], [first])
        self.assertEqual(len(core.read_text(self.outcomes).splitlines()), 1)

    def test_retry_refuses_reordered_units_and_mismatched_ranges(self):
        args = self.base_args + self.session + ["--transcript", str(self.transcript())] + self.capture
        first = main(args)
        before = self.coverage.read_bytes()
        for field in ("ranges", "units"):
            with self.subTest(field=field):
                altered = json.loads(before)
                receipt = altered["receipts"][0]
                if field == "ranges":
                    receipt["ranges"][-1]["end"] += 100
                else:
                    receipt["units"].reverse()
                core.atomic_json(self.coverage, altered)
                old_ack = self.ack.read_bytes()
                with self.assertRaises(core.VaultError):
                    main(args)
                self.assertEqual(self.ack.read_bytes(), old_ack)
                self.assertEqual(json.loads(core.read_text(self.coverage)), altered)
        self.coverage.write_bytes(before)
        self.assertEqual(main(args), first)

    def test_receipt_collision_is_not_success(self):
        first = main(self.base_args + self.session + ["--transcript", str(self.transcript())] + self.capture)
        # Re-recording the exact receipt is harmless; an ID alone is not a match.
        sources.record_receipt(self.vault, "codex", "session-1", first)
        with self.assertRaises(core.VaultError):
            sources.record_receipt(self.vault, "codex", "session-1", dict(first, reason="Different outcome"))
        self.assertEqual(json.loads(core.read_text(self.coverage))["receipts"], [first])

    def test_readback_checks_the_record_not_just_its_id(self):
        def altered_write(vault, provider, session, receipt):
            sources.record_receipt(vault, provider, session, dict(receipt, reason="Other outcome"))

        args = self.base_args + self.session + ["--transcript", str(self.transcript())] + self.capture
        with mock.patch("vault_capture.record_receipt", side_effect=altered_write):
            with self.assertRaisesRegex(core.VaultError, "read-back"):
                main(args)
        self.assertFalse(self.ack.exists())
        self.assertFalse(self.outcomes.exists())

    def test_attested_retry_cannot_substitute_a_different_writer(self):
        args = self.base_args + self.session + self.capture
        first = main(args + ["--model", "model-one"])
        with self.assertRaisesRegex(core.VaultError, "model"):
            main(args + ["--model", "model-two"])
        self.assertEqual(sources.verified_receipts(self.vault, "codex", "session-1"), [first])

    def test_attested_evidence_must_match_before_any_write(self):
        args = self.base_args + self.session + ["--model", "model-one"]
        path = self.base / "input.json"
        for field, value in (("agent", "another"), ("model", "model-two")):
            with self.subTest(field=field):
                evidence = {"kind": "attested", "agent": "codex", "model": "model-one", field: value}
                path.write_text(json.dumps({"evidence": [evidence],
                                            "days": [{"topic": "Check", "sections": {"What Got Done": ["Checked."]}}]}),
                                encoding="utf-8")
                with self.assertRaisesRegex(core.VaultError, field):
                    main(args + ["--input", str(path)])
        self.assertFalse(self.coverage.exists())
        self.assertFalse(self.ack.exists())
        self.assertFalse(list(self.vault.root.rglob("2026-*.md")))

    def test_live_retry_checks_the_model_in_the_covered_prefix(self):
        transcript = self.transcript()
        args = self.base_args + self.session + ["--transcript", str(transcript)] + self.capture
        first = main(args)
        original = transcript.read_bytes()
        # A same-length turn_context edit leaves the user and assistant line hashes unchanged.
        transcript.write_bytes(original.replace(b"gpt-6-astra", b"gpt-7-astra"))
        with self.assertRaisesRegex(core.VaultError, "model"):
            main(args)
        with transcript.open("wb") as output:
            output.write(original)
            for row in ({"type": "turn_context", "payload": {"model": "gpt-7-astra"}},
                        {"type": "response_item", "payload": {"type": "function_call_output", "output": "Verified."}}):
                output.write((json.dumps(row) + "\n").encode())
        self.assertEqual(main(args), first)

    def test_mismatched_session_file_is_never_reused_or_overwritten(self):
        args = self.base_args + self.session + ["--transcript", str(self.transcript())] + self.capture
        main(args)
        state = json.loads(core.read_text(self.coverage))
        state["session_id"] = "other-session"
        core.atomic_json(self.coverage, state)
        before = self.coverage.read_bytes(), self.ack.read_bytes()
        with self.assertRaisesRegex(core.VaultError, "session"):
            main(args)
        self.assertEqual((self.coverage.read_bytes(), self.ack.read_bytes()), before)

    def test_unverifiable_stored_proof_is_not_coverage(self):
        args = self.base_args + self.session + ["--transcript", str(self.transcript())] + self.capture
        main(args)
        original = self.coverage.read_bytes()
        for label, change in (
            ("missing ranges", lambda r: r.update(ranges=[])),
            ("wrong source", lambda r: r.update(provider="claude")),
            ("bad bound", lambda r: r["ranges"][0].update(end=0)),
            ("overlap", lambda r: r["ranges"][0].update(end=r["ranges"][1]["end"])),
            ("wrong hash", lambda r: r["ranges"][0].update(line_sha256="0" * 64)),
            ("invalid fragment", lambda r: r["ranges"][0].update(fragments=0)),
            ("unfinished line", lambda r: r["ranges"][0].update(fragments=2)),
            ("unfinished tail", lambda r: r["ranges"][-1].update(fragments=2)),
            ("no writer", lambda r: r.update(writer_model="")),
            ("no timestamp", lambda r: r.update(at="unknown")),
            ("unknown evidence", lambda r: r["evidence"][0].update(unit_id="other")),
            ("attested tier", lambda r: r.update(tier="attested")),
        ):
            with self.subTest(label=label):
                state = json.loads(original)
                change(state["receipts"][0])
                core.atomic_json(self.coverage, state)
                self.assertEqual(sources.verified_receipts(self.vault, "codex", "session-1"), [])
                with self.assertRaises(core.VaultError):
                    main(args)

    def test_missing_fragments_do_not_cover_an_entire_tool_call(self):
        transcript = self.transcript()
        self.codex_command(transcript, "echo " + "x" * 33_000 + "\ngit commit -m late")
        args = self.base_args + self.session + ["--transcript", str(transcript)]
        first = main(args + self.capture)
        self.assertEqual(first["ranges"][-1]["fragments"], 3)
        original = self.coverage.read_bytes()
        for index in (-3, -2, -1):
            with self.subTest(index=index):
                state = json.loads(original)
                for key in ("ranges", "units"):
                    state["receipts"][0][key].pop(index)
                core.atomic_json(self.coverage, state)
                self.assertEqual(sources.verified_receipts(self.vault, "codex", "session-1"), [])
                with self.assertRaisesRegex(core.VaultError, "trivial refused"):
                    main(args + ["--trivial", "No work."])

    def test_attested_model_is_rechecked_when_reading_receipts(self):
        args = self.base_args + self.session + ["--model", "gpt-6"] + self.capture
        main(args)
        state = json.loads(core.read_text(self.coverage))
        for replacement in ("other-model", "auto", None):
            with self.subTest(replacement=replacement):
                state["receipts"][0]["evidence"][0]["model"] = replacement
                core.atomic_json(self.coverage, state)
                self.assertEqual(sources.verified_receipts(self.vault, "codex", "session-1"), [])
                with self.assertRaisesRegex(core.VaultError, "no longer verifies"):
                    main(args)

    def test_transcript_receipts_from_before_tiers_still_verify(self):
        args = self.base_args + self.session + ["--transcript", str(self.transcript())] + self.capture
        main(args)
        state = json.loads(core.read_text(self.coverage))
        older = state["receipts"][0]
        older.pop("tier")
        older.pop("model_source")
        older.pop("days")
        core.atomic_json(self.coverage, state)
        self.assertEqual(sources.verified_receipts(self.vault, "codex", "session-1"), [older])
        self.assertEqual(main(args), older)


class AcknowledgmentTests(CheckpointFixture):
    def test_new_work_in_a_previously_ignored_gap_is_not_covered(self):
        transcript = self.transcript("claude", model="claude-opus-5")
        human, final = transcript.read_bytes().splitlines(keepends=True)
        rows = [{"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": "w", "name": "Edit", "input": {"file_path": "result.py"}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "w", "content": "ok"}]}}]
        edit = "".join(json.dumps(row) + "\n" for row in rows).encode()
        ignored = b'{"type":"progress"}'.ljust(len(edit) - 1) + b"\n"
        transcript.write_bytes(human + ignored + final)
        args = self.base_args + ["--source", "claude", "--session", "session-1", "--transcript", str(transcript)]
        receipt = main(args + self.capture)
        transcript.write_bytes(human + edit + final)
        self.assertEqual(transcript.stat().st_size, receipt["ranges"][-1]["end"])
        payload = {"session_id": "session-1", "transcript_path": str(transcript)}
        self.assertEqual(hooks.stop_gate(payload, self.vault, self.directory)[0], 2)
        with self.assertRaisesRegex(core.VaultError, "trivial refused"):
            main(args + ["--trivial", "Nothing new."])

    def test_late_claude_tool_results_are_matched_across_the_receipt_boundary(self):
        transcript = self.transcript("claude", model="claude-opus-5")
        self.append_rows(transcript, {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "failed", "name": "Write", "input": {"file_path": "never.py"}},
            {"type": "tool_use", "id": "late", "name": "Edit", "input": {"file_path": "change.py"}}]}})
        args = self.base_args + ["--source", "claude", "--session", "session-1", "--transcript", str(transcript)]
        payload = {"session_id": "session-1", "transcript_path": str(transcript)}
        main(args + self.capture)
        self.append_rows(transcript, {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "failed", "is_error": True, "content": "failed"}]}})
        self.assertEqual(hooks.stop_gate(payload, self.vault, self.directory)[0], 0)
        self.append_rows(transcript, {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "late", "content": "ok"}]}})
        self.assertEqual(hooks.stop_gate(payload, self.vault, self.directory)[0], 2)
        with self.assertRaisesRegex(core.VaultError, "1 vault/project writes"):
            main(args + ["--trivial", "No further changes."])
        main(args + ["--topic", "Follow-up", "--done", "Recorded the late edit."])
        self.assertEqual(hooks.stop_gate(payload, self.vault, self.directory)[0], 0)

    def test_structured_codex_arguments_count_as_work(self):
        patch = "*** Begin Patch\n*** Update File: work.py\n@@\n-old\n+new\n*** End Patch"
        for name, arguments in (("apply_patch", json.dumps({"input": patch})), ("apply_patch", {"patch": patch}),
                                ("exec_command", {"cmd": "git commit -m work"})):
            transcript = self.transcript()
            self.append_rows(transcript, {"type": "response_item", "timestamp": "2026-09-05T21:42:10Z",
                                          "payload": {"type": "function_call", "name": name, "arguments": arguments}})
            args = self.base_args + self.session + ["--transcript", str(transcript)]
            with self.subTest(name=name, arguments=arguments), self.assertRaisesRegex(core.VaultError, "trivial refused"):
                main(args + ["--trivial", "No work."])
        self.assertFalse(self.coverage.exists())

    def test_retry_of_earlier_capture_does_not_rewind_the_same_turn(self):
        transcript = self.transcript()
        args = self.base_args + self.session + ["--transcript", str(transcript)]
        first = main(args + self.capture)
        self.codex_command(transcript, "git commit -m work")
        second = main(args + ["--topic", "Commit", "--done", "Recorded the change."])
        self.assertNotEqual(second["id"], first["id"])
        newer = self.ack.read_bytes()
        self.assertEqual(main(args + self.capture), first)
        self.assertEqual(self.ack.read_bytes(), newer)
        self.assertEqual(main(args + ["--trivial", "No further changes."])["disposition"], "trivial")

    def test_ack_cannot_extend_past_the_persisted_ranges(self):
        transcript = self.transcript()
        args = self.base_args + self.session + ["--transcript", str(transcript)]
        main(args + self.capture)
        self.codex_command(transcript, "git commit -m work")
        ack = json.loads(core.read_text(self.ack))
        ack["through"] = transcript.stat().st_size
        core.atomic_json(self.ack, ack)
        with self.assertRaisesRegex(core.VaultError, "trivial refused"):
            main(args + ["--trivial", "No further changes."])

    def test_same_size_rewrite_does_not_hide_a_codex_command(self):
        transcript = self.transcript()
        self.codex_command(transcript, "git status")
        args = self.base_args + self.session + ["--transcript", str(transcript)]
        main(args + self.capture)
        transcript.write_bytes(transcript.read_bytes().replace(b"git status", b"git commit"))
        with self.assertRaisesRegex(core.VaultError, "trivial refused"):
            main(args + ["--trivial", "No further changes."])

    def test_claude_ack_checks_the_actual_line_hashes(self):
        transcript = self.transcript("claude", model="claude-opus-5")
        self.append_rows(transcript,
                         {"type": "assistant", "message": {"content": [
                             {"type": "tool_use", "id": "w", "name": "Edit", "input": {"file_path": "first.py"}}]}},
                         {"type": "user", "message": {"content": [
                             {"type": "tool_result", "tool_use_id": "w", "content": "ok"}]}})
        args = self.base_args + ["--source", "claude", "--session", "session-1", "--transcript", str(transcript)]
        main(args + self.capture)
        payload = {"session_id": "session-1", "transcript_path": str(transcript)}
        self.assertEqual(hooks.stop_gate(payload, self.vault, self.directory)[0], 0)
        transcript.write_bytes(transcript.read_bytes().replace(b"first.py", b"other.py"))
        self.assertEqual(hooks.stop_gate(payload, self.vault, self.directory)[0], 2)
        with self.assertRaisesRegex(core.VaultError, "trivial refused"):
            main(args + ["--trivial", "No further changes."])

    def test_fragmented_codex_tool_calls_are_one_piece_of_evidence(self):
        transcript = self.transcript()
        self.codex_command(transcript, "echo " + "x" * 33_000 + "\ngit commit -m change")
        args = self.base_args + self.session + ["--transcript", str(transcript)]
        with self.assertRaisesRegex(core.VaultError, "trivial refused"):
            main(args + ["--trivial", "Just looking."])
        receipt = main(args + self.capture)
        self.assertGreater(receipt["ranges"][-1]["fragments"], 1)
        self.assertEqual(main(args + ["--trivial", "No further changes."])["disposition"], "trivial")


class RecoveryTests(CheckpointFixture):
    def interrupt_receipt(self, args):
        with mock.patch("vault_capture.record_receipt", side_effect=OSError("fixture interruption")):
            with self.assertRaisesRegex(OSError, "fixture interruption"):
                main(args)
        self.assertFalse(self.coverage.exists())
        self.assertFalse(self.ack.exists())
        self.assertFalse(self.outcomes.exists())
        return next(self.vault.root.rglob("2026-*.md"))

    def test_recovering_missing_receipt_never_claims_later_work(self):
        transcript = self.transcript()
        args = self.base_args + self.session + ["--transcript", str(transcript)]
        end = transcript.stat().st_size
        daily = self.interrupt_receipt(args + self.capture)
        original = daily.read_bytes()
        pending = next((self.vault.state / "checkpoint-pending").glob("*.json"))
        proof = json.loads(pending.read_bytes())
        self.assertEqual(set(proof), {"at", "count", "digest"})
        self.assertNotIn("working change", core.read_text(pending))
        self.codex_command(transcript, "git commit -m later")
        self.append_rows(transcript, {"type": "response_item", "timestamp": "2026-09-07T21:42:10Z",
                                      "payload": {"type": "function_call_output", "output": "Recorded on another day."}})
        result = main(args + self.capture)
        self.assertEqual(result["ranges"][-1]["end"], end)
        self.assertEqual(result["at"], proof["at"])
        self.assertEqual(json.loads(self.ack.read_bytes())["through"], end)
        self.assertEqual(daily.read_bytes(), original)
        self.assertFalse(pending.exists())
        with self.assertRaisesRegex(core.VaultError, "trivial refused"):
            main(args + ["--trivial", "Nothing new."])

    def test_recovering_missing_receipt_detects_rewritten_source(self):
        transcript = self.transcript()
        args = self.base_args + self.session + ["--transcript", str(transcript)] + self.capture
        daily = self.interrupt_receipt(args)
        before = daily.read_bytes()
        original = transcript.read_bytes()
        transcript.write_bytes(original.replace(b"Verified the working change", b"Reviewed the working change"))
        with self.assertRaisesRegex(core.VaultError, "source changed"):
            main(args)
        self.assertFalse(self.coverage.exists())
        self.assertFalse(self.ack.exists())
        transcript.write_bytes(original)
        self.assertEqual(main(args)["disposition"], "captured")
        self.assertEqual(daily.read_bytes(), before)

    def test_orphaned_transaction_does_not_guess_its_source_boundary(self):
        args = self.base_args + self.session + ["--transcript", str(self.transcript())] + self.capture
        daily = self.interrupt_receipt(args)
        before = daily.read_bytes()
        next((self.vault.state / "checkpoint-pending").glob("*.json")).unlink()
        with self.assertRaisesRegex(core.VaultError, "already_covered"):
            main(args)
        self.assertEqual(daily.read_bytes(), before)
        self.assertFalse(self.coverage.exists())
        self.assertFalse(self.ack.exists())

    def test_refused_proposal_has_no_pending_checkpoint(self):
        args = self.base_args + self.session + ["--transcript", str(self.transcript())]
        with self.assertRaisesRegex(core.VaultError, "Invalid session topic"):
            main(args + ["--topic", "  ", "--done", "Test"])
        self.assertFalse(list((self.vault.state / "checkpoint-pending").glob("*.json")))
        self.assertFalse(self.coverage.exists())
        self.assertFalse(self.ack.exists())

    def test_journal_interruption_recovers_exactly_one_outcome(self):
        args = self.base_args + self.session + ["--transcript", str(self.transcript())] + self.capture
        for after_append in (False, True):
            with self.subTest(after_append=after_append):
                def interrupted(path, row, state):
                    if after_append:
                        core.append_jsonl(path, row, state)
                    raise OSError("journal unavailable")

                attempt = args + ["--reason", "Retry test " + str(after_append)]
                with mock.patch("vault_capture.append_jsonl", side_effect=interrupted):
                    with self.assertRaisesRegex(OSError, "journal unavailable"):
                        main(attempt)
                receipt = main(attempt)
                ids = [json.loads(line).get("id") for line in core.read_text(self.outcomes).splitlines()]
                self.assertEqual(ids.count(receipt["id"]), 1)
                self.assertFalse(list((self.vault.state / "checkpoint-pending").glob("*.json")))

    def test_resume_finishes_notes_but_requires_checkpoint_retry_for_coverage(self):
        transcript = self.transcript()
        args = self.base_args + self.session + ["--transcript", str(transcript)]
        topic = "00 - Inbox/Release.md"
        proposal = self.base / "capture.json"
        proposal.write_text(json.dumps({
            "days": [{"topic": "Release", "sections": {"What Got Done": ["Reviewed release."]}}],
            "operations": [{"path": topic, "expected_sha256": None, "content": HEADER + "\n# Release\n"}],
        }), encoding="utf-8")
        original_write = core.atomic_bytes

        def interrupt_daily(path, data):
            if core.is_daily(path):
                raise OSError("fixture interruption")
            original_write(path, data)

        with mock.patch.object(core, "atomic_bytes", side_effect=interrupt_daily):
            with self.assertRaisesRegex(core.VaultError, "resume"):
                main(args + ["--input", str(proposal)])
        tx = self.vault.unfinished()[0]["transaction_id"]
        topic_bytes = self.vault.path(topic).read_bytes()
        self.assertEqual(main(self.base_args[:-1] + ["resume", tx])["status"], "committed")
        daily = next(self.vault.root.rglob("2026-*.md"))
        restored = daily.read_bytes()
        self.assertFalse(self.coverage.exists())
        self.assertFalse(self.ack.exists())
        result = main(args + ["--input", str(proposal)])
        self.assertEqual(result["transaction_id"], tx)
        self.assertEqual(json.loads(self.coverage.read_bytes())["receipts"], [result])
        self.assertEqual(json.loads(self.ack.read_bytes())["receipt_id"], result["id"])
        self.assertEqual((self.vault.path(topic).read_bytes(), daily.read_bytes()), (topic_bytes, restored))


class DailyAnchorTests(CheckpointFixture):
    def setUp(self):
        super().setUp()
        _, self.path = self.daily()
        self.daily_file = self.vault.path(self.path)
        text = core.read_text(self.daily_file)
        self.session_text = text[text.index("## Session "):].rstrip()
        self.covered_args = self.base_args + self.session + ["--model", "gpt-6"]

    def test_multiday_capture_requires_every_original_anchor(self):
        transcript = self.transcript()
        self.append_rows(transcript, {"type": "response_item", "timestamp": "2026-09-07T21:42:10Z",
                                      "payload": {"type": "function_call_output", "output": "Reviewed another day."}})
        days = sorted({u["day"] for u in sources.stream_units(transcript, "codex", "session-1")})
        proposal = self.base / "days.json"
        proposal.write_text(json.dumps({"days": [{"topic": "Review", "day": day,
                                                   "sections": {"What Got Done": ["Checked " + day]}} for day in days]}),
                            encoding="utf-8")
        args = self.base_args + self.session + ["--transcript", str(transcript), "--input", str(proposal)]
        receipt = main(args)
        self.assertEqual(len(receipt["anchors"]), 2)
        original = self.coverage.read_bytes()
        for replacement in (receipt["anchors"][:1], receipt["anchors"][:1] * 2):
            state = json.loads(original)
            state["receipts"][0]["anchors"] = replacement
            core.atomic_json(self.coverage, state)
            self.assertEqual(sources.verified_receipts(self.vault, "codex", "session-1"), [])
            with self.assertRaisesRegex(core.VaultError, "no longer verifies"):
                main(args)

    def covered(self, anchor):
        source = self.base / "covered.json"
        source.write_text(json.dumps({"disposition": "already_covered", "reason": "Recorded earlier.",
                                      "anchors": [anchor]}), encoding="utf-8")
        return main(self.covered_args + ["--input", str(source)])

    def test_complete_crlf_anchor_survives_a_later_append(self):
        before = self.daily_file.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        self.daily_file.write_bytes(before)
        session = self.session_text.replace("\r\n", "\n").replace("\n", "\r\n")
        first = self.covered({"path": self.path, "text": session})
        self.assertEqual(self.daily_file.read_bytes(), before)
        self.daily(marker="<!-- vault-capture:two -->", topic="Next session")
        self.assertEqual(sources.verified_receipts(self.vault, "codex", "session-1"), [first])

    def test_partial_combined_or_fenced_sessions_do_not_count(self):
        self.daily(marker="<!-- vault-capture:two -->", topic="Next session")
        text = core.read_text(self.daily_file)
        whole_pair = text[text.index("## Session "):].rstrip()
        fenced = self.session_text.replace("Session 1", "Session 77")
        self.daily_file.write_bytes((text + "\n## Examples\n\n~~~md\n" + fenced + "\n~~~\n").encode())
        for label, fragment in (("prefix", self.session_text[:-10]), ("two sessions", whole_pair), ("example", fenced)):
            with self.subTest(label=label), self.assertRaisesRegex(core.VaultError, "anchor"):
                self.covered({"path": self.path, "text": fragment})
        self.assertFalse(self.coverage.exists())
        self.assertFalse(self.ack.exists())

    def test_only_real_dated_daily_notes_can_supply_anchors(self):
        for name in ("01 - Daily Notes/Notes.md", "01 - Daily Notes/2026-02-30.md",
                     "02 - Example Project/01 - Daily Notes/2026-09-05.md"):
            target = self.vault.path(name)
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes(self.daily_file.read_bytes())
            with self.subTest(name=name), self.assertRaisesRegex(core.VaultError, "anchor"):
                self.covered({"path": name, "text": self.session_text})
        self.assertFalse(self.coverage.exists())

    def test_substituting_another_real_anchor_invalidates_capture(self):
        args = self.base_args + self.session + ["--transcript", str(self.transcript())]
        main(args + self.capture)
        state = json.loads(self.coverage.read_bytes())
        state["receipts"][0]["anchors"] = [{"path": self.path, "text": self.session_text,
                                            "sha256": core.sha(self.session_text.encode())}]
        core.atomic_json(self.coverage, state)
        self.assertEqual(sources.verified_receipts(self.vault, "codex", "session-1"), [])
        with self.assertRaisesRegex(core.VaultError, "no longer verifies"):
            main(args + self.capture)

    def test_example_marker_cannot_allow_partial_topic_writes(self):
        self.daily_file.write_bytes(self.daily_file.read_bytes() + b"\n## Example\n~~~\n<!-- vault-capture:decoy -->\n~~~\n")
        path = "00 - Inbox/Not yet.md"
        proposal = {"disposition": "captured", "reason": "Check daily before writes",
                    "evidence": [{"kind": "attested", "agent": "codex", "model": "gpt-6"}],
                    "days": [{"day": "2026-09-05", "time": "4:30 PM", "topic": "Work",
                              "sections": {"What Got Done": ["Changed the topic."]}}],
                    "operations": [{"path": path, "expected_sha256": None, "content": HEADER + "\n# Work\n"}]}
        with self.assertRaisesRegex(core.VaultError, "marker"):
            capture.apply_proposal(self.vault, proposal, "gpt-6", [], "codex", "session-1", "decoy",
                                   tier="attested", model_source="self-report")
        self.assertFalse(self.vault.path(path).exists())
        self.assertFalse(self.coverage.exists())

    def test_one_daily_is_read_once_per_batch_verification(self):
        args = self.covered_args + ["--day", "2026-09-05"] + self.capture
        first = main(args)
        second = main(args + ["--reason", "Follow-up review"])
        with mock.patch.object(self.vault, "inspect", wraps=self.vault.inspect) as inspect:
            self.assertEqual(sources.verified_receipts(self.vault, "codex", "session-1"), [first, second])
        inspect.assert_called_once_with(self.path)
        # No persistent cache: a later verification sees a changed note.
        self.daily_file.write_bytes(self.daily_file.read_bytes().replace(b"Checked the working change.", b"Changed."))
        self.assertEqual(sources.verified_receipts(self.vault, "codex", "session-1"), [])
