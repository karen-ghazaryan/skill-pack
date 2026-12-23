"""Read-only inventory and review of project-scoped agent skills."""
from collections import defaultdict
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile

import yaml

from skill_pack import (NAME, WINDOWS, checkout_source, classify, git_environment, is_link,
                        lock_state, locked_skill, pinned_tree, project_lockfile, run, tree)


ROOTS = {"codex": ".agents/skills", "claude-code": ".claude/skills"}
ERRORS = (OSError, ValueError, RecursionError, subprocess.SubprocessError)


def project_path(project, path):
    """Check every component before accessing a project path."""
    cursor = project
    for part in path.relative_to(project).parts:
        cursor /= part
        if is_link(cursor):
            raise ValueError(f"Unsupported linked path: {cursor.relative_to(project)}")
    return cursor


def local_target(project, path):
    if not is_link(path):
        return path
    destination = os.readlink(path)
    if WINDOWS and destination.startswith("\\\\?\\"):
        destination = destination[4:]
    target = Path(os.path.abspath(path.parent / destination))
    if target == project or project not in target.parents:
        raise ValueError("Link target is outside this project")
    target = project_path(project, target)
    if not target.is_dir():
        raise ValueError("Link target is missing or is not a directory")
    return target


def metadata(contents, folder):
    try:
        instructions = contents["SKILL.md"][0].decode("utf-8-sig")
        lines = instructions.splitlines()
        if not lines or lines[0].strip() != "---":
            raise ValueError("SKILL.md has no YAML frontmatter")
        end = next((i for i, line in enumerate(lines[1:201], 1) if line.strip() == "---"), None)
        if end is None or sum(map(len, lines[:end])) > 16_384:
            raise ValueError("SKILL.md frontmatter is missing a closing delimiter or is too large")
        header = yaml.safe_load("\n".join(lines[1:end]))
        if not isinstance(header, dict):
            raise ValueError("SKILL.md frontmatter must be a mapping")
        name = header.get("name")
        if not isinstance(name, str) or not NAME.fullmatch(name) or name.endswith("-"):
            raise ValueError("SKILL.md has an invalid name")
        if not isinstance(header.get("description"), str) or not header["description"].strip():
            return name, ["SKILL.md has no description"]
        return name, [] if name == folder else ["Declared skill name differs from directory name"]
    except (ValueError, yaml.YAMLError, RecursionError):
        return None, ["SKILL.md has missing or invalid frontmatter, name, or encoding"]


def inventory(project, roots):
    candidates, snapshots, coverage, errors = [], {}, {}, []
    for agent, relative in roots.items():
        root = project / relative
        try:
            project_path(project, root)
            try:
                children = sorted(root.iterdir())
            except FileNotFoundError:
                coverage[agent] = {"path": relative, "status": "absent"}
                continue
        except ERRORS as error:
            coverage[agent] = {"path": relative, "status": "incomplete"}
            errors.append(f"{relative}: {error}")
            continue
        coverage[agent] = {"path": relative, "status": "checked"}
        for child in children:
            item = None
            try:
                mode = child.lstat().st_mode
                if not stat.S_ISDIR(mode) and not is_link(child):
                    continue
                item = {"agent": agent, "path": child.relative_to(project).as_posix(), "directory": child.name,
                        "name": None, "target": None, "notes": [], "integrity": {"status": "unmanaged"}}
                candidates.append(item)
                target = local_target(project, child)
                resolved = target.relative_to(project).as_posix()
                item["target"] = resolved
                manifest = target / "SKILL.md"
                if is_link(manifest):
                    raise ValueError("SKILL.md is a link")
                if not manifest.exists():
                    item["notes"].append("Directory has no SKILL.md")
                    item["integrity"]["status"] = "malformed"
                    continue
                if resolved not in snapshots:
                    snapshots[resolved] = {Path(name).as_posix(): value for name, value in tree(target).items()}
                item["name"], item["notes"] = metadata(snapshots[resolved], child.name)
                if not item["name"]:
                    item["integrity"]["status"] = "malformed"
            except ERRORS as error:
                coverage[agent]["status"] = "incomplete"
                if item is not None:
                    item["integrity"]["status"] = "unverified"
                errors.append(f"{child.relative_to(project)}: {error}")
    by_name = defaultdict(set)
    for item in candidates:
        if item["name"]:
            by_name[item["name"]].add(item["target"])
    for item in candidates:
        if len(by_name[item["name"]]) > 1:
            item["notes"].append("Same declared name is present in separate project directories")
    return candidates, snapshots, coverage, errors


