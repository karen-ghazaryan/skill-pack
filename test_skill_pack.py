from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


installer = runpy.run_path(str(Path(__file__).with_name("skill-pack")))
promote = installer["promote"]
recover = installer["recover"]
project_lock = installer["project_lock"]


class ScannerResultTest(unittest.TestCase):
    def test_safe_is_accepted_only_for_a_clean_result(self):
        path = Path("/tmp/review-since").resolve()
        row = {
            "skill_name": "review-since",
            "skill_path": str(path),
            "max_severity": "SAFE",
            "findings": [],
            "findings_count": 0,
            "analyzers_used": ["static_analyzer"],
            "scan_metadata": {"rule_contract": {"status": "passed"}},
        }
        report = {"results": [row], "summary": {"total_skills_scanned": 1}}
        self.assertEqual(installer["classify"](report, {path}), {"review-since": ("NONE", path)})
        row.update(findings=[{"severity": "LOW"}], findings_count=1)
        with self.assertRaisesRegex(ValueError, "Unexpected or incomplete scanner result"):
            installer["classify"](report, {path})


class InstallTransactionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.project = root / "project"
        self.project.mkdir()
        self.skills = self.project / ".agents/skills"
        existing = self.skills / "existing"
        existing.mkdir(parents=True)
        (existing / "SKILL.md").write_text("keep")
        self.lock_path = self.project / "skills-lock.json"
        self.write_lock("existing")
        self.lock_path.chmod(0o640)
        self.source = root / "source"
        skill = self.source / "example"
        skill.mkdir(parents=True)
        script = skill / "tool.sh"
        script.write_text("#!/bin/sh\n")
        script.chmod(0o755)
        (skill / "assets").mkdir()
        (skill / "assets/template.txt").write_text("fixture template")
        self.snapshots = {"example": installer["tree"](skill)}
        self.transaction = self.project / installer["TRANSACTION"]

    def write_lock(self, *names):
        self.lock_path.write_text(json.dumps({"version": 2, "skills": {name: {} for name in names}}))

    def install(self):
        promote(self.project, self.source, {"example": {}}, self.snapshots)

    def assert_install(self):
        self.assertEqual(set(json.loads(self.lock_path.read_text())["skills"]), {"existing", "example"})
        self.assertEqual(self.lock_path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(installer["tree"](self.skills / "example"), self.snapshots["example"])
        self.assertEqual((self.skills / "existing/SKILL.md").read_text(), "keep")
        self.assertFalse(list(self.project.glob(".skill-pack-*")))

    def interrupt_install(self, *, after_commit):
        replace = Path.replace

        def interrupt(path, target):
            if after_commit:
                replace(path, target)
            os._exit(91)

        pid = os.fork()
        if pid == 0:
            with patch.object(Path, "replace", interrupt):
                self.install()
            os._exit(92)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFEXITED(status))
        self.assertEqual(os.WEXITSTATUS(status), 91)
        self.assertTrue(self.transaction.is_dir())

    def test_detected_external_lockfile_edit_survives_rollback(self):
        rename = Path.rename

        def edit_lock_after_copy(path, dest):
            result = rename(path, dest)
            if dest == self.skills / "example":
                self.write_lock("existing", "concurrent")
            return result

        with patch.object(Path, "rename", edit_lock_after_copy):
            with self.assertRaisesRegex(ValueError, "lockfile changed during install"):
                self.install()
        self.assertEqual(set(json.loads(self.lock_path.read_text())["skills"]), {"existing", "concurrent"})
        self.assertFalse((self.skills / "example").exists())
        self.assertFalse(list(self.project.glob(".skill-pack-*")))

    def test_failed_lockfile_replace_rolls_back(self):
        original = self.lock_path.read_bytes()
        with patch.object(Path, "replace", side_effect=PermissionError("lockfile replacement failed")):
            with self.assertRaisesRegex(PermissionError, "lockfile replacement failed"):
                self.install()
        self.assertEqual(self.lock_path.read_bytes(), original)
        self.assertFalse((self.skills / "example").exists())
        self.assertFalse(list(self.project.glob(".skill-pack-*")))

    def test_interruption_before_lock_replace_allows_retry(self):
        self.interrupt_install(after_commit=False)
        self.assertEqual(set(json.loads(self.lock_path.read_text())["skills"]), {"existing"})
        self.install()
        self.assert_install()

    def test_interruption_after_lock_replace_preserves_committed_install(self):
        self.interrupt_install(after_commit=True)
        with project_lock(self.project):
            recover(self.project)
        self.assert_install()

    def test_recovery_preserves_edited_skill(self):
        self.interrupt_install(after_commit=False)
        added = self.skills / "example/notes.txt"
        added.write_text("keep my edits")
        with self.assertRaisesRegex(ValueError, "Interrupted install found changes"):
            self.install()
        self.assertEqual(added.read_text(), "keep my edits")
        self.assertTrue(self.transaction.is_dir())

    def test_recovery_preserves_unexpected_transaction_file(self):
        self.interrupt_install(after_commit=True)
        note = self.transaction / "notes.txt"
        note.write_text("keep my notes")
        with self.assertRaisesRegex(ValueError, "unexpected files"):
            self.install()
        self.assertEqual(note.read_text(), "keep my notes")
        self.assertTrue((self.skills / "example/tool.sh").is_file())

    def test_recovery_requires_proof_that_lockfile_was_committed(self):
        self.interrupt_install(after_commit=False)
        (self.transaction / "skills-lock.json").unlink()
        with self.assertRaisesRegex(ValueError, "Cannot verify the interrupted install's lockfile"):
            self.install()
        self.assertTrue((self.transaction / "journal.json").is_file())
        self.assertTrue((self.skills / "example/tool.sh").is_file())

    def test_recovery_preserves_edits_in_a_staged_copy(self):
        self.interrupt_install(after_commit=False)
        (self.skills / "example").rename(self.transaction / "example")
        note = self.transaction / "example/notes.txt"
        note.write_text("keep my notes")
        with self.assertRaisesRegex(ValueError, "Interrupted install found changes"):
            self.install()
        self.assertEqual(note.read_text(), "keep my notes")

    def test_recovery_preserves_file_added_during_validation(self):
        self.interrupt_install(after_commit=False)
        staged = self.transaction / "example"
        (self.skills / "example").rename(staged)
        record = installer["skill_record"]

        def add_note(path, contents):
            result = record(path, contents)
            if path == staged:
                (self.transaction / "notes.txt").write_text("added during validation")
            return result

        with patch.dict(recover.__globals__, skill_record=add_note):
            with self.assertRaisesRegex(ValueError, "Recovery kept remaining files"):
                self.install()
        notes, = self.project.glob(".skill-pack-cleanup-*/finished/notes.txt")
        self.assertEqual(notes.read_text(), "added during validation")
        self.assertTrue((notes.parent / "journal.json").is_file())

    def test_cleanup_preserves_file_added_inside_verified_skill(self):
        self.interrupt_install(after_commit=False)
        unlink = os.unlink

        def add_note(name, *, dir_fd=None):
            if name == "template.txt":
                with os.fdopen(os.open("notes.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                                       0o600, dir_fd=dir_fd), "w") as note:
                    note.write("added during cleanup")
            unlink(name, dir_fd=dir_fd)

        with patch.object(os, "unlink", add_note):
            with self.assertRaisesRegex(ValueError, "Recovery kept remaining files"):
                self.install()
        notes, = self.project.glob(".skill-pack-cleanup-*/finished/example/assets/notes.txt")
        self.assertEqual(notes.read_text(), "added during cleanup")

    def test_install_without_approval_leaves_interrupted_transaction_intact(self):
        self.interrupt_install(after_commit=False)
        staged_lock = self.transaction / "skills-lock.json"
        before = staged_lock.read_bytes()
        main = installer["main"]

        def review_fixture(argv, cwd, env, **options):
            if argv[:2] == ["git", "clone"]:
                shutil.copytree(self.source, Path(argv[-1]) / "skills")
                (Path(argv[-1]) / "skills/example/SKILL.md").write_text("fixture")
            elif argv[:2] == ["git", "rev-parse"]:
                return subprocess.CompletedProcess(argv, 0, stdout="a" * 40 + "\n")
            else:
                json.dump({}, options["stdout"])

        def classify_fixture(report, paths):
            return {"example": ("NONE", next(iter(paths)))}

        for is_terminal, extra_args in ((True, []), (False, []), (True, ["--scan-only"])):
            with self.subTest(terminal=is_terminal, args=extra_args):
                stdin = io.StringIO("\n")
                argv = ["skill-pack", "fixture/pack", "--skill", "example", *extra_args]
                with patch.object(stdin, "isatty", return_value=is_terminal), patch.object(sys, "stdin", stdin), \
                        patch.object(sys, "argv", argv), patch.object(Path, "cwd", return_value=self.project), \
                        patch.object(shutil, "which", return_value="uv"), \
                        patch.object(tempfile, "tempdir", str(self.project.parent)), redirect_stdout(io.StringIO()), \
                        patch.dict(main.__globals__, run=review_fixture, classify=classify_fixture):
                    main()
                self.assertEqual(staged_lock.read_bytes(), before)
                self.assertTrue((self.skills / "example/tool.sh").is_file())
                self.assertEqual(set(json.loads(self.lock_path.read_text())["skills"]), {"existing"})

    def test_two_installers_cannot_promote_to_same_project(self):
        with project_lock(self.project), self.assertRaisesRegex(ValueError, "Another install is in progress"):
            self.install()
        self.install()
        self.assert_install()


if __name__ == "__main__":
    unittest.main()
