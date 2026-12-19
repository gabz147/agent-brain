"""Compare the optional release binary with the Python implementation, including real setup."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_bundle import clean_env
from test_vault import Fixture
import vault_recall as recall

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


@unittest.skipUnless(BINARY.is_file(), "build native/Cargo.toml in release mode for native integration tests")
class NativeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve() / "Example User"
        self.env = clean_env(self.home)
        self.vault = self.home / "Documents/Brain"
        self.auto = self.home / ".agent-brain/automation"

    def setup_command(self, *options):
        return subprocess.run([sys.executable, str(REPO / "install.py"), "--home", str(self.home),
                               "--client", "claude", "--apply", *options],
                              capture_output=True, check=True, env=self.env, timeout=60).stdout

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