def read_entries(project, errors):
    path = project / "skills-lock.json"
    try:
        project_path(project, path)
        value = lock_state(path, limit=2_000_001)
        if value is None:
            return {}
        if len(value[0]) > 2_000_000:
            raise ValueError("Lockfile exceeds audit size limit")
        return project_lockfile(value[0])["skills"]
    except ERRORS as error:
        errors.append(f"skills-lock.json: {error}")
        return {}


def associate(project, items, entries, codex_selected, errors):
    pending = defaultdict(list)
    for item in items:
        # The lock describes the canonical Codex location. An independent Claude
        # copy is not associated just because its declared name happens to match.
        target = item["target"]
        if not target or item["integrity"]["status"] == "malformed":
            continue
        name = Path(target).name
        if target == f"{ROOTS['codex']}/{name}" and name in entries:
            item["integrity"] = {"status": "unverified"}
            try:
                repo, pin, parts = locked_skill(name, entries[name])
                item["integrity"].update(source=repo, commit=pin, skill_path="/".join(parts))
                pending[(repo.lower(), pin)].append((item, parts))
            except ERRORS as error:
                item["integrity"]["reason"] = str(error)
    observed = {item["path"] for item in items}
    if codex_selected:
        for name in sorted(entries):
            try:
                locked_skill(name, entries[name])
                path = f"{ROOTS['codex']}/{name}"
                if path in observed:
                    continue
                project_path(project, project / path)
                if not (project / path).exists():
                    items.append({"agent": "codex", "directory": name, "name": None, "path": path,
                                  "target": None, "notes": [], "integrity": {"status": "missing"}})
            except ERRORS as error:
                errors.append(f"Lock entry {name!r}: {error}")
    return pending


@contextmanager
def scratch_space(project):
    candidates = [tempfile.gettempdir(), Path.home()]
    if not WINDOWS:
        candidates.extend(["/tmp", "/var/tmp"])
    for location in candidates:
        root = Path(location).resolve()
        if root != project and project not in root.parents and root.is_dir():
            with tempfile.TemporaryDirectory(prefix="skill-pack-audit-", dir=root) as directory:
                yield Path(directory)
            return
    raise ValueError("No scratch location outside the project")


def compare_sources(scratch, pending, snapshots, errors):
    env = git_environment(scratch)
    for index, ((repo, pin), entries) in enumerate(pending.items()):
        source = scratch / f"source-{index}"
        try:
            checkout_source(repo, pin, source, env, capture_output=True)
        except ERRORS as error:
            errors.append(f"{repo}@{pin}: source checkout failed: {error}")
            continue
        for item, parts in entries:
            try:
                expected = pinned_tree(source, parts)
                actual = snapshots[item["target"]]
                changes = ([{"kind": "missing", "path": path} for path in sorted(expected.keys() - actual.keys())]
                           + [{"kind": "extra", "path": path} for path in sorted(actual.keys() - expected.keys())]
                           + [{"kind": "changed", "path": path} for path in sorted(actual.keys() & expected.keys())
                              if actual[path] != expected[path]])
                item["integrity"].update(status="changed" if changes else "verified", differences=changes)
            except (KeyError, *ERRORS) as error:
                errors.append(f"{item['path']}: {error}")


