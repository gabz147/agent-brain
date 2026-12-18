"""Only disposable vaults: exercise the same manifests and CLI as a real writer."""
import contextlib
import datetime as dt
import errno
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
            "invalid-completed": {"completed_at": 123}, "blank-signer": {"signer": ""}, "blank-reason": {"reason": "  "},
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

    def test_invalid_escaped_unicode_never_qualifies_as_a_backup(self):
        for field in ("signer", "reason", "error"):
            self.write(field)
            self.change(field, **{field: "damaged \ud800 metadata"})
        self.write("path")
        item = self.change("path")["files"][0]
        self.change("path", files=[dict(item, path="damaged\udc80.md")])
        self.write("z")
        self.change("z", reason="valid non-BMP \U0001f331")
        before = self.files()
        report = self.cli("snapshots", "--prune", "--apply")
        self.assertEqual({row["id"] for row in report["unverified"]}, {"signer", "reason", "error", "path"})
        self.assertEqual(report["removed"], 0)
        self.assertEqual(self.files(), before)

    def test_a_keeper_damaged_after_inventory_cannot_displace_the_last_good_copy(self):
        old = self.write("a", "one.md")
        latest = self.write("b", "one.md")
        unrelated = self.write("c", "other.md")
        self.write("d", "other.md")
        scan = hygiene.snapshot_rows

        def damage_keeper(vault):
            rows = scan(vault)
            (latest / "0.after").write_bytes(b"damaged")
            return rows

        with patch.object(hygiene, "snapshot_rows", damage_keeper):
            result = hygiene.snapshots(self.vault, prune=True, apply=True)
        self.assertTrue(old.is_dir())
        self.assertFalse(unrelated.exists())
        self.assertEqual((result["outcome"], result["removed"]), ("needs_review", 1))
        self.assertEqual(result["changed_protected"], ["b"])
        self.assertEqual(result["failed"][0]["id"], "a")

    def test_retention_starts_at_completion_not_preparation(self):
        self.write("a")
        self.change("a", completed_at=(core.now() - dt.timedelta(days=2)).isoformat())
        self.write("b", when=(core.now() - dt.timedelta(days=1)).isoformat())
        self.assertEqual(hygiene.snapshots(self.vault, prune=True, keep_days=30)["removable"], 0)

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

    @unittest.skipUnless(os.name == "posix", "Requires byte-oriented filename support")
    def test_unknown_filename_bytes_cannot_break_the_cleanup_receipt(self):
        self.write("a")
        self.write("b")
        unknown = os.fsencode(self.backups) + b"/legacy-\xff"
        try:
            os.mkdir(unknown)
        except OSError as exc:
            if exc.errno != errno.EILSEQ:
                raise
            self.skipTest("Filesystem requires well-formed Unicode filenames")
        report = self.cli("snapshots", "--prune", "--apply")
        self.assertEqual((report["removed"], report["remaining"]), (1, 2))
        self.assertTrue(os.path.isdir(unknown))
        self.assertTrue(report["unverified"][0]["id"].startswith("legacy-"))

    def test_multibyte_character_across_checksum_blocks_is_valid(self):
        path = self.vault.root / "note.md"
        original = b"a" * (128 * 1024 - 1) + "€".encode("utf-8")
        path.write_bytes(original)
        self.write("edit")
        result = self.vault.restore_points("note.md")
        self.assertEqual(result["unavailable"], [])
        self.assertEqual(result["versions"][0]["sha256"], core.sha(original))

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


