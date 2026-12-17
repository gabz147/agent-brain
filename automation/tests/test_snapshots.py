"""Only disposable vaults: exercise the same manifests and CLI as a real writer."""
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import vault_core as core
import vault_hygiene as hygiene

HEADER = "---\nstatus: active\nproject: personal\ntype: reference\nupdated_by: astra\nupdated: 2026-01-01\n---\n"
OLD = "2020-01-01T00:00:00+00:00"


class SnapshotFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="brain snapshots ")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.vault = core.Vault(self.base / "Vault", self.base / "State", self.base / "Backups")
        self.vault.root.mkdir()
        self.backups = self.vault.backups
        self.journal = self.vault.state / "outcomes.jsonl"

    def write(self, txid, *notes, when=OLD):
        operations = [{"path": note, "content": HEADER + txid, "expected_sha256": self.vault.inspect(note)["sha256"]}
                      for note in notes or ("note.md",)]
        self.vault.commit(operations, "astra", "edit", txid)
        self.change(txid, time=when, completed_at=when)
        return self.backups / txid

    def change(self, txid, **fields):
        path = self.backups / txid / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest.update(fields)
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return manifest

    def cli(self, *args, status=0):
        command = [sys.executable, str(core.HERE / "vaultctl.py"), "--vault", str(self.vault.root),
                   "--state", str(self.vault.state), "--backups", str(self.backups), *args]
        proc = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def files(self):
        return {p.relative_to(self.backups): p.read_bytes() for p in self.backups.rglob("*") if p.is_file()}


