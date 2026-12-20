"""Compare the optional release binary with the Python implementation, including real setup."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_bundle import clean_env
from test_vault import Fixture
import vault_core as core
import vault_gate as gate
import vault_links as links
import vault_recall as recall
import vaultctl

REPO = Path(__file__).resolve().parents[2]
BINARY = REPO / "native/target/release" / recall.NATIVE_NAME


class FallbackTests(Fixture):
    def test_single_query_preserves_filename_and_joined_matches(self):
        with patch.object(recall, "_fields", side_effect=AssertionError("unnecessary parse")):
            self.assertEqual(recall.score_note("Notebook", "unrelated", ["book"]), 8)
            self.assertEqual(recall.score_note("Other", "unrelated", ["book"]), 0)
        self.assertEqual(recall.score_note("Other", "[[one]] and [[two]]", ["one two"]), 2)
        self.assertEqual(recall.score_note("Other", "# one\nbody\n# two", ["one\n# two"]), 4)

    def test_bad_scores_never_change_the_result(self):
        files = {"test.md": self.vault.root / "test.md"}
        files["test.md"].write_text("# Test", encoding="utf-8")
        with patch.object(recall, "NATIVE", Path(sys.executable).resolve()), \
                patch.object(recall, "brain_config", return_value={"native": True}), \
                patch.object(subprocess, "run") as run:
            for output in (b"bad", b"[]", b"[[18]]", b"[[false]]", b"[[-1]]", b"[[1,1]]", b"[null]"):
                run.return_value.stdout = output
                self.assertIsNone(recall._native_scores(files, [["test"]]))
            run.side_effect = subprocess.TimeoutExpired("rank", 1)
            self.assertIsNone(recall._native_scores(files, [["test"]]))
            run.reset_mock()
            self.assertIsNone(recall._native_scores(files, [["café"]]))
            rankings, _ = recall._rank_files(files, [["test"]])
            self.assertEqual(rankings, [[(13, "test.md", "test")]])
            run.assert_not_called()

    def test_select_the_helper_only_for_large_enough_scans(self):
        note = self.vault.root / "note.md"
        note.write_text("# Example", encoding="utf-8")
        for count, batch, expected in [(127, 1, False), (128, 1, True), (63, 2, False), (64, 2, True)]:
            with patch.object(recall, "_native_scores", return_value=None) as helper:
                ranks, _ = recall._rank_files({str(i): note for i in range(count)}, [["example"]] * batch)
                self.assertEqual(helper.called, expected)
                self.assertEqual(len(ranks[0]), count)

    def test_small_scans_old_helpers_and_bad_link_rows_use_python(self):
        with patch.object(links, "native_scan") as scan:
            links.audit(self.vault)
            scan.assert_not_called()
            for output in ([], [None], [[["yes", "note", ""]]], [[[True, "note", "wrong"]]],
                           [[[False, [], ""]]], [[[True, "note"]]]):
                scan.return_value = output
                self.assertIsNone(links._native_links(self.vault.root, [Path("source.md")]))
        with patch.object(recall, "NATIVE", Path(sys.executable).resolve()), \
                patch.object(recall, "brain_config", return_value={"native": True}), \
                patch.object(subprocess, "run") as run:
            self.assertIsNone(links._native_links(self.vault.root, [Path("source.md")]))
            run.assert_not_called()


@unittest.skipUnless(BINARY.is_file(), "build native/Cargo.toml in release mode for native integration tests")
class NativeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve() / "Example User"
        self.env = clean_env(self.home)
        self.vault = self.home / "Documents/Brain"
        self.auto = self.home / ".agent-brain/automation"

    def setup_command(self, *options, client="claude"):
        return subprocess.run([sys.executable, str(REPO / "install.py"), "--home", str(self.home),
                               "--client", client, "--apply", *options],
                              capture_output=True, check=True, env=self.env, timeout=60).stdout

    def test_link_extraction_and_full_report_match_python(self):
        self.vault.mkdir(parents=True)
        v = core.Vault(self.vault, self.home / "state", self.home / "backups")
        samples = ("![[Missing|image]] [[#Topic]] [[Note 0#^block]] [[note 5#Gone]]",
                   "\ufeff```Code\r\n[[Hidden]]\r\n```\r\n[[Note 1]]`[[ignored]]`",
                   "~~~\n```\n[[hidden]]\n```\n~~~\n[[Café 🌱|alias]]\n[[#^link]]",
                   "[[a]]![[b]][[bad[[Good]] [[test#Header|text]] [[Last]]!",
                   "```unclosed\n[[Visible]]\n~~~\n[[Hidden]]\n~~~\n![[Next]]", "")
        paths = []
        for i, text in enumerate(samples * 32):
            path = Path(f"Note {i}.md")
            (v.root / path).write_bytes((text + "\n# Topic\nText ^block\n").encode())
            paths.append(path)
        expected = links.audit(v, full=True)
        config = {"native": True, "native_version": 2}
        with patch.object(recall, "NATIVE", BINARY), patch.object(recall, "brain_config", return_value=config):
            self.assertEqual(links._native_links(v.root, paths),
                             [[list(match) for match in links._links(core.read_text(v.root / p))] for p in paths])
            with patch.object(links, "_links", side_effect=AssertionError("unexpected Python fallback")):
                self.assertEqual(links.audit(v, full=True), expected)
            (v.root / paths[0]).write_bytes(b"\xff")
            self.assertIsNone(links._native_links(v.root, paths))
            with self.assertRaises(UnicodeDecodeError):
                links.audit(v, full=True)

    def test_every_score_matches_python(self):
        self.home.mkdir()
        files = {}
        for i, text in enumerate((
            "\ufeff# Topic\r\n[[Target#Note|alias]] [[Other]]\r\n[[Target|twice]]",
            "   ~~~~lang\n# ignored\n~~~\n# still ignored\n~~~~\t\n# visible\n",
            "```\n# ignored\n```not-closed\n# ignored\n```\n# visible",
            "# A\x0b# B\x1c# C\u2028# D\u2029# E\n[[a]] [[b]]\n[[open|x]",
            "aaaaa [[hidden]] [[broken[[target]] İ Kelvin 🌱",
            "",
        ) * 11):
            name = f"Topic {i} – café.md"
            files[name] = self.home / name
            files[name].write_bytes(text.encode())
        queries = [["topic"], ["target", "note", "alias"], ["ignored"], ["visible"], ["aa", "aa"],
                   ["a b", "kelvin"], ["# b", "# d", "# e"], ["a\n# b"], ["broken[[target"]]
        expected = [[recall.score_note(p.stem, recall.read_text(p), q) for q in queries] for p in files.values()]
        with patch.object(recall, "NATIVE", BINARY), patch.object(recall, "brain_config", return_value={"native": True}):
            self.assertEqual(recall._native_scores(files, queries), expected)
            with patch.object(recall, "_fields", side_effect=AssertionError("unexpected Python fallback")):
                actual, _ = recall._rank_files(files, queries)
        corpus = [(p.stem, rel, recall.read_text(p)) for rel, p in files.items()]
        self.assertEqual(actual, [recall.rank_notes(corpus, q) for q in queries])

    def test_installed_guard_and_rollback(self):
        self.setup_command("--native", str(BINARY))
        self.assertNotIn(b"WRITE ", self.setup_command())
        settings = self.home / ".claude/settings.json"

        def guard():
            hook = json.loads(settings.read_bytes())["hooks"]["PreToolUse"][0]["hooks"][0]
            return [hook["command"], *hook["args"]]

        def invoke(command, **tool):
            raw = json.dumps({"tool_name": "Edit", "tool_input": tool, "cwd": str(self.home)})
            result = subprocess.run(command, input=raw.encode(), capture_output=True, env=self.env, timeout=15)
            return result.returncode, result.stdout, result.stderr

        native = guard()
        python = [sys.executable, str(self.home / ".claude/hooks/vault/agent-hook.py"), "claude", "PreToolUse"]
        self.assertEqual(Path(native[0]), self.auto / recall.NATIVE_NAME)
        code = self.home / "example & file.py"
        code.write_bytes(b"")
        note = str(self.vault / "Decisions.md")
        probe = self.home / "probe.py"
        probe.write_bytes(b"raise SystemExit(2)")
        self.assertEqual(invoke([*native[:-1], str(probe)], file_path=str(code)), (0, b"", b""))
        cases = [{"file_path": note + suffix} for suffix in ("", ".", " ", "::$DATA")]
        cases += [{"file_path": str(self.vault / ".obsidian/community-plugins.json")},
                  {"file_path": str(code), "edits": [{"file_path": note}]},
                  {"file_path": str(code), "notebook_path": note}]
        alias = self.home / "alias.py"
        try:
            alias.symlink_to(note)
        except OSError:
            pass  # Windows can require Developer Mode for symlinks.
        else:
            cases.append({"file_path": str(alias)})
        for tool in cases:
            expected = invoke(python, **tool)
            self.assertEqual(expected[0], 2, tool)
            self.assertEqual(invoke(native, **tool), expected)
        self.assertEqual(invoke([*native[:-1], str(probe)], file_path=str(self.home / "new.py"))[0], 2)
        self.env["BRAIN_AUTOMATION_DIR"] = str(self.auto)
        self.assertEqual(invoke([*native[:-1], str(probe)], file_path=str(code))[0], 2)
        del self.env["BRAIN_AUTOMATION_DIR"]
        self.assertEqual(recall.recent_hook_errors(self.auto), 0)
        self.assertEqual(invoke([*native[:-1], str(self.home / "missing.py")], file_path=note), (0, b"", b""))
        self.assertEqual(recall.recent_hook_errors(self.auto), 1)
        self.setup_command("--no-native", "--replace-workflow")
        self.assertEqual(guard(), python)
        self.assertNotIn("native", json.loads((self.home / ".agent-brain/config.json").read_bytes()))

    def test_installed_post_hooks_use_python_locks_and_checkpoint_evidence(self):
        self.setup_command("--native", str(BINARY), client="both")
        self.assertNotIn(b"WRITE ", self.setup_command(client="both"))
        v = core.Vault(self.vault, self.auto / "state-v2", self.home / "backups")
        code = self.home / "src" / "café & example.py"
        code.parent.mkdir()
        code.write_bytes(b"")
        note = self.vault / "incomplete.md"
        note.write_bytes(b"# No frontmatter")
        probe = self.home / "probe.py"
        probe.write_bytes(b"import sys\nsys.stdin.buffer.read()\nraise SystemExit(2)")
        helper = self.auto / recall.NATIVE_NAME

        def installed(agent):
            settings = self.home / (".claude/settings.json" if agent == "claude" else ".codex/hooks.json")
            hook = json.loads(settings.read_bytes())["hooks"]["PostToolUse"][0]["hooks"][0]
            line = hook["command"]
            if agent == "claude":
                return [line, *hook["args"]]
            return f'cmd.exe /C "{line}"' if os.name == "nt" else ["/bin/sh", "-lc", line]

        def invoke(command, payload):
            return subprocess.run(command, input=json.dumps(payload).encode(), capture_output=True,
                                  env=self.env, cwd=self.home, timeout=20)

        def event(agent, path):
            payload = {"session_id": "s-1", "cwd": str(self.home)}
            if agent == "claude":
                return dict(payload, tool_name="Edit", tool_input={"file_path": str(path)})
            name = path.relative_to(self.home).as_posix()
            command = f"*** Begin Patch\n*** Update File: {name}\n@@\n-a\n+b\n*** End Patch"
            return dict(payload, tool_name="apply_patch", tool_input={"command": command})

        for agent in ("claude", "codex"):
            command = installed(agent)
            self.assertIn("post-v1", str(command))
            payload = event(agent, code)
            key = gate._key(agent, payload)[0]
            log = gate.turnlog_path(v, key)
            direct = [str(helper), "post-v1", agent, sys.executable, str(probe)]
            self.assertEqual(invoke(direct, payload).returncode, 0)
            lock = v.state / "locks" / (core.sha(str(log.resolve()).encode()) + ".lock")
            self.assertTrue(lock.is_file())
            with core.file_lock(lock):
                self.assertEqual(invoke(direct, payload).returncode, 2)
            posted = invoke(command, payload)
            self.assertEqual((posted.returncode, posted.stdout, posted.stderr), (0, b"", b""))
            rows = list(gate.turnlog_events_since(v, key, None))
            self.assertEqual([r["tool"] for r in rows], [payload["tool_name"]] * 2)
            args = SimpleNamespace(source=agent, session="s-1")
            self.assertEqual(vaultctl._turnlog_evidence(v, args), {"writes": [str(code)] * 2, "durable": 0})
            bad = invoke(command, event(agent, note))
            self.assertEqual(bad.returncode, 2)
            self.assertIn(b"Vault validation failed", bad.stderr)
            if agent == "claude":
                payload["tool_input"]["edits"] = [{"file_path": str(note)}]
            else:
                payload["tool_input"]["command"] = payload["tool_input"]["command"].replace(
                    "*** End Patch", "*** Move to: Documents/Brain/incomplete.md\n*** End Patch")
            self.assertEqual(invoke(direct, payload).returncode, 2)
        self.assertEqual(recall.recent_hook_errors(self.auto), 0)
        note.unlink()  # Setup validates every note, including this deliberately invalid fixture.
        self.setup_command("--no-native", "--replace-workflow", client="both")
        for agent in ("claude", "codex"):
            self.assertNotIn("post-v1", str(installed(agent)))
        self.assertNotIn("native_version", json.loads((self.home / ".agent-brain/config.json").read_bytes()))
