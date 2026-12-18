"""The transcript-free gate and the Codex hooks it drives, replayed from synthetic payloads."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_vault import Fixture
import vault_adapters
import vault_core as core
import vault_gate as gate
from vaultctl import main

REPO = Path(__file__).resolve().parents[2]
NOTE = "---\nstatus: active\nproject: meta\ntype: reference\nupdated_by: gpt-6\nupdated: 2026-09-05\n---\n# Gate note\n"
HAS_GIT = shutil.which("git") is not None


def patch_payload(cwd, session, *paths):
    body = "".join(f"*** Add File: {p}\n+text\n" for p in paths)
    return {"session_id": session, "cwd": str(cwd), "hook_event_name": "PostToolUse", "model": "gpt-6", "tool_name": "apply_patch",
            "tool_input": {"command": "*** Begin Patch\n" + body + "*** End Patch\n"}}


class GateTests(Fixture):
    def setUp(self):
        super().setUp()
        self.work = self.base / "work"
        self.work.mkdir()
        self.codex = vault_adapters.load()["codex"]

    def run_hook(self, event, payload, config=None):
        return gate.hook("codex", event, payload, self.codex, self.vault, config)

    def stop(self, session="s-1", at=10_000_000, **extra):
        payload = dict({"session_id": session, "cwd": str(self.work), "model": "gpt-6", "transcript_path": None,
                        "hook_event_name": "Stop", "stop_hook_active": False}, **extra)
        return gate.emit("json-decision-block", gate.stop(self.vault, "codex", payload, current_ms=at, directory=self.directory))

    def test_patch_paths_and_extractors(self):
        command = "*** Begin Patch\n*** Update File: a.md\n@@\n*** Delete File: b.py\n*** Add File: c d.md\n*** Move to: e.md\n*** End Patch"
        self.assertEqual(gate.patch_paths(command), ["a.md", "b.py", "c d.md", "e.md"])
        n, m = str(self.base / "n.md"), str(self.base / "m.md")
        payload = {"cwd": str(self.work), "tool_input": {"file_path": n, "edits": [{"file_path": m}, {"nope": 1}]}}
        self.assertEqual(gate.written_paths(payload, ["tool_input.file_path", "tool_input.edits[].file_path", "tool_input.missing"]), [n, m])
        self.assertEqual(gate.written_paths(patch_payload(self.work, "s", "rel.md"), ["apply_patch:tool_input.command"]), [str(self.work / "rel.md")])
        self.assertTrue(gate.scratch(str(self.base / "x" / "scratchpad" / "a.md"), self.work))
        self.assertFalse(gate.scratch(str(self.work / "a.md"), self.work))

    def test_no_delta_means_no_request_and_flags_short_circuit(self):
        self.assertEqual(self.stop(), (0, "", ""))
        self.assertEqual(self.stop(stop_hook_active=True), (0, "", ""))
        self.assertEqual(gate.stop(self.vault, "codex", {"cwd": str(self.work)}), "")
        (self.directory / "automation-state.json").write_text(json.dumps({"paused": True, "scope": "all"}), encoding="utf-8")
        self.run_hook("PostToolUse", patch_payload(self.work, "s-1", "code.py"))
        self.assertEqual(self.stop(), (0, "", ""))

    def test_a_write_requests_once_per_delta_and_window_then_a_receipt_covers_it(self):
        self.assertEqual(self.run_hook("PostToolUse", patch_payload(self.work, "s-1", "code.py")), (0, "", ""))
        code, out, err = self.stop()
        self.assertEqual(code, 0)
        request = json.loads(out)
        self.assertEqual(request["decision"], "block")
        self.assertTrue(request["reason"].startswith(gate.PREFIX + "s-1."))
        self.assertIn("--source codex --session s-1 --model gpt-6", request["reason"])
        # Same delta, or inside the ten-minute window: silent.
        self.assertEqual(self.stop(at=10_000_000 + 60_000), (0, "", ""))
        self.assertEqual(self.stop(at=10_000_000 + 700_000), (0, "", ""))
        self.run_hook("PostToolUse", patch_payload(self.work, "s-1", "more.py"))
        self.assertEqual(self.stop(at=10_000_000 + 120_000), (0, "", ""))
        self.assertTrue(self.stop(at=10_000_000 + 700_000)[1])
        # The agent checkpoints; the recorded work no longer asks.
        base = ["--vault", str(self.vault.root), "--state", str(self.vault.state), "--backups", str(self.vault.backups), "checkpoint"]
        main(base + ["--source", "codex", "--session", "s-1", "--model", "gpt-6", "--topic", "Gate", "--done", "Wrote code"])
        self.assertEqual(self.stop(at=10_000_000 + 2_000_000), (0, "", ""))
        # Another session is unaffected by this one's receipt.
        self.run_hook("PostToolUse", patch_payload(self.work, "s-2", "other.py"))
        self.assertTrue(self.stop(session="s-2", at=10_000_000 + 2_000_000)[1])

    def test_long_answer_counts_only_beside_tool_use(self):
        text = "x" * 2000
        self.assertEqual(self.stop(last_assistant_message=text), (0, "", ""))
        config = {"hooks": {"shell_log": True}}
        for _ in range(5):
            self.run_hook("PostToolUse", {"session_id": "s-1", "cwd": str(self.work), "tool_name": "Bash",
                                          "tool_input": {"command": "ls -la"}}, config)
        self.assertEqual(self.stop(last_assistant_message="short"), (0, "", ""))
        self.assertTrue(self.stop(at=10_000_000 + 700_000, last_assistant_message=text)[1])
        # Shell calls are not logged unless shell logging is on.
        self.run_hook("PostToolUse", {"session_id": "s-3", "cwd": str(self.work), "tool_name": "Bash", "tool_input": {"command": "git commit -m x"}})
        self.assertFalse(gate.turnlog_path(self.vault, gate._key("codex", {"session_id": "s-3"})[0]).exists())

    @unittest.skipUnless(HAS_GIT, "needs git")
    def test_git_delta_since_session_start(self):
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
        subprocess.run(["git", "init", "-q", str(self.work)], check=True)
        (self.work / "a.txt").write_text("a", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.work), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.work), "commit", "-qm", "one"], check=True, env=env)
        with mock.patch("vault_recall.session_brief", return_value="brief"):
            self.assertEqual(self.run_hook("SessionStart", {"session_id": "s-1", "cwd": str(self.work), "source": "startup"}),
                             (0, "brief\nThis session's checkpoint flags: --source codex --session s-1", ""))
        self.assertEqual(self.stop(), (0, "", ""))
        (self.work / "b.txt").write_text("b", encoding="utf-8")  # one more dirty file, made by a shell nobody logged
        self.assertTrue(self.stop(at=10_000_000 + 700_000)[1])

    def test_home_and_root_have_no_fingerprint(self):
        self.assertEqual(gate.git_fingerprint(Path.home()), "unavailable")
        self.assertEqual(gate.git_fingerprint(Path(self.base.anchor)), "unavailable")

    def test_controller_commits_count_but_checkpoints_do_not(self):
        with mock.patch("vault_recall.session_brief", return_value=""):
            self.run_hook("SessionStart", {"session_id": "s-1", "cwd": str(self.work)})
        base = ["--vault", str(self.vault.root), "--state", str(self.vault.state), "--backups", str(self.vault.backups), "checkpoint"]
        main(base + ["--source", "other", "--model", "m", "--topic", "Other agent", "--done", "Its own checkpoint"])
        self.assertEqual(self.stop(), (0, "", ""))
        self.vault.commit([{"path": "00 - Inbox/Gate note.md", "expected_sha256": None, "content": NOTE}], "gpt-6", "Add a note")
        self.assertTrue(self.stop(at=10_000_000 + 700_000)[1])

    def test_only_completed_local_transactions_count_as_work(self):
        result = self.vault.commit([{"path": "00 - Inbox/Gate note.md", "expected_sha256": None,
                                     "content": NOTE}], "gpt-6", "Add a note")
        manifest = self.vault.backups / result["transaction_id"] / "manifest.json"
        saved = json.loads(core.read_text(manifest))
        for name, changes in (("foreign", {"root": str(self.base / "other-vault")}),
                              ("abandoned", {"status": "abandoned"}), ("pending", {"status": "prepared"}),
                              ("partial", {"status": "interrupted"}), ("copied", {"transaction_id": "other"}),
                              ("no-files", {"files": []}), ("no-time", {"completed_at": "yesterday"}),
                              ("no-reason", {"reason": None}), ("checkpoint", {"reason": "Capture test"})):
            core.atomic_json(self.vault.backups / name / "manifest.json",
                             {**saved, "transaction_id": name, **changes})
        core.atomic_json(self.vault.backups / "malformed" / "manifest.json", [])
        self.assertEqual(gate.controller_commits_since(self.vault, None), 1)
        # Re-indexing an old directory cannot turn it into a new commit.
        when = gate._stamp(saved["completed_at"])
        os.utime(manifest.parent, (when.timestamp() + 2,) * 2)
        self.assertEqual(gate.controller_commits_since(self.vault, when), 0)

    def test_bad_turnlog_rows_do_not_mask_real_writes(self):
        key = gate._key("codex", {"session_id": "s-1"})[0]
        log = gate.turnlog_path(self.vault, key)
        log.parent.mkdir(parents=True)
        log.write_bytes(b'null\n[]\n{"partial":\n{"at":"bad"}\n\xff\n')
        self.assertEqual(self.stop(), (0, "", ""))
        self.run_hook("PostToolUse", patch_payload(self.work, "s-1", "code.py"))
        self.assertTrue(self.stop(at=10_000_000 + 700_000)[1])
        args = ["--vault", str(self.vault.root), "--state", str(self.vault.state),
                "--backups", str(self.vault.backups), "checkpoint",
                "--source", "codex", "--session", "s-1", "--model", "gpt-6"]
        for flags in (["--trivial", "No work"], []):
            with mock.patch("sys.stdin", io.StringIO('{"disposition":"trivial","reason":"No work"}')):
                with self.assertRaisesRegex(core.VaultError, "1 vault/project writes"):
                    main(args + flags)

    def test_post_tool_validates_vault_notes_it_wrote(self):
        note = self.vault.root / "00 - Inbox/Bad.md"
        note.parent.mkdir()
        note.write_text("# no metadata\n", encoding="utf-8")
        code, out, err = self.run_hook("PostToolUse", patch_payload(self.vault.root, "s-1", "00 - Inbox/Bad.md"))
        self.assertEqual(code, 2)
        self.assertIn("Vault validation failed", err)
        note.write_text(NOTE, encoding="utf-8")
        self.assertEqual(self.run_hook("PostToolUse", patch_payload(self.vault.root, "s-1", "00 - Inbox/Bad.md")), (0, "", ""))
        # A payload that names no path falls back to notes modified in the last few seconds.
        note.write_text("# broken again\n", encoding="utf-8")
        code, _, err = self.run_hook("PostToolUse", {"session_id": "s-1", "cwd": str(self.work), "tool_name": "mcp__fs__write", "tool_input": {}})
        self.assertEqual(code, 2)
        self.assertIn("Bad.md", err)

    def test_dialects(self):
        self.assertEqual(gate.emit("exit2-stdout-async", "x"), (2, "x", ""))
        self.assertEqual(gate.emit("json-followup", "x"), (0, '{"followup_message": "x"}', ""))
        self.assertEqual(gate.emit("json-decision-continue", "x"), (0, '{"decision": "continue", "reason": "x"}', ""))
        self.assertEqual(gate.emit("json-decision-continue", ""), (0, "{}", ""))
        self.assertEqual(gate.emit("exit1-stderr", "x"), (1, "", "x"))
        self.assertEqual(gate.emit("none", "x"), (0, "", ""))
        self.assertEqual(gate.emit("json-decision-block", ""), (0, "", ""))

    def test_pre_tool_blocks_windows_ads_trailing_dots_and_obsidian_plugins(self):
        extractors = ["tool_input.file_path"]
        for bad in (
            str(self.vault.root / "00 - Inbox/brandnew.md::$DATA"),
            str(self.vault.root / "00 - Inbox/brandnew.md."),
            str(self.vault.root / "00 - Inbox/brandnew.md "),
            str(self.vault.root / ".obsidian/plugins/agent-pulse/main.js"),
            str(self.vault.root / ".obsidian/community-plugins.json"),
        ):
            with self.subTest(path=bad):
                refusal = gate.pre_tool(self.vault, {"cwd": str(self.work), "tool_input": {"file_path": bad}}, extractors)
                self.assertTrue(refusal, f"Expected refusal for {bad}")

    def test_codex_stop_uses_transcript_when_present_and_refuse_trivial_covers_codex(self):
        import types, vaultctl
        rollout = self.base / "codex-rollout.jsonl"
        rollout.write_text("\n".join([
            json.dumps({"timestamp": "2026-11-30T05:40:00Z", "type": "session_meta", "payload": {"id": "cx-1"}}),
            json.dumps({"timestamp": "2026-11-30T05:40:01Z", "type": "turn_context", "payload": {"model": "gpt-6"}}),
            json.dumps({"timestamp": "2026-11-30T05:40:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Fix app.py"}}),
            json.dumps({"timestamp": "2026-11-30T05:40:05Z", "type": "response_item",
                        "payload": {"type": "custom_tool_call", "name": "apply_patch", "input": "*** Begin Patch\n*** Add File: app.py\n+x\n*** End Patch\n"}}),
        ]) + "\n", encoding="utf-8")
        self.run_hook("PostToolUse", patch_payload(self.work, "cx-1", "app.py"))
        code, out, _ = gate.emit(
            "json-decision-block",
            gate.stop(self.vault, "codex", {"session_id": "cx-1", "cwd": str(self.work), "model": "gpt-6",
                                            "transcript_path": str(rollout), "stop_hook_active": False},
                      current_ms=10_000_000, directory=self.directory, transcript_adapter="codex-rollout"),
        )
        self.assertEqual(code, 0)
        self.assertIn(f'--source codex --session cx-1 --transcript "{rollout}"', json.loads(out)["reason"])
        with self.assertRaises(core.VaultError):
            vaultctl.refuse_trivial(self.vault, types.SimpleNamespace(source="codex", session="cx-1", transcript=str(rollout)))
        with self.assertRaises(core.VaultError):
            vaultctl.refuse_trivial(self.vault, types.SimpleNamespace(source="codex", session="cx-1", transcript=None))


class InstalledCodexHookTests(unittest.TestCase):
    """The hooks.json the installer writes, run the way Codex runs it: $SHELL -lc on POSIX, cmd.exe /C on Windows."""

    def test_installed_codex_hooks_round_trip(self):
        spec = importlib.util.spec_from_file_location("brain_install_gate", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        with tempfile.TemporaryDirectory(prefix="brain codex hooks ") as tmp:
            home = Path(tmp).resolve() / "Some User"
            vault = home / "Brain"
            hooks_file = home / ".codex/hooks.json"
            hooks_file.parent.mkdir(parents=True)
            unrelated = {"type": "command", "command": "echo unrelated"}
            hooks_file.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [unrelated]}]}}), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                installer.install(home, vault, apply=True, client="codex")
            data = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertEqual(data["hooks"]["Stop"][0]["hooks"], [unrelated])
            self.assertEqual(set(data["hooks"]), {"SessionStart", "PostToolUse", "Stop"})
            self.assertEqual(installer.installation(home, vault, client="codex"), {})
            env = {k: v for k, v in os.environ.items() if not k.startswith("BRAIN_") and k not in ("VAULT_AUTOMATION_DIR", "VAULT_AUTOMATION")}
            env.update(HOME=str(home), USERPROFILE=str(home), PYTHONIOENCODING="utf-8")

            def run(event, payload):
                group = data["hooks"][event][-1]
                line = group["hooks"][0]["command"]
                command = f'cmd.exe /C "{line}"' if os.name == "nt" else ["/bin/sh", "-lc", line]
                return subprocess.run(command, input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8",
                                      env=env, cwd=str(home), timeout=60)

            started = run("SessionStart", {"session_id": "c-1", "cwd": str(home), "source": "startup", "model": "gpt-6"})
            self.assertEqual(started.returncode, 0, started.stderr)
            self.assertIn("Brain", started.stdout)
            bad = vault / "00 - Inbox/Codex note.md"
            bad.write_text("# missing metadata\n", encoding="utf-8")
            posted = run("PostToolUse", patch_payload(vault, "c-1", "00 - Inbox/Codex note.md"))
            self.assertEqual(posted.returncode, 2, posted.stdout + posted.stderr)
            self.assertIn("Vault validation failed", posted.stderr)
            stopped = run("Stop", {"session_id": "c-1", "cwd": str(home), "model": "gpt-6", "transcript_path": None, "stop_hook_active": False})
            self.assertEqual(stopped.returncode, 0, stopped.stderr)
            reason = json.loads(stopped.stdout)["reason"]
            self.assertTrue(reason.startswith(gate.PREFIX + "c-1."))
            again = run("Stop", {"session_id": "c-1", "cwd": str(home), "stop_hook_active": True})
            self.assertEqual((again.returncode, again.stdout), (0, ""))
            # Garbage in fails open and leaves a diagnostic.
            broken = run("Stop", "not json")
            self.assertEqual((broken.returncode, broken.stdout), (0, ""))
            self.assertIn("codex Stop", (home / ".agent-brain/automation/hook-errors.jsonl").read_text(encoding="utf-8"))


class InstalledAntigravityHookTests(unittest.TestCase):
    """The ~/.gemini/config/hooks.json bundle the installer writes, plus antigravity-jsonl transcript verification."""

    def test_installed_antigravity_hooks_and_transcript_round_trip(self):
        spec = importlib.util.spec_from_file_location("brain_install_agy_gate", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        with tempfile.TemporaryDirectory(prefix="brain agy hooks ") as tmp:
            home = Path(tmp).resolve() / "Some User"
            vault = home / "Brain"
            hooks_file = home / ".gemini/config/hooks.json"
            hooks_file.parent.mkdir(parents=True)
            unrelated = {"PreInvocation": [{"type": "command", "command": "echo kit"}]}
            hooks_file.write_text(json.dumps({"antigravity-kit-nudge": unrelated}), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                installer.install(home, vault, apply=True, client="antigravity")
            data = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertEqual(data["antigravity-kit-nudge"], unrelated)
            bundle = data["agent-brain-vault"]
            self.assertEqual(set(bundle), {"SessionStart", "PreToolUse", "PostToolUse", "Stop"})
            self.assertEqual(installer.installation(home, vault, client="antigravity"), {})

            env = {k: v for k, v in os.environ.items() if not k.startswith("BRAIN_") and k not in ("VAULT_AUTOMATION_DIR", "VAULT_AUTOMATION")}
            env.update(HOME=str(home), USERPROFILE=str(home), PYTHONIOENCODING="utf-8")

            def run(event, payload):
                entry = bundle[event][0]
                line = entry["hooks"][0]["command"] if "hooks" in entry else entry["command"]
                command = f'cmd.exe /C "{line}"' if os.name == "nt" else ["/bin/sh", "-lc", line]
                return subprocess.run(command, input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8",
                                      env=env, cwd=str(home), timeout=60)

            transcript = home / "transcript.jsonl"
            transcript.write_text("\n".join([
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                            "created_at": "2026-11-30T05:40:57Z", "content": "Wire antigravity into agent-brain"}),
                json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                            "created_at": "2026-11-30T05:41:00Z", "model": "gemini-4-neon-high",
                            "thinking": "secret reasoning must not leak",
                            "tool_calls": [{"name": "write_file", "args": {"Path": str(home / "app.py")}}]}),
                json.dumps({"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
                            "created_at": "2026-11-30T05:41:05Z", "model": "gemini-4-neon-high",
                            "content": "Wired antigravity successfully."}),
            ]) + "\n", encoding="utf-8")

            started = run("SessionStart", {"conversationId": "ag-1", "cwd": str(home), "modelName": "auto", "transcriptPath": str(transcript)})
            self.assertEqual(started.returncode, 0, started.stderr)
            injected = json.loads(started.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("--source antigravity --session ag-1 --transcript", injected)
            self.assertNotIn("--model auto", injected)

            denied = run("PreToolUse", {"conversationId": "ag-1", "cwd": str(home),
                                        "toolCall": {"name": "write_file", "args": {"Path": str(vault / "00 - Inbox/Direct.md")}}})
            self.assertEqual(denied.returncode, 0, denied.stderr)
            self.assertEqual(json.loads(denied.stdout)["decision"], "deny")

            allowed = run("PreToolUse", {"conversationId": "ag-1", "cwd": str(home),
                                         "toolCall": {"name": "write_file", "args": {"Path": str(home / "app.py")}}})
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            self.assertEqual(json.loads(allowed.stdout)["decision"], "allow")

            posted = run("PostToolUse", {"conversationId": "ag-1", "cwd": str(home),
                                         "toolCall": {"name": "write_file", "args": {"Path": str(home / "app.py")}}})
            self.assertEqual((posted.returncode, posted.stdout.strip()), (0, "{}"))

            stopped = run("Stop", {"conversationId": "ag-1", "cwd": str(home), "modelName": "gemini-4-neon-high",
                                   "transcriptPath": str(transcript), "continuationActive": False, "terminationReason": "NO_TOOL_CALL"})
            self.assertEqual(stopped.returncode, 0, stopped.stderr)
            stop_json = json.loads(stopped.stdout)
            self.assertEqual(stop_json["decision"], "continue")
            self.assertIn("--source antigravity --session ag-1 --transcript", stop_json["reason"])

            # Checkpoint using the real antigravity-jsonl transcript verifies the model and satisfies Stop.
            auto = home / ".agent-brain/automation"
            cp = subprocess.run([sys.executable, str(auto / "vaultctl.py"),
                                 "--vault", str(vault), "--state", str(auto / "state-v2"), "--backups", str(home / "Brain Backups/versions"),
                                 "checkpoint", "--summary", "--source", "antigravity", "--session", "ag-1",
                                 "--transcript", str(transcript), "--topic", "Wire Antigravity",
                                 "--done", "Added antigravity adapter and transcript reader"],
                                capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
            receipt = json.loads(cp.stdout)
            self.assertEqual(receipt["writer_model"], "gemini-4-neon-high")
            self.assertEqual(receipt["tier"], "transcript")

            after = run("Stop", {"conversationId": "ag-1", "cwd": str(home), "modelName": "gemini-4-neon-high",
                                 "transcriptPath": str(transcript), "continuationActive": False, "terminationReason": "NO_TOOL_CALL"})
            self.assertEqual((after.returncode, after.stdout.strip()), (0, "{}"))

    def test_antigravity_subagents_skip_brief_and_stop_but_keep_write_guard(self):
        adapter = vault_adapters.load()["antigravity"]
        with tempfile.TemporaryDirectory(prefix="brain agy sub ") as tmp:
            base = Path(tmp).resolve()
            vault_dir = base / "Brain"
            (vault_dir / "VAULT-INDEX.md").parent.mkdir(parents=True)
            (vault_dir / "VAULT-INDEX.md").write_text(NOTE, encoding="utf-8")
            ws = base / "repo"
            ws.mkdir()
            v = core.Vault(root=vault_dir, state=base / "state", backups=base / "backups")

            # 1. Subagent SessionStart before transcript steps exist (empty lastUserInput, workspacePaths URI).
            code, out, _ = gate.hook("antigravity", "SessionStart", {
                "conversationId": "sub-early", "workspacePaths": [ws.as_uri()],
                "lastUserInput": "", "transcriptPath": str(base / "missing.jsonl"),
            }, adapter, vault=v)
            self.assertEqual((code, out), (0, "{}"))

            # 2. Subagent transcript (opens with SYSTEM_MESSAGE, no USER_INPUT) that wrote a project file.
            sub_tx = base / "sub_transcript.jsonl"
            sub_tx.write_text("\n".join([
                json.dumps({"step_index": 0, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE",
                            "created_at": "2026-12-05T17:00:00Z", "content": "injected"}),
                json.dumps({"step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                            "created_at": "2026-12-05T17:00:01Z", "content": "Worker task brief"}),
                json.dumps({"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-05T17:00:02Z", "model": "gemini-4-hydrogen",
                            "tool_calls": [{"name": "write_file", "args": {"Path": str(ws / "worker.py")}}]}),
                json.dumps({"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-05T17:00:05Z", "model": "gemini-4-hydrogen", "content": "Done."}),
            ]) + "\n", encoding="utf-8")

            self.assertEqual(gate.hook("antigravity", "SessionStart", {
                "conversationId": "sub-tx", "workspacePaths": [ws.as_uri()], "transcriptPath": str(sub_tx),
            }, adapter, vault=v), (0, "{}", ""))
            self.assertEqual(gate.hook("antigravity", "PostToolUse", {
                "conversationId": "sub-tx", "workspacePaths": [ws.as_uri()], "transcriptPath": str(sub_tx),
                "toolCall": {"name": "write_file", "args": {"Path": str(ws / "worker.py")}},
            }, adapter, vault=v), (0, "{}", ""))
            self.assertEqual(gate.hook("antigravity", "Stop", {
                "conversationId": "sub-tx", "workspacePaths": [ws.as_uri()], "transcriptPath": str(sub_tx),
                "continuationActive": False, "terminationReason": "NO_TOOL_CALL",
            }, adapter, vault=v), (0, "{}", ""))

            # 3. parentConversationId also marks a subagent, while PreToolUse still blocks direct vault writes.
            self.assertEqual(gate.hook("antigravity", "SessionStart", {
                "conversationId": "sub-parent", "parentConversationId": "main-1", "cwd": str(ws),
            }, adapter, vault=v), (0, "{}", ""))
            _, deny_out, _ = gate.hook("antigravity", "PreToolUse", {
                "conversationId": "sub-tx", "workspacePaths": [ws.as_uri()], "transcriptPath": str(sub_tx),
                "toolCall": {"name": "write_file", "args": {"Path": str(vault_dir / "00 - Inbox/SubDirect.md")}},
            }, adapter, vault=v)
            self.assertEqual(json.loads(deny_out)["decision"], "deny")

    def test_antigravity_failed_tools_wrapper_stripping_and_redaction(self):
        import vault_hooks
        import vault_sources
        with tempfile.TemporaryDirectory(prefix="brain agy parse ") as tmp:
            base = Path(tmp).resolve()
            tx = base / "transcript_full.jsonl"
            tx.write_text("\n".join([
                json.dumps({
                    "step_index": 0, "source": "CORTEX_STEP_SOURCE_USER_EXPLICIT", "type": "CORTEX_STEP_TYPE_USER_INPUT",
                    "status": "DONE", "created_at": "2026-12-05T18:00:00Z",
                    "content": ("<USER_REQUEST>\nCheck deploy logs\n</USER_REQUEST>\n"
                                "<ADDITIONAL_METADATA>\n2026-12-05\n</ADDITIONAL_METADATA>\n"
                                "<USER_SETTINGS_CHANGE>\nModel changed\n</USER_SETTINGS_CHANGE>"
                                "The following is a <SYSTEM_MESSAGE> injected:\n<SYSTEM_MESSAGE>Brain brief</SYSTEM_MESSAGE>"),
                }),
                json.dumps({"step_index": 1, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE",
                            "status": "DONE", "created_at": "2026-12-05T18:00:01Z", "content": "Hook brief"}),
                json.dumps({
                    "step_index": 2, "source": "CORTEX_STEP_SOURCE_MODEL", "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                    "status": "DONE", "created_at": "2026-12-05T18:00:02Z", "model": "gemini-4-carbon-high",
                    "tool_calls": [
                        {"name": "write_file", "args": {"Path": str(base / "denied.md")}},
                        {"name": "run_command", "args": {"CommandLine": "git push origin main"}},
                    ],
                }),
                json.dumps({
                    "step_index": 3, "source": "MODEL", "type": "GENERIC", "status": "ERROR",
                    "error": "tool call denied by pre-tool hook", "created_at": "2026-12-05T18:00:03Z",
                    "content": "Created At: 2026-12-05\nCompleted At: 2026-12-05\nEncountered error",
                }),
                json.dumps({
                    "step_index": 4, "source": "CORTEX_STEP_SOURCE_MODEL", "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
                    "status": "DONE", "created_at": "2026-12-05T18:00:04Z",
                    "content": "Created At: 2026-12-05\nCompleted At: 2026-12-05\nCommand exited with code 1.\nfatal: rejected",
                }),
                json.dumps({
                    "step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "CANCELED",
                    "created_at": "2026-12-05T18:00:05Z", "model": "gemini-4-carbon-high",
                    "tool_calls": [{"name": "write_file", "args": {"Path": str(base / "canceled.py")}}],
                }),
                json.dumps({
                    "step_index": 6, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                    "created_at": "2026-12-05T18:00:06Z", "model": "gemini-4-carbon-high",
                    "content": "Both actions failed; nothing changed.",
                }),
            ]) + "\n", encoding="utf-8")

            rows = vault_hooks.latest_antigravity_turn(tx)
            sig = vault_hooks.antigravity_signals(rows, cwd=base)
            self.assertEqual(sig["writes"], [])
            self.assertEqual(sig["durable"], 0)
            self.assertFalse(sig["substantive"])

            units = list(vault_sources.stream_units(tx, "antigravity"))
            self.assertEqual(units[0]["role"], "user")
            self.assertEqual(units[0]["text"], "Check deploy logs")
            self.assertNotIn("Brain brief", "\n".join(u["text"] for u in units))
            tool_texts = [u["text"] for u in units if u["role"] == "tool_result"]
            self.assertTrue(any("fatal: rejected" in t and "Created At:" not in t for t in tool_texts))

        # Construct token shapes dynamically so repository secret scanners never match test literals.
        pem = "-----BEGIN " + "EC PRIVATE KEY-----\nMIIBMz...\n-----END " + "EC PRIVATE KEY-----"
        gh_pat = "github_pat_" + ("A1b2_" * 6)
        g_key = "AIza" + ("B" * 35)
        aws_key = "AKIA" + ("9" * 16)
        jwt = "eyJhbGciOi" + "." + "eyJzdWIiOi" + "." + ("S1g_" * 5)
        raw_secret = (
            f"url=https://admin:hunter42pass@db.example.com/app "
            f"keep_url=https://admin:<token>@db.example.com/app "
            f"OPENAI_API_KEY='realSecretValue123' EXAMPLE_TOKEN=$EXAMPLE_TOKEN "
            f"Authorization: Bearer superSecretBearerToken999 keep_bearer: Bearer $BEARER_ENV "
            f"{pem} {gh_pat} {g_key} {aws_key} {jwt} <private>never log this</private> tail <private>unclosed"
        )
        cleaned = vault_sources.clean_text(raw_secret)
        for leaked in ("hunter42pass", "realSecretValue123", "superSecretBearerToken999",
                       "MIIBMz", gh_pat, g_key, aws_key, jwt, "never log this", "unclosed"):
            self.assertNotIn(leaked, cleaned)
        self.assertIn("https://admin:<token>@db.example.com/app", cleaned)
        self.assertIn("EXAMPLE_TOKEN=$EXAMPLE_TOKEN", cleaned)
        self.assertIn("Bearer $BEARER_ENV", cleaned)

    @unittest.skipUnless(shutil.which("agy"), "agy CLI not installed")
    def test_real_agy_cli_end_to_end_with_mock_gemini(self):
        import http.server
        import threading

        spec = importlib.util.spec_from_file_location("brain_install_agy_e2e", REPO / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)

        scripted = []
        agent_requests = []

        class MockGemini(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("content-length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                if body.get("tools"):
                    agent_requests.append(body)
                    turn = scripted.pop(0) if scripted else {"text": "Done."}
                else:
                    turn = {"text": "Mock title"}
                parts = [{"functionCall": turn["functionCall"]}] if "functionCall" in turn else [{"text": turn["text"]}]
                payload = {
                    "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP", "index": 0}],
                    "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 2, "totalTokenCount": 12},
                    "modelVersion": "gemini-mock",
                }
                if "streamGenerateContent" in self.path:
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(f"data: {json.dumps(payload)}\r\n\r\n".encode())
                else:
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps(payload).encode())

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockGemini)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory(prefix="brain-agy-e2e-") as tmp:
                home = Path(tmp).resolve()
                vault = home / "Brain"
                ws = home / "workspace"
                ws.mkdir(parents=True)
                with contextlib.redirect_stdout(io.StringIO()):
                    installer.install(home, vault, apply=True, client="antigravity")

                env = {k: v for k, v in os.environ.items() if not k.startswith("BRAIN_") and k not in ("VAULT_AUTOMATION_DIR", "VAULT_AUTOMATION")}
                env.update(
                    HOME=str(home),
                    USERPROFILE=str(home),
                    PYTHONIOENCODING="utf-8",
                    GEMINI_API_KEY="mock-gemini-key",
                    GOOGLE_GEMINI_BASE_URL=f"http://127.0.0.1:{server.server_port}",
                )
                agy_bin = shutil.which("agy")

                # Run 1: direct vault write is denied by PreToolUse, and denied write does NOT trigger Stop continuation.
                blocked_note = vault / "00 - Inbox/Direct.md"
                scripted.extend([
                    {"functionCall": {"name": "write_file", "args": {"Path": str(blocked_note), "Content": "bad"}}},
                    {"text": "Write was refused by hook."},
                ])
                r1 = subprocess.run(
                    [agy_bin, "--settings", '{"modelProvider":"gemini"}', "--dangerously-skip-permissions",
                     "-p", "Try writing a vault note directly", "--output-format", "stream-json"],
                    cwd=str(ws), env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
                )
                self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
                self.assertFalse(blocked_note.exists())
                self.assertEqual(len(agent_requests), 2, "Denied write should not trigger a 3rd Stop continuation call")
                first_texts = [p.get("text", "") for c in agent_requests[0].get("contents", []) for p in c.get("parts", [])]
                self.assertTrue(any("--source antigravity --session" in t for t in first_texts))

                # Run 2: real project write succeeds and Stop continues the turn to request a checkpoint.
                agent_requests.clear()
                app_py = ws / "app.py"
                scripted.extend([
                    {"functionCall": {"name": "write_file", "args": {"Path": str(app_py), "Content": "x = 1\n"}}},
                    {"text": "Created app.py."},
                    {"text": "Checkpoint prompt received."},
                ])
                r2 = subprocess.run(
                    [agy_bin, "--settings", '{"modelProvider":"gemini"}', "--dangerously-skip-permissions",
                     "-p", "Create app.py in workspace", "--output-format", "stream-json"],
                    cwd=str(ws), env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
                )
                self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
                self.assertTrue(app_py.is_file())
                self.assertEqual(len(agent_requests), 3, "Expected Stop hook to continue the turn for checkpointing")
                third_texts = [p.get("text", "") for c in agent_requests[2].get("contents", []) for p in c.get("parts", [])]
                self.assertTrue(any("Vault checkpoint requested for session" in t for t in third_texts))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