class PruneTests(SnapshotFixture):
    def test_unknown_folders_do_not_displace_the_only_local_copy(self):
        self.write("first")
        self.write("foreign")
        self.change("foreign", root=str(self.base / "Other"))
        for name, broken in (("bad", b"{"), ("null", b"null"), ("array", b"[]"), ("binary", b"\xff")):
            directory = self.backups / name
            directory.mkdir()
            path = directory / "manifest.json"
            path.write_bytes(broken)
            os.utime(path, (1_000_000, 1_000_000))
        orphan = self.backups / "orphan"
        orphan.mkdir()
        (orphan / "unrelated-data").write_bytes(b"keep me")
        os.utime(orphan / "unrelated-data", (1_000_000, 1_000_000))
        before = self.files()
        report = self.cli("snapshots", "--prune", "--apply")
        self.assertEqual(report["removable"], 0)
        self.assertEqual(report["removed"], 0)
        self.assertEqual(self.files(), before)
        self.assertEqual({item["id"] for item in report["unverified"]},
                         {"bad", "null", "array", "binary", "orphan", "foreign"})

    def test_unsupported_metadata_and_damaged_files_are_never_eligible(self):
        for name, fields in {
            "future-version": {"version": 3}, "different-id": {"transaction_id": "other"},
            "unknown-status": {"status": "obsolete"}, "bad-time": {"time": "yesterday"},
            "no-zone": {"time": "2020-01-01T00:00:00"}, "not-files": {"files": 42},
            "empty-files": {"files": []}, "missing-hashes": {"files": [{"path": "note.md"}]},
            "null-item": {"files": [None]}, "bad-status": {"status": []},
            "not-a-note": {"files": [{"path": ["bad"]}]},
            "invalid-completed": {"completed_at": 123},
        }.items():
            self.write(name)
            self.change(name, **fields)
        for name, status in (("partial", "interrupted"), ("pending", "prepared"), ("unused", "abandoned")):
            self.write(name)
            self.change(name, status=status)
        self.write("missing").joinpath("0.before").unlink()
        self.write("damaged").joinpath("0.after").write_bytes(b"bad")
        self.write("extra").joinpath("unrelated.md").write_text("keep this", encoding="utf-8")
        self.write("subdir").joinpath("more").mkdir()
        self.write("z-newest")
        before = self.files()
        report = hygiene.snapshots(self.vault, prune=True, apply=True)
        self.assertEqual(report["removable"], 0)
        self.assertEqual(report["unfinished"], ["partial", "pending"])
        self.assertEqual(self.files(), before)
        self.assertTrue((self.backups / "subdir" / "more").is_dir())

    def test_corrupt_later_copy_cannot_displace_a_valid_recovery_point(self):
        self.write("a")
        self.write("b")
        self.write("c").joinpath("0.before").write_bytes(b"bad")
        report = hygiene.snapshots(self.vault, prune=True, apply=True)
        self.assertEqual(report["removed"], 1)
        self.assertEqual(sorted(p.name for p in self.backups.iterdir()), ["b", "c"])
        current = self.vault.inspect("note.md")
        self.vault.restore("b", "note.md", current["sha256"])
        self.assertTrue(self.vault.inspect("note.md")["text"].endswith("a"))

    def test_recreated_note_keeps_its_last_actual_before_image(self):
        self.write("a")
        self.write("b")
        (self.vault.root / "note.md").unlink()
        self.write("c")
        report = hygiene.snapshots(self.vault, prune=True, apply=True)
        self.assertEqual(report["removed"], 1)
        self.assertEqual(sorted(p.name for p in self.backups.iterdir()), ["b", "c"])

    def test_prune_keeps_whole_multinote_transaction_and_preview_has_no_side_effects(self):
        self.write("a", "x.md")
        self.write("b", "x.md", "y.md")
        self.write("c", "x.md")
        before = self.files()
        preview = self.cli("snapshots", "--prune", "--keep-days", "1")
        self.assertEqual((preview["outcome"], preview["removable"]), ("preview", 1))
        self.assertEqual(self.files(), before)
        self.assertFalse(self.journal.exists())
        applied = self.cli("snapshots", "--prune", "--keep-days", "1", "--apply")
        self.assertEqual((applied["outcome"], applied["removed"], applied["remaining"]), ("pruned", 1, 2))
        self.assertEqual(self.files(), {p: b for p, b in before.items() if p.parts[0] != "a"})
        self.assertEqual(applied["removed_bytes"], sum(len(b) for p, b in before.items() if p.parts[0] == "a"))
        self.assertEqual(self.cli("snapshots", "--prune", "--apply")["removed"], 0)

    def test_plan_is_built_after_acquiring_the_writer_lock(self):
        self.write("a")
        self.write("b")
        real_lock = hygiene.file_lock

        @contextlib.contextmanager
        def wait_for_writer(path):
            self.assertEqual(path, self.vault.state / "locks" / "commits.lock")
            with real_lock(path):
                # While apply was waiting, the apparent newest copy became unusable.
                self.change("b", status="prepared")
                yield

        with patch.object(hygiene, "file_lock", wait_for_writer):
            result = hygiene.snapshots(self.vault, prune=True, apply=True)
        self.assertEqual(result["removable"], 0)
        self.assertEqual(sorted(p.name for p in self.backups.iterdir()), ["a", "b"])

    def test_failed_removal_is_reported_as_such_in_the_receipt_and_log(self):
        blocked = self.write("a")
        removed = self.write("b")
        self.write("c")
        expected_bytes = sum(p.stat().st_size for p in removed.iterdir())
        unlink = Path.unlink

        def deny_one(path, *args, **kwargs):
            if path.parent == blocked:
                raise PermissionError("busy")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", deny_one):
            report = hygiene.snapshots(self.vault, prune=True, apply=True)
        log = json.loads(self.journal.read_text(encoding="utf-8"))
        self.assertEqual((report["removable"], report["remaining"]), (2, 2))
        self.assertEqual(report["failed"][0]["id"], "a")
        for result in report, log:
            self.assertEqual(result["outcome"], "needs_review")
            self.assertEqual(result["removed"], 1)
            self.assertEqual(result["removed_bytes"], expected_bytes)
        self.assertTrue(blocked.exists())
        self.assertFalse(removed.exists())

    def test_exact_age_boundary_future_dates_and_invalid_cli_flags(self):
        self.write("a", when="2020-01-01T00:00:00Z")
        self.write("b", when="2020-01-02T03:00:00+03:00")
        self.write("c", when="2020-01-02T01:00:00+00:00")
        self.write("future", when="2031-01-01T00:00:00Z")
        with patch.object(hygiene, "now", return_value=dt.datetime(2020, 2, 1, tzinfo=dt.timezone.utc)):
            preview = hygiene.snapshots(self.vault, prune=True, keep_days=30)
        self.assertEqual(preview["removable"], 1)  # exactly 30 days stays
        self.assertEqual([item["id"] for item in preview["unverified"]], ["future"])
        self.cli("snapshots", "--prune", "--keep-days", "0", "--apply", status=1)
        self.cli("snapshots", "--apply", status=1)
        self.assertFalse(self.journal.exists())

    def test_ambiguous_or_unexpected_manifest_data_is_preserved(self):
        self.write("a-duplicate")
        path = self.backups / "a-duplicate" / "manifest.json"
        path.write_text('{"status":"prepared",' + path.read_text(encoding="utf-8")[1:], encoding="utf-8")
        self.write("b-extra")
        self.change("b-extra", newer_schema={"other_backup": True})
        self.write("c-files")
        item = self.change("c-files")["files"][0]
        self.change("c-files", files=[dict(item, path="../other.md")])
        self.write("d-file")
        item = self.change("d-file")["files"][0]
        self.change("d-file", files=[dict(item, after="0.before")])
        self.write("e-repeat", "note.md", "other.md")
        items = self.change("e-repeat")["files"]
        items[1]["path"] = items[0]["path"]
        self.change("e-repeat", files=items)
        self.write("z")
        report = hygiene.snapshots(self.vault, prune=True)
        self.assertEqual(report["removable"], 0)
        self.assertEqual(len(report["unverified"]), 5)

    def test_extra_file_after_scan_preserves_the_original_transaction(self):
        changed = self.write("a")
        self.write("b")
        original = hygiene.snapshot_rows
        before = self.files()

        def changed_after_scan(vault):
            rows = original(vault)
            (changed / "new.txt").write_bytes(b"other data")
            return rows

        with patch.object(hygiene, "snapshot_rows", changed_after_scan):
            applied = hygiene.snapshots(self.vault, prune=True, apply=True)
        self.assertEqual((applied["outcome"], applied["removed"]), ("needs_review", 0))
        self.assertEqual(self.files(), {**before, Path("a/new.txt"): b"other data"})

    def test_partial_removal_counts_only_bytes_actually_unlinked(self):
        self.write("a")
        target = self.write("b")
        self.write("c")
        # Keep the older copy out of this run.
        self.change("a", status="interrupted")
        removed_bytes = (target / "0.after").stat().st_size
        unlink = Path.unlink

        def fail_second(path, *args, **kwargs):
            if path == target / "0.before":
                raise PermissionError("busy")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_second):
            report = hygiene.snapshots(self.vault, prune=True, apply=True)
        self.assertEqual((report["outcome"], report["removed"], report["removed_bytes"]),
                         ("needs_review", 0, removed_bytes))
        self.assertTrue((target / "0.before").is_file())
        self.assertTrue((target / "manifest.json").is_file())
        self.assertEqual(hygiene.snapshots(self.vault, prune=True)["removable"], 0)

    def test_reporting_failure_does_not_hide_successful_deletion(self):
        self.write("a")
        self.write("b")
        with patch.object(hygiene, "append_jsonl", side_effect=OSError("journal full")):
            result = hygiene.snapshots(self.vault, prune=True, apply=True)
        self.assertEqual((result["outcome"], result["removed"], result["log_error"]),
                         ("needs_review", 1, "OSError"))
        self.assertFalse((self.backups / "a").exists())

    def test_linked_directory_or_member_is_kept_without_following_it(self):
        linked = self.write("a")
        outside = self.base / "external"
        outside.write_bytes((linked / "0.after").read_bytes())
        (linked / "0.after").unlink()
        try:
            (linked / "0.after").symlink_to(outside)
            (self.backups / "linked").symlink_to(self.base, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Cannot create links on this filesystem: {exc}")
        self.write("z")
        result = hygiene.snapshots(self.vault, prune=True, apply=True)
        self.assertEqual(result["removable"], 0)
        self.assertTrue((linked / "0.after").is_symlink())
        self.assertTrue((self.backups / "linked").is_symlink())
        self.assertTrue(outside.is_file())


if __name__ == "__main__":
    unittest.main()