def scan_snapshots(scratch, snapshots, errors):
    env = dict(git_environment(scratch), PYTHONUTF8="1", RUST_LOG="error", DISABLE_TELEMETRY="1")
    version = run(["skill-scanner", "--version"], scratch, env, capture_output=True, text=True).stdout.strip()
    scans = {}
    for index, (target, contents) in enumerate(snapshots.items()):
        pack = scratch / f"scan-{index}"
        copy = pack / Path(target).name
        copy.mkdir(parents=True)
        for name, (data, executable) in contents.items():
            path = copy / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(data)
            if executable:
                path.chmod(0o755)
        try:
            result = run(["skill-scanner", "scan-all", str(pack), "--recursive", "--format", "json"],
                         scratch, env, capture_output=True)
            report = json.loads(result.stdout.decode("utf-8"))
            _, (severity, _) = next(iter(classify(report, {copy}).items()))
            row = report["results"][0]
            scans[target] = {
                "status": "complete", "engine": "cisco-skill-scanner",
                "version": version,
                "severity": severity,
                "findings": [{"severity": finding["severity"], "file": finding.get("file_path"),
                              "rule": finding.get("rule_id"), "title": finding.get("title")}
                             for finding in row["findings"]],
            }
        except (KeyError, TypeError, *ERRORS) as error:
            scans[target] = {"status": "incomplete"}
            errors.append(f"{target}: scanner could not complete: {error}")
    return scans


def audit(project, agent, compare, scan, as_json):
    project = project.resolve()
    roots = {agent: ROOTS[agent]} if agent else ROOTS
    items, snapshots, coverage, errors = inventory(project, roots)
    entries = read_entries(project, errors)
    pending = associate(project, items, entries, "codex" in roots, errors)
    scans = {}
    if (compare and pending) or (scan and snapshots):
        try:
            with scratch_space(project) as scratch:
                if compare:
                    compare_sources(scratch, pending, snapshots, errors)
                if scan:
                    scans = scan_snapshots(scratch, snapshots, errors)
        except ERRORS as error:
            errors.append(str(error))
    for item in items:
        status = "incomplete" if scan else "skipped"
        item["scan"] = scans.get(item["target"], {"status": status})
    if compare:
        for item in items:
            if item["integrity"]["status"] == "unverified" and "reason" in item["integrity"]:
                errors.append(f"{item['path']}: {item['integrity']['reason']}")
    report = {"version": 1, "project": str(project), "scope": "project", "roots": coverage,
              "executable_bits": not WINDOWS, "skills": items, "errors": errors}
    if scan:
        for item in items:
            if item["scan"]["status"] == "incomplete" and item["target"] not in snapshots:
                errors.append(f"{item['path']}: no readable skill bundle to scan")
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Project audit: {str(project)!r} (project roots only)")
        for name, root in coverage.items():
            print(f"  {name}: {root['path']} ({root['status']})")
        for item in items:
            integrity = item["integrity"]
            print(f"{item['agent']}  {item['path']!r}  {integrity['status']}")
            if item["target"] and item["path"] != item["target"]:
                print(f"  Shared target: {item['target']!r}")
            if "commit" in integrity:
                print(f"  Recorded pin: {integrity['source']}@{integrity['commit']}")
            for note in item["notes"]:
                print(f"  {note}")
            for diff in integrity.get("differences", []):
                print(f"  {diff['kind'].capitalize()}: {diff['path']!r}")
            finding = item["scan"]
            if finding["status"] == "complete":
                print(f"  Static scan: {finding['severity']} ({finding['version']!r})")
                for match in finding["findings"]:
                    print(f"    {match['severity']}: {match['file']!r} {match['title']!r}")
        if not scan:
            print("Static scan skipped. Use --scan to run a locally provisioned scanner.")
        if WINDOWS:
            print("Windows verification cannot check executable bits.")
        for error in errors:
            print(f"Incomplete: {error!r}")
    return 2 if errors else 0
