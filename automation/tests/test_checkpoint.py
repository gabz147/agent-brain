"""Checkpoint input modes and evidence, using disposable vaults and synthetic transcripts."""
import datetime as dt
import json
import subprocess
import sys
from unittest import mock

from test_vault import Fixture
import vault_core as core
import vault_sources as sources
from vaultctl import main


class CheckpointTests(Fixture):
    def setUp(self):
        super().setUp()
        self.base_args = ["--vault", str(self.vault.root), "--state", str(self.vault.state),
                          "--backups", str(self.vault.backups), "checkpoint"]
        self.session = ["--source", "codex", "--session", "session-1"]
        self.key = sources.source_key("codex", "session-1")
        self.ack = self.vault.state / "live" / (self.key + ".json")
        self.coverage = sources.receipt_path(self.vault, "codex", "session-1")

    def cli(self, args, *, stdin=None):
        result = subprocess.run([sys.executable, str(core.HERE / "vaultctl.py"), *self.base_args, *args],
                                input=stdin, capture_output=True, text=True, encoding="utf-8",
                                cwd=self.base, timeout=15)
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return result.returncode, json.loads(result.stdout)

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
                self.assertFalse((self.vault.state / "outcomes.jsonl").exists())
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
        with transcript.open("a", encoding="utf-8") as output:
            output.write(json.dumps({"type": "response_item", "timestamp": "2026-09-05T21:42:10Z",
                                     "payload": {"type": "function_call", "name": "exec_command",
                                                 "arguments": json.dumps({"cmd": "git commit -m work"})}}) + "\n")
        path = self.base / "proposal.json"
        path.write_text(json.dumps({"disposition": "trivial", "reason": reason}), encoding="utf-8")
        with self.assertRaisesRegex(core.VaultError, "trivial refused"):
            main(args + ["--input", str(path)])
        self.assertEqual(before, (self.coverage.read_bytes(), self.ack.read_bytes()))
