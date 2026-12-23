from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from skill_pack_audit import audit
from test_skill_pack import directory_link


PIN = "a" * 40
MANIFEST = b"---\nname: example\ndescription: Benign example skill.\n---\nInstructions.\n"


class AuditTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name).resolve()
        self.codex = self.project / ".agents/skills/example"
        self.claude = self.project / ".claude/skills/example"

    def fixture(self, path, manifest=MANIFEST):
        path.mkdir(parents=True)
        (path / "SKILL.md").write_bytes(manifest)

    def write_lock(self, **fields):
        entry = dict(source="fixture/pack", sourceType="github", commit=PIN,
                     skillPath="skills/example/SKILL.md", installMode="copy")
        entry.update(fields)
        (self.project / "skills-lock.json").write_text(json.dumps({"version": 2, "skills": {"example": entry}}))

    def read_audit(self, *, agent=None, compare=False, scan=False):
        def snapshot():
            result = {}
            for directory, dirs, files in os.walk(self.project):
                for name in dirs + files:
                    child = Path(directory) / name
                    info = child.lstat()
                    target = os.readlink(child) if child.is_symlink() else None
                    if getattr(info, "st_file_attributes", 0) & 0x400:
                        target = os.readlink(child)
                        if name in dirs:
                            dirs.remove(name)
                    data = child.read_bytes() if target is None and child.is_file() else None
                    result[child.relative_to(self.project)] = (info.st_mode, target, data)
            return result

        before = snapshot()
        output = io.StringIO()
        with redirect_stdout(output):
            code = audit(self.project, agent, compare, scan, as_json=True)
        self.assertEqual(snapshot(), before)
        return code, json.loads(output.getvalue())

    def test_empty_project_is_offline_and_has_coverage(self):
        with patch("skill_pack_audit.run", side_effect=AssertionError("Default audit is offline")):
            code, report = self.read_audit()
        self.assertEqual(code, 0)
        self.assertEqual(report["skills"], [])
        self.assertEqual({root["status"] for root in report["roots"].values()}, {"absent"})

    def test_offline_inventory_distinguishes_pin_from_unmanaged_copy(self):
        self.fixture(self.codex)
        self.fixture(self.claude)
        self.write_lock()
        with patch("skill_pack_audit.checkout_source", side_effect=AssertionError("Default audit is offline")):
            code, report = self.read_audit()
        self.assertEqual(code, 0)
        codex, claude = report["skills"]
        self.assertEqual(codex["integrity"]["status"], "unverified")
        self.assertEqual(codex["integrity"]["commit"], PIN)
        self.assertEqual(claude["integrity"]["status"], "unmanaged")
        self.assertTrue(all("separate" in item["notes"][-1] for item in report["skills"]))
        _, only_claude = self.read_audit(agent="claude-code")
        self.assertEqual(list(only_claude["roots"]), ["claude-code"])

    def test_explicit_comparison_detects_bundle_changes_and_clean_restoration(self):
        self.fixture(self.codex)
        self.write_lock()
        (self.codex / "notes.md").write_bytes(b"edited")
        (self.codex / "extra.txt").write_bytes(b"extra")

        def checkout(repo, pin, source, env, **kwargs):
            self.assertEqual((repo, pin), ("fixture/pack", PIN))
            self.assertNotIn(self.project, source.parents)
            base = source / "skills/example"
            self.fixture(base)
            (base / "notes.md").write_bytes(b"original")
            (base / "missing.txt").write_bytes(b"expected")

        with patch("skill_pack_audit.checkout_source", side_effect=checkout):
            code, report = self.read_audit(compare=True)
            self.assertEqual(code, 0)
            integrity = report["skills"][0]["integrity"]
            self.assertEqual(integrity["status"], "changed")
            self.assertEqual({(row["kind"], row["path"]) for row in integrity["differences"]},
                             {("missing", "missing.txt"), ("extra", "extra.txt"), ("changed", "notes.md")})
            (self.codex / "notes.md").write_bytes(b"original")
            (self.codex / "missing.txt").write_bytes(b"expected")
            (self.codex / "extra.txt").unlink()
            _, report = self.read_audit(compare=True)
            self.assertEqual(report["skills"][0]["integrity"]["status"], "verified")

    def test_internal_alias_is_shared_and_external_target_is_skipped(self):
        self.fixture(self.codex)
        self.claude.parent.mkdir(parents=True)
        directory_link(self.claude, self.codex)
        self.write_lock()
        code, report = self.read_audit()
        self.assertEqual(code, 0)
        codex, claude = report["skills"]
        self.assertEqual(claude["target"], codex["path"])
        self.assertEqual(claude["integrity"], codex["integrity"])
        with tempfile.TemporaryDirectory() as external:
            directory_link(self.claude.parent / "external", Path(external).resolve())
            code, report = self.read_audit()
        self.assertEqual(code, 2)
        self.assertIn("outside this project", report["errors"][0])

    def test_malformed_candidates_and_unsupported_lock_entries(self):
        self.fixture(self.codex, b"Missing metadata")
        self.write_lock(commit="main")
        with patch("skill_pack_audit.checkout_source", side_effect=AssertionError("Invalid pin must not be fetched")):
            code, report = self.read_audit(compare=True)
        self.assertEqual(code, 2)
        self.assertEqual(report["skills"][0]["integrity"]["status"], "malformed")
        self.assertIn("full pinned commit", report["errors"][0])

    def test_scan_reports_findings_separately_and_requires_full_coverage(self):
        self.fixture(self.codex)
        self.write_lock()

        def scanner(argv, cwd, env, **kwargs):
            self.assertNotIn(self.project, cwd.parents)
            if argv[1] == "--version":
                return subprocess.CompletedProcess(argv, 0, stdout="skill-scanner 2.3.3")
            path = Path(argv[2]) / "example"
            self.assertEqual((path / "SKILL.md").read_bytes(), MANIFEST)
            self.assertNotIn(self.project, path.parents)
            finding = {"severity": "LOW", "file_path": "SKILL.md", "rule_id": "fixture", "title": "Fixture result"}
            row = {"skill_name": "example", "skill_path": str(path), "findings": [finding], "findings_count": 1,
                   "max_severity": "LOW", "analyzers_used": ["static_analyzer"],
                   "scan_metadata": {"rule_contract": {"status": "passed"}}}
            result = {"results": [row], "summary": {"total_skills_scanned": coverage}}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(result).encode())

        coverage = 1
        with patch("skill_pack_audit.run", side_effect=scanner):
            code, report = self.read_audit(scan=True)
            self.assertEqual(code, 0)
            self.assertEqual(report["skills"][0]["integrity"]["status"], "unverified")
            self.assertEqual(report["skills"][0]["scan"]["severity"], "LOW")
            coverage = 0
            code, report = self.read_audit(scan=True)
            self.assertEqual(code, 2)
            self.assertEqual(report["skills"][0]["scan"]["status"], "incomplete")

    def test_missing_scanner_reports_incomplete(self):
        self.fixture(self.codex)
        with patch("skill_pack_audit.run", side_effect=ValueError("Required executable not found: skill-scanner")):
            code, report = self.read_audit(scan=True)
        self.assertEqual(code, 2)
        self.assertEqual(report["skills"][0]["scan"]["status"], "incomplete")
        self.assertIn("Required executable not found", report["errors"][0])