class RecoveryTests(SnapshotFixture):
    def prepare_crash(self, stop_at="two.md"):
        """Bypass normal exception handling, as if the process disappeared mid-commit."""
        operations = [{"path": note, "expected_sha256": self.vault.inspect(note)["sha256"],
                       "content": HEADER + "new " + note} for note in ("one.md", "two.md")]
        write = core.atomic_bytes

        def stop(path, data):
            if path == self.vault.root / stop_at:
                raise KeyboardInterrupt
            return write(path, data)

        with patch.object(core, "atomic_bytes", stop), self.assertRaises(KeyboardInterrupt):
            self.vault.commit(operations, "astra", "edit", "crash")
        self.assertEqual(self.vault.unfinished()[0]["status"], "prepared")
        return self.backups / "crash"

    def test_crash_then_external_edit_cannot_abandon_or_replace_a_snapshot(self):
        transaction = self.prepare_crash()
        first = self.vault.root / "one.md"
        second = self.vault.root / "two.md"
        applied = first.read_bytes()
        first.write_bytes(b"later edit")
        with self.assertRaises(core.Conflict):
            self.vault.resume("crash")
        self.assertEqual(self.vault.unfinished()[0]["status"], "interrupted")
        with self.assertRaises(core.Conflict):
            self.vault.commit([{"path": "other.md", "content": HEADER + "unrelated"}], "astra", "edit", "crash")
        self.assertEqual(first.read_bytes(), b"later edit")
        self.assertFalse(second.exists())
        self.assertFalse((self.vault.root / "other.md").exists())
        self.assertEqual((transaction / "0.after").read_bytes(), applied)
        self.assertEqual(hygiene.snapshots(self.vault, prune=True, apply=True)["unfinished"], ["crash"])
        first.write_bytes(applied)  # simulate the user reconciling that note
        self.assertEqual(self.cli("resume", "crash")["status"], "committed")
        self.assertEqual(second.read_bytes(), (transaction / "1.after").read_bytes())
        self.assertEqual(self.vault.unfinished(), [])

    def test_late_resume_is_the_newest_recovery_point(self):
        self.write("initial", "one.md", "two.md", when="2017-01-01T00:00:00Z")
        notes = {n: (self.vault.root / n).read_bytes() for n in ("one.md", "two.md")}
        transaction = self.prepare_crash("one.md")
        self.change("crash", time="2018-01-01T00:00:00Z")
        self.write("intervening", *notes, when="2020-01-01T00:00:00Z")
        for name, before in notes.items():
            (self.vault.root / name).write_bytes(before)
        self.vault.resume("crash")
        self.assertEqual(self.vault.restore_points("one.md")["versions"][0]["transaction_id"], "crash")
        hygiene.snapshots(self.vault, prune=True, apply=True)
        self.assertTrue(transaction.is_dir())
        self.assertEqual((transaction / "0.after").read_bytes(), (self.vault.root / "one.md").read_bytes())

    def test_late_error_after_replace_is_not_proof_that_nothing_was_written(self):
        note = self.vault.root / "one.md"
        write = core.atomic_bytes

        def late_error(path, data):
            write(path, data)
            if path == note:
                path.write_bytes(b"changed again")
                raise OSError("verification failed")

        with patch.object(core, "atomic_bytes", late_error), self.assertRaises(core.VaultError):
            self.vault.commit([{"path": "one.md", "content": HEADER + "prepared"}], "astra", "edit", "late")
        self.assertEqual(self.vault.unfinished()[0]["status"], "interrupted")
        self.assertEqual(note.read_bytes(), b"changed again")

    def test_resume_checks_all_payloads_before_writing_any_note(self):
        transaction = self.prepare_crash("one.md")
        damaged = transaction / "1.after"
        saved = damaged.read_bytes()
        damaged.write_bytes(b"incomplete")
        with self.assertRaises(core.VaultError):
            self.vault.resume("crash")
        self.assertEqual(list(self.vault.root.iterdir()), [])
        report = hygiene.hygiene(self.vault, check_parity=False)
        issues = [i["problem"] for i in report["issues"] if i["path"] == "snapshots"]
        self.assertIn("hash mismatch", issues[0])
        self.assertNotIn("run vaultctl.py resume", issues[0])
        damaged.write_bytes(saved)
        # A crash can leave an unrelated temporary file. Resume doesn't need to remove it.
        leftover = transaction / "manifest.json.staging.tmp"
        leftover.write_bytes(b"leftover")
        self.assertEqual(self.vault.resume("crash")["status"], "committed")
        self.assertEqual(leftover.read_bytes(), b"leftover")

    def test_valid_recovery_includes_before_images_and_they_remain_restorable(self):
        self.write("before", "one.md", "two.md")
        original = (self.vault.root / "one.md").read_bytes()
        transaction = self.prepare_crash("one.md")
        (transaction / "0.before").write_bytes(b"corrupt")
        with self.assertRaises(core.VaultError):
            self.vault.resume("crash")
        self.assertEqual((self.vault.root / "one.md").read_bytes(), original)
        (transaction / "0.before").write_bytes(original)
        self.vault.resume("crash")
        current = self.vault.inspect("one.md")
        # The requested before-image is still usable after independent damage elsewhere.
        (transaction / "1.after").unlink()
        self.vault.restore("crash", "one.md", current["sha256"])
        self.assertEqual((self.vault.root / "one.md").read_bytes(), original)

    def test_preexisting_unowned_folder_is_not_reused_or_erased(self):
        collision = self.backups / "occupied"
        collision.mkdir(parents=True)
        (collision / "0.after").write_bytes(b"not ours")
        before = self.files()
        for content in ("bad note", HEADER + "valid note"):
            with self.assertRaises(core.VaultError):
                self.vault.commit([{"path": "one.md", "content": content}], "astra", "edit", "occupied")
            self.assertEqual(self.files(), before)
            self.assertFalse((self.vault.root / "one.md").exists())

    def test_abandoned_transaction_reuse_checks_identity_and_preserves_original(self):
        directory = self.write("again")
        self.change("again", status="abandoned")
        before = self.files()
        operation = [{"path": "other.md", "content": HEADER + "valid note"}]
        with self.assertRaises(core.VaultError):
            self.vault.commit(operation, "astra", "different", "again")
        self.assertEqual(self.files(), before)
        with self.assertRaises(core.VaultError):
            self.vault.commit([{"path": "other.md", "content": "invalid"}], "astra", "edit", "again")
        self.assertEqual(self.files(), before)
        self.assertEqual(self.vault.commit(operation, "astra", "edit", "again")["status"], "committed")
        self.assertTrue(directory.is_dir())
        archived, = self.backups.glob(".abandoned-*")
        for rel, data in before.items():
            self.assertEqual((archived / rel.name).read_bytes(), data)

    def test_foreign_and_malformed_manifests_cannot_be_resumed_or_replaced(self):
        self.write("foreign")
        self.change("foreign", root=str(self.base / "Other"))
        with self.assertRaises(core.VaultError):
            self.vault.resume("foreign")
        self.change("foreign", status="abandoned")
        before = self.files()
        with self.assertRaises(core.VaultError):
            self.vault.commit([{"path": "other.md", "content": HEADER + "other"}], "astra", "edit", "foreign")
        self.assertEqual(self.files(), before)
        self.write("invalid").joinpath("manifest.json").write_text("[]", encoding="utf-8")
        self.assertEqual(self.vault.unfinished(), [])
        with self.assertRaises(core.VaultError):
            self.vault.resume("invalid")

    def test_fresh_commit_verifies_saved_bytes_before_replacing_a_note(self):
        self.write("before")
        original = (self.vault.root / "note.md").read_bytes()
        write = core.atomic_bytes

        def corrupt_snapshot(path, data):
            write(path, b"truncated" if path.name == "0.before" else data)

        with patch.object(core, "atomic_bytes", corrupt_snapshot), self.assertRaises(core.VaultError):
            self.write("after")
        self.assertEqual((self.vault.root / "note.md").read_bytes(), original)
        self.assertFalse((self.backups / "after").exists())

    def test_failed_republication_returns_the_old_attempt_to_its_original_name(self):
        existing = self.write("replace")
        self.change("replace", status="abandoned")
        before = self.files()
        rename = Path.rename

        def fail_stage(path, destination):
            if path.name == "snapshot" and destination == existing:
                raise PermissionError("busy")
            return rename(path, destination)

        with patch.object(Path, "rename", fail_stage), self.assertRaises(PermissionError):
            self.vault.commit([{"path": "other.md", "content": HEADER + "replacement"}], "astra", "edit", "replace")
        self.assertEqual(self.files(), before)
        self.assertFalse((self.vault.root / "other.md").exists())

    def test_failed_status_update_is_resumable_without_duplicate_appends(self):
        self.write("initial")
        saved = core.atomic_json

        def fail_finalization(path, data):
            if data["status"] != "prepared":
                raise OSError("disk full")
            saved(path, data)

        operation = {"path": "note.md", "expected_sha256": self.vault.inspect("note.md")["sha256"], "append": "APPEND"}
        with patch.object(core, "atomic_json", fail_finalization), self.assertRaisesRegex(core.VaultError, "resume final"):
            self.vault.commit([operation], "astra", "edit", "final")
        self.assertEqual(self.vault.unfinished()[0]["status"], "prepared")
        self.assertEqual(self.cli("resume", "final")["status"], "committed")
        self.assertEqual(self.vault.inspect("note.md")["text"].count("APPEND"), 1)
        self.assertEqual(self.vault.unfinished(), [])

    def test_malformed_local_pending_record_triggers_review_instead_of_a_false_clean_report(self):
        self.prepare_crash("one.md")
        self.change("crash", files=[None])
        report = hygiene.hygiene(self.vault, check_parity=False)
        snapshot_issues = [issue["problem"] for issue in report["issues"] if issue["path"] == "snapshots"]
        self.assertEqual(len(snapshot_issues), 1)
        self.assertIn("review saved files", snapshot_issues[0])
        self.assertNotIn("run vaultctl.py resume", snapshot_issues[0])
        with self.assertRaises(core.VaultError):
            self.vault.resume("crash")
        self.assertFalse((self.vault.root / "one.md").exists())

    def test_resume_refuses_unencodable_manifest_before_writing_notes(self):
        self.prepare_crash("one.md")
        self.change("crash", reason="broken \ud800 metadata")
        with self.assertRaises(core.VaultError):
            self.vault.resume("crash")
        self.assertIn("problem", self.vault.unfinished()[0])
        self.assertFalse((self.vault.root / "one.md").exists())
        self.assertFalse((self.vault.root / "two.md").exists())

    def test_resume_will_not_follow_a_redirected_target(self):
        self.prepare_crash("one.md")
        redirected = self.vault.root / "elsewhere.md"
        try:
            (self.vault.root / "one.md").symlink_to(redirected)
        except OSError as exc:
            self.skipTest(f"Cannot create links on this filesystem: {exc}")
        with self.assertRaises(core.Conflict):
            self.vault.resume("crash")
        self.assertFalse(redirected.exists())
        self.assertFalse((self.vault.root / "two.md").exists())


