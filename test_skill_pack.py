import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch


installer = runpy.run_path(str(Path(__file__).with_name("skill-pack")))
promote = installer["promote"]
recover = installer["recover"]
project_lock = installer["project_lock"]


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

    def test_two_installers_cannot_promote_to_same_project(self):
        with project_lock(self.project), self.assertRaisesRegex(ValueError, "Another install is in progress"):
            self.install()
        self.install()
        self.assert_install()


if __name__ == "__main__":
    unittest.main()
