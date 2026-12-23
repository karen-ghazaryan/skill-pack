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


installer = runpy.run_path(str(Path(__file__).with_name("skill_pack.py")))
promote = installer["promote"]
recover = installer["recover"]
project_lock = installer["project_lock"]


def directory_link(path, target):
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(path), str(target)],
                       check=True, capture_output=True)
    else:
        path.symlink_to(target, target_is_directory=True)


class ScannerResultTest(unittest.TestCase):
    def test_safe_is_accepted_only_for_a_clean_result(self):
        path = (Path(tempfile.gettempdir()) / "review-since").resolve()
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


class VerifyCommandTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / "remote"
        self.repo.mkdir()
        self.project = root / "project"
        self.project.mkdir()
        self.skills = self.project / ".agents/skills"
        self.lock_path = self.project / "skills-lock.json"
        self.fetches = []
        source = self.repo / "skills/group/example"
        (source / "assets").mkdir(parents=True)
        (source / "SKILL.md").write_bytes(b"reviewed instructions\n")
        (source / "assets/template.txt").write_bytes(b"reviewed template\n")
        (source / "tool.sh").write_bytes(b"#!/bin/sh\n")
        (source / "tool.sh").chmod(0o755)
        second = self.repo / "skills/second"
        second.mkdir()
        (second / "SKILL.md").write_bytes(b"second skill\n")
        self.git("init", "-q")
        self.git("add", "skills")
        self.git("commit", "-qm", "Record the reviewed skills")
        self.pin = self.git("rev-parse", "HEAD").strip()
        shutil.copytree(source, self.skills / "example")
        shutil.copytree(second, self.skills / "second")
        self.entries = {
            name: {"source": "fixture/pack", "sourceType": "github", "commit": self.pin,
                   "skillPath": path, "installMode": "copy"}
            for name, path in (("example", "skills/group/example/SKILL.md"), ("second", "skills/second/SKILL.md"))
        }
        self.write_lock()
        (source / "SKILL.md").write_text("a later upstream change\n")
        self.git("commit", "-qam", "Change a skill after the pinned commit")

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                        *args], cwd=self.repo, text=True)

    def write_lock(self):
        self.lock_path.write_text(json.dumps({"version": 2, "skills": self.entries}))

    def run_verify(self):
        def fetch_fixture(argv, cwd, env, **options):
            if argv[:2] == ["git", "fetch"]:
                self.fetches.append(argv[-1])
                self.assertEqual(argv[-2], "https://github.com/fixture/pack.git")
                argv = [*argv[:-2], str(self.repo), argv[-1]]
            return subprocess.run(argv, cwd=cwd, env=env, check=True, **options)

        def snapshot():
            return {str(p.relative_to(self.project)): (p.lstat().st_mode, os.readlink(p) if p.is_symlink()
                    else p.read_bytes() if p.is_file() else None) for p in self.project.rglob("*")}

        before = snapshot()
        output = io.StringIO()
        main = installer["main"]
        with patch.object(sys, "argv", ["skill-pack", "verify"]), patch.object(Path, "cwd", return_value=self.project), \
                patch.dict(os.environ, TMPDIR=str(self.project)), \
                patch.dict(main.__globals__, run=fetch_fixture), redirect_stdout(output):
            result = main()
        self.assertEqual(snapshot(), before)
        return result, output.getvalue()

    def test_clean_skills_share_one_checkout_of_the_pinned_commit(self):
        status, output = self.run_verify()
        self.assertEqual(status, 0)
        self.assertIn("Verified 2 of 2 locked skills.", output)
        self.assertEqual(self.fetches, [self.pin])

    def test_verify_reports_missing_changed_and_extra_files_without_writing(self):
        skill = self.skills / "example"
        (skill / "SKILL.md").unlink()
        (skill / "assets/template.txt").write_text("edited\n")
        if os.name != "nt":
            (skill / "tool.sh").chmod(0o644)
        directory_link(skill / "extra-link", self.repo)
        shutil.rmtree(self.skills / "second")
        (self.skills / "manual").mkdir()
        status, output = self.run_verify()
        self.assertEqual(status, 1)
        for line in ("Missing: 'example/SKILL.md'", "Missing: 'second/SKILL.md'",
                     "Changed: 'example/assets/template.txt'",
                     "Extra: 'example/extra-link'", "Extra (no lock entry): 'manual'"):
            self.assertIn(line, output)

        if os.name != "nt":
            self.assertIn("Changed: 'example/tool.sh'", output)

    def test_replaced_skill_directory_is_reported_without_following_its_link(self):
        shutil.rmtree(self.skills / "example")
        directory_link(self.skills / "example", self.repo / "skills/group/example")
        status, output = self.run_verify()
        self.assertEqual(status, 1)
        self.assertIn("Changed: 'example'", output)
        self.assertIn("Verified 1 of 2 locked skills.", output)

    def test_invalid_pins_and_paths_do_not_trigger_fetches(self):
        self.entries["example"]["commit"] = "main"
        self.entries["second"]["skillPath"] = "skills/../SKILL.md"
        self.write_lock()
        status, output = self.run_verify()
        self.assertEqual(status, 1)
        self.assertIn("Expected a full pinned commit", output)
        self.assertIn("Expected a repo-relative", output)
        self.assertEqual(self.fetches, [])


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
        script.write_bytes(b"#!/bin/sh\n")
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
        if os.name != "nt":
            self.assertEqual(self.lock_path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(installer["tree"](self.skills / "example"), self.snapshots["example"])
        self.assertEqual((self.skills / "existing/SKILL.md").read_text(), "keep")
        self.assertFalse(list(self.project.glob(".skill-pack-*")))

    def interrupt_install(self, *, after_commit):
        worker = """
import os
from pathlib import Path
import sys
from unittest.mock import patch

from skill_pack import promote, tree

project, source = map(Path, sys.argv[1:3])
replace = Path.replace

def interrupt(path, target):
    if sys.argv[3] == "True":
        replace(path, target)
    os._exit(91)

with patch.object(Path, "replace", interrupt):
    promote(project, source, {"example": {}}, {"example": tree(source / "example")})
"""
        result = subprocess.run([sys.executable, "-B", "-c", worker, str(self.project),
                                 str(self.source), str(after_commit)], cwd=Path(__file__).parent)
        self.assertEqual(result.returncode, 91)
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
            if Path(name).name == "template.txt":
                if dir_fd is None:
                    Path(name).with_name("notes.txt").write_text("added during cleanup")
                else:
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
            elif argv[:2] == ["git", "ls-tree"]:
                return subprocess.CompletedProcess(argv, 0, stdout=b"")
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

    def test_flagged_skill_is_withheld_before_approval_or_staging(self):
        main = installer["main"]

        def review_fixture(argv, cwd, env, **options):
            if argv[:2] == ["git", "clone"]:
                skill = Path(argv[-1]) / "skills" / "example"
                skill.mkdir(parents=True)
                (skill / "SKILL.md").write_text("fixture")
            elif argv[:2] == ["git", "rev-parse"]:
                return subprocess.CompletedProcess(argv, 0, stdout="a" * 40 + "\n")
            elif argv[:2] == ["git", "ls-tree"]:
                return subprocess.CompletedProcess(argv, 0, stdout=b"")
            elif "scan-all" in argv:
                json.dump({}, options["stdout"])
            else:
                self.fail(f"Unexpected command: {argv}")

        def flagged(report, paths):
            return {"example": ("HIGH", next(iter(paths)))}

        output = io.StringIO()
        original = self.lock_path.read_bytes()
        with patch.object(sys, "argv", ["skill-pack", "fixture/pack", "--skill", "example"]), \
                patch.object(Path, "cwd", return_value=self.project), \
                patch.object(shutil, "which", return_value="uv"), \
                patch.dict(main.__globals__, run=review_fixture, classify=flagged), redirect_stdout(output):
            with self.assertRaisesRegex(ValueError, "requested skill was withheld"):
                main()
        self.assertIn("Withheld: example (HIGH)", output.getvalue())
        self.assertFalse((self.skills / "example").exists())
        self.assertEqual(self.lock_path.read_bytes(), original)

    def test_approved_install_promotes_only_the_reviewed_pin(self):
        main = installer["main"]
        pin = "a" * 40
        installer_command = "npx.cmd" if os.name == "nt" else "npx"

        def review_fixture(argv, cwd, env, **options):
            if argv[:2] == ["git", "clone"]:
                shutil.copytree(self.source, Path(argv[-1]) / "skills")
                (Path(argv[-1]) / "skills/example/SKILL.md").write_text("fixture")
            elif argv[:2] == ["git", "rev-parse"]:
                return subprocess.CompletedProcess(argv, 0, stdout=pin + "\n")
            elif argv[:2] == ["git", "ls-tree"]:
                return subprocess.CompletedProcess(argv, 0, stdout=b"")
            elif "scan-all" in argv:
                json.dump({}, options["stdout"])
            elif argv[0] == installer_command:
                self.assertIn("fixture/pack@" + pin, argv)
                staged = cwd / ".agents/skills/example"
                shutil.copytree(self.source / "example", staged)
                (staged / "SKILL.md").write_text("fixture")
                entry = {"commit": pin, "installMode": "copy"}
                (cwd / "skills-lock.json").write_text(json.dumps({"version": 2, "skills": {"example": entry}}))
            elif argv[:2] != ["git", "init"]:
                self.fail(f"Unexpected command: {argv}")

        def clean(report, paths):
            return {"example": ("NONE", next(iter(paths)))}

        stdin = io.StringIO("install\n")
        with patch.object(stdin, "isatty", return_value=True), patch.object(sys, "stdin", stdin), \
                patch.object(sys, "argv", ["skill-pack", "fixture/pack", "--skill", "example"]), \
                patch.object(Path, "cwd", return_value=self.project), \
                patch.object(shutil, "which", return_value="uv"), \
                patch.dict(main.__globals__, run=review_fixture, classify=clean), redirect_stdout(io.StringIO()):
            main()
        self.assertEqual((self.skills / "example/SKILL.md").read_text(), "fixture")
        self.assertEqual(json.loads(self.lock_path.read_text())["skills"]["example"]["commit"], pin)

    def test_two_installers_cannot_promote_to_same_project(self):
        with project_lock(self.project), self.assertRaisesRegex(ValueError, "Another install is in progress"):
            self.install()
        self.install()
        self.assert_install()


if __name__ == "__main__":
    unittest.main()