class RestoreLookupTests(SnapshotFixture):
    def test_lookup_shows_only_the_requested_before_images_and_no_note_content(self):
        target = "Project/Some note.md"
        self.write("a", target, "private.md")
        self.write("b", target, "private.md")
        self.write("c", target)
        self.write("foreign", target)
        self.change("foreign", root=str(self.base / "Different"))
        (self.backups / "b" / "1.after").unlink()  # unrelated damage
        before = self.files()
        report = self.cli("snapshots", "--note", target)
        self.assertEqual(report["path"], target)
        self.assertEqual(report["current_sha256"], self.vault.inspect(target)["sha256"])
        versions = report["versions"]
        self.assertEqual([(v["transaction_id"], v["image"]) for v in versions], [("c", "before"), ("b", "before")])
        self.assertEqual(versions[1]["sha256"], core.sha((self.backups / "b" / "0.before").read_bytes()))
        self.assertNotIn("private.md", json.dumps(report))
        self.assertNotIn("updated_by", json.dumps(report))
        self.assertEqual(before, self.files())
        self.assertFalse(self.journal.exists())

    def test_lookup_creates_no_state_or_backup_folders_and_never_applies_cleanup(self):
        result = self.cli("snapshots", "--note", "absent.md")
        self.assertIsNone(result["current_sha256"])
        self.assertEqual(result["versions"], [])
        for extra in (["--prune"], ["--prune", "--apply"], ["--apply"], ["--keep-days", "1"]):
            self.cli("snapshots", "--note", "absent.md", *extra, status=1)
        self.assertFalse(self.vault.state.exists())
        self.assertFalse(self.backups.exists())

    def test_recover_deleted_note_from_its_only_committed_copy(self):
        self.write("create")
        path = self.vault.root / "note.md"
        original = path.read_bytes()
        path.unlink()
        result = self.cli("snapshots", "--note", "note.md")
        self.assertIsNone(result["current_sha256"])
        version, = result["versions"]
        self.assertEqual((version["transaction_id"], version["image"], version["sha256"], version["bytes"]),
                         ("create", "after", core.sha(original), len(original)))
        self.cli("restore", "create", "note.md", "--expect-missing", status=1)
        self.assertFalse(path.exists())  # no implicit switch from before to after
        args = ["restore", "create", "note.md", "--image", "after", "--expect-missing"]
        restored = self.cli(*args)
        self.assertEqual(restored["status"], "committed")
        self.assertEqual(path.read_bytes(), original)
        self.cli(*args, status=1)
        self.cli("restore", "create", "note.md", "--image", "after", "--expected-sha256", core.sha(original), status=1)
        self.assertEqual(path.read_bytes(), original)

    def test_recovery_over_unreadable_bytes_saves_them_but_never_offers_them_as_text(self):
        self.write("initial")
        note = self.vault.root / "note.md"
        original = note.read_bytes()
        self.write("edited")
        damaged = b"truncated UTF-8: \xe2\x82"
        note.write_bytes(damaged)
        report = self.cli("snapshots", "--note", "note.md")
        self.assertEqual(report["current_sha256"], core.sha(damaged))
        result = self.cli("restore", "edited", "note.md", "--expected-sha256", report["current_sha256"])
        self.assertEqual(note.read_bytes(), original)
        saved = self.backups / result["transaction_id"] / "0.before"
        self.assertEqual(saved.read_bytes(), damaged)
        lookup = self.vault.restore_points("note.md")
        self.assertEqual(lookup["unavailable"][0]["transaction_id"], result["transaction_id"])
        self.assertIn("UTF-8", lookup["unavailable"][0]["reason"])
        hygiene.snapshots(self.vault, prune=True, apply=True)
        self.assertEqual(saved.read_bytes(), damaged)
        self.assertTrue((self.backups / "edited" / "0.before").is_file())

    def test_missing_target_can_restore_exact_previous_bytes(self):
        path = self.vault.root / "note.md"
        prior = ("\ufeff" + HEADER.replace("\n", "\r\n") + "original\r\n").encode("utf-8")
        path.write_bytes(prior)
        self.write("edited")
        path.unlink()
        images = self.cli("snapshots", "--note", "note.md")["versions"]
        self.assertEqual([v["image"] for v in images], ["after", "before"])
        self.cli("restore", "edited", "note.md", "--expect-missing")
        self.assertEqual(path.read_bytes(), prior)

    def test_missing_recovery_excludes_unfinished_or_damaged_images(self):
        self.write("broken")
        self.write("partial")
        self.change("partial", status="interrupted")
        (self.backups / "broken" / "0.after").write_bytes(b"incomplete")
        path = self.vault.root / "note.md"
        path.unlink()
        result = self.cli("snapshots", "--note", "note.md")
        self.assertEqual(result["versions"], [])
        self.assertEqual(result["unavailable"][0]["transaction_id"], "broken")
        for txid in ("partial", "broken"):
            self.cli("restore", txid, "note.md", "--image", "after", "--expect-missing", status=1)
        self.assertFalse(path.exists())

    def test_missing_recovery_refuses_a_file_created_after_the_final_hash_check(self):
        self.write("create")
        path = self.vault.root / "note.md"
        path.unlink()
        write = core.atomic_bytes

        def racing_editor(target, data, **kwargs):
            if target == path:
                path.write_bytes(b"new work from another editor")
            return write(target, data, **kwargs)

        with patch.object(core, "atomic_bytes", racing_editor), self.assertRaises(core.Conflict):
            self.vault.restore("create", "note.md", None, image="after")
        self.assertEqual(path.read_bytes(), b"new work from another editor")
        self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_recovery_guard_is_required_and_mutually_exclusive(self):
        self.write("create")
        args = [sys.executable, str(core.HERE / "vaultctl.py"), "--vault", str(self.vault.root),
                "--state", str(self.vault.state), "--backups", str(self.backups), "restore", "create", "note.md"]
        for extra in ([], ["--expect-missing", "--expected-sha256", self.vault.inspect("note.md")["sha256"]]):
            result = subprocess.run(args + extra, capture_output=True, text=True, encoding="utf-8", timeout=15)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("--expect-missing", result.stderr)

    def test_recovery_of_an_interrupted_missing_restore_cannot_clobber_a_racing_editor(self):
        self.write("create")
        path = self.vault.root / "note.md"
        path.unlink()
        write = core.atomic_bytes

        def stop(target, data, **kwargs):
            if target == path:
                raise KeyboardInterrupt
            write(target, data, **kwargs)

        with patch.object(core, "atomic_bytes", stop), self.assertRaises(KeyboardInterrupt):
            self.vault.restore("create", "note.md", None, image="after")
        pending, = self.vault.unfinished()
        self.assertFalse(path.exists())

        def create_late(target, data, **kwargs):
            if target == path:
                path.write_bytes(b"external edit")
            write(target, data, **kwargs)

        with patch.object(core, "atomic_bytes", create_late), self.assertRaises(core.Conflict):
            self.vault.resume(pending["transaction_id"])
        self.assertEqual(path.read_bytes(), b"external edit")

    def test_missing_recovery_never_replaces_a_note_that_appeared_since_lookup(self):
        self.write("create")
        path = self.vault.root / "note.md"
        path.unlink()
        self.assertIsNone(self.cli("snapshots", "--note", "note.md")["current_sha256"])
        path.write_bytes(b"new work")
        before = self.files()
        self.cli("restore", "create", "note.md", "--image", "after", "--expect-missing", status=1)
        self.assertEqual(path.read_bytes(), b"new work")
        self.assertEqual(self.files(), before)


if __name__ == "__main__":
    unittest.main()
