#!/usr/bin/env python3
"""Screen, install, or verify project skills from public GitHub repositories."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

WINDOWS = os.name == "nt"
if WINDOWS:
    import msvcrt
else:
    import fcntl

HOME = Path(__file__).resolve().parent
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
SHA = re.compile(r"[0-9a-f]{40}")
GITHUB_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*")
RISK = {n: i for i, n in enumerate(("NONE", "INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL"))}
TRANSACTION = ".skill-pack-transaction"

def run(argv, cwd, env, **opts):
    if os.path.isabs(argv[0]):
        executable = shutil.which(argv[0])
    else:
        executable = next((match for directory in env["PATH"].split(os.pathsep)
                           if (match := shutil.which(str(Path(directory) / argv[0])))), None)
    if executable is None:
        raise ValueError(f"Required executable not found: {argv[0]}")
    return subprocess.run([os.path.abspath(executable), *argv[1:]], cwd=cwd, env=env, check=True, timeout=600, **opts)

def git_environment(scratch):
    path = os.pathsep.join(str(Path(entry).resolve()) for entry in os.get_exec_path() if entry)
    env = dict(PATH=path, HOME=str(scratch), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.autocrlf", GIT_CONFIG_VALUE_0="false")
    if WINDOWS:
        env.update({key: os.environ[key] for key in ("SystemRoot", "ComSpec", "PATHEXT", "TEMP", "TMP")
                    if key in os.environ})
        env["USERPROFILE"] = str(scratch)
    return env


def checkout_source(repo, pin, source, env, **opts):
    url = "https://github.com/" + repo + ".git"
    if pin:
        source.mkdir()
        run(["git", "init", "-q"], source, env, **opts)
        run(["git", "fetch", "--depth=1", "--no-tags", url, pin], source, env, **opts)
        run(["git", "checkout", "-q", "--detach", "FETCH_HEAD"], source, env, **opts)
    else:
        run(["git", "clone", "-q", "--depth=1", "--no-tags", url, str(source)], source.parent, env, **opts)
    commit = run(["git", "rev-parse", "HEAD"], source, env, capture_output=True, text=True).stdout.strip()
    if not SHA.fullmatch(commit) or (pin and pin != commit):
        raise ValueError("Git checkout did not match the requested commit")
    if WINDOWS:
        listing = run(["git", "ls-tree", "-rz", commit, "--", "skills"], source, env,
                      capture_output=True).stdout
        paths = {}
        for entry in listing.split(b"\0"):
            if not entry:
                continue
            metadata, raw_path = entry.split(b"\t", 1)
            if metadata.split()[0] not in (b"100644", b"100755"):
                raise ValueError("Unsupported link or special file in skills/")
            parts = raw_path.decode("utf-8").split("/")
            for index in range(1, len(parts) + 1):
                name = "/".join(parts[:index])
                if paths.setdefault(name.casefold(), name) != name:
                    raise ValueError("Case-insensitive path collision in skills/")
    return commit

def raise_walk_error(error):
    raise error

def is_link(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def executable_mode(mode):
    return bool(mode & 0o111) if not WINDOWS else None


def tree(root, *, include_modes=False):
    data = {}
    if is_link(root) or not root.is_dir():
        raise ValueError("Invalid skill directory")
    total = 0
    for directory, dirs, files in os.walk(root, onerror=raise_walk_error):
        for name in sorted(dirs + files):
            p = Path(directory) / name
            s = p.lstat()
            if is_link(p):
                raise ValueError(f"Unsupported link: {p}")
            if stat.S_ISDIR(s.st_mode):
                if include_modes:
                    data[str(p.relative_to(root))] = (None, stat.S_IMODE(s.st_mode))
                continue
            total += s.st_size
            if not stat.S_ISREG(s.st_mode) or s.st_size > 5_000_000 or total > 20_000_000:
                raise ValueError("Unsupported link, special file or oversized file")
            mode = stat.S_IMODE(s.st_mode) if include_modes else executable_mode(s.st_mode)
            data[str(p.relative_to(root))] = (p.read_bytes(), mode)
    return data

def classify(report, paths):
    rows = report["results"]
    if len(rows) != len(paths) or report["summary"]["total_skills_scanned"] != len(paths):
        raise ValueError("Incomplete scanner coverage")
    seen = set()
    results = {}
    for row in rows:
        name = row["skill_name"]
        p = Path(row["skill_path"]).resolve()
        level = row["max_severity"] or "NONE"
        findings = row["findings"]
        if level == "SAFE" and not findings:
            level = "NONE"
        if (p not in paths or p in seen or name in results or not NAME.fullmatch(name)
                or row["findings_count"] != len(findings) or level not in RISK
                or not set(row["analyzers_used"]) >= {"static_analyzer"}
                or row["scan_metadata"]["rule_contract"]["status"] != "passed"):
            raise ValueError("Unexpected or incomplete scanner result")
        seen.add(p)
        max_level = max((RISK[f["severity"]] for f in findings), default=0)
        if RISK[level] != max_level:
            raise ValueError("Inconsistent severity in scanner result")
        results[name] = (level, p)
    if seen != paths:
        raise ValueError("Not every skill was scanned")
    return results


@contextmanager
def project_lock(target):
    if target == Path.home().resolve():
        raise ValueError("Run from a project folder, not your home directory")
    if WINDOWS:
        identity = target.stat()
        lock_name = f"skill-pack-{identity.st_dev}-{identity.st_ino}.lock"
        # Keep a stable lock file outside the project. The OS unlocks it on process exit.
        with (Path(tempfile.gettempdir()) / lock_name).open("a+b") as lock:
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise ValueError(f"Another install is in progress: {target}") from None
            yield
        return
    # The directory lock is released on process exit and leaves no guard file.
    fd = os.open(target, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f"Another install is in progress: {target}") from None
        yield
    finally:
        os.close(fd)


def project_skills(target):
    agents = target / ".agents"
    skills = agents / "skills"
    for folder in (agents, skills):
        if is_link(folder) or (folder.exists() and not folder.is_dir()):
            raise ValueError(f"Invalid project directory: {folder}")
    return skills


def lock_state(path, *, dir_fd=None, limit=-1):
    try:
        if WINDOWS:
            before = Path(path).lstat()
            if is_link(Path(path)) or not stat.S_ISREG(before.st_mode):
                raise ValueError(f"Invalid file: {path}")
            fd = os.open(path, os.O_RDONLY | os.O_BINARY)
        else:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Invalid project lockfile: {path}")
        if WINDOWS and ((info.st_dev, info.st_ino) != (before.st_dev, before.st_ino) or is_link(Path(path))):
            raise ValueError(f"File changed while opening: {path}")
        stamp = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
        return file.read(limit), stat.S_IMODE(info.st_mode), stamp


def project_lockfile(data):
    lock = json.loads(data)
    if not isinstance(lock, dict) or lock.get("version") != 2 or not isinstance(lock.get("skills"), dict):
        raise ValueError("Expected a version 2 project skills-lock.json; no files changed")
    return lock


def read_target(target, selected):
    skills = project_skills(target)
    lock_path = target / "skills-lock.json"
    original = lock_state(lock_path)
    lock = project_lockfile(original[0]) if original is not None else {"version": 2, "skills": {}}
    occupied = {n.casefold() for n in lock["skills"]}
    if skills.exists():
        occupied.update(p.name.casefold() for p in skills.iterdir())
    collisions = sorted(set(selected) & occupied)
    if collisions:
        raise ValueError("Already installed or locked; will not overwrite: " + ", ".join(collisions))
    return skills, lock_path, lock, original


def skill_record(path, contents):
    info = path.lstat()
    files = [[name, mode, hashlib.sha256(data).hexdigest() if data is not None else None]
             for name, (data, mode) in sorted(contents.items())]
    digest = hashlib.sha256(json.dumps(files).encode()).hexdigest()
    return [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), digest]


def lock_record(state):
    if state is None:
        return None
    data, mode, (device, inode, *_) = state
    return [device, inode, mode, hashlib.sha256(data).hexdigest()]


def discard_skill(path, record):
    contents = tree(path, include_modes=True)
    if skill_record(path, contents) != record:
        raise ValueError(f"Interrupted install found changes at {path}")
    if WINDOWS:
        # Delete only recorded entries in the retired copy. Nonempty directories are preserved.
        for name, entry in sorted(contents.items(), key=lambda item: item[0].count(os.sep), reverse=True):
            child = path / name
            if any(is_link(parent) for parent in (child, *child.parents)):
                raise ValueError(f"Interrupted install found a link at {child}")
            if entry[0] is None:
                child.rmdir()
            else:
                state = lock_state(child)
                if state is None or state[:2] != entry:
                    raise ValueError(f"Interrupted install found changes at {child}")
                child.unlink()
        path.rmdir()
        return
    # Walk from directory descriptors without following replacement symlinks.
    # Entries added after verification are absent from contents and survive.
    for directory, dirs, files, fd in os.fwalk(path, topdown=False):
        relative = Path(directory).relative_to(path)
        for name in files:
            entry = contents.get(str(relative / name))
            if entry is not None and entry[0] is not None:
                state = lock_state(name, dir_fd=fd)
                if state is None or state[:2] != entry:
                    raise ValueError(f"Interrupted install found changes at {Path(directory) / name}")
                os.unlink(name, dir_fd=fd)
        for name in dirs:
            entry = contents.get(str(relative / name))
            if entry is not None and entry[0] is None:
                os.rmdir(name, dir_fd=fd)
    path.rmdir()


def retire_transaction(transaction, file_records, skill_records):
    cleanup = Path(tempfile.mkdtemp(prefix=".skill-pack-cleanup-", dir=transaction.parent))
    retired = cleanup / "finished"
    try:
        transaction.rename(retired)
    except OSError:
        cleanup.rmdir()
        raise
    try:
        expected = file_records.keys() | skill_records.keys()
        if any(path.name not in expected for path in retired.iterdir()):
            raise ValueError("Interrupted install found unexpected files")
        for name, record in skill_records.items():
            path = retired / name
            if path.exists() or is_link(path):
                discard_skill(path, record)
        for name, record in file_records.items():
            path = retired / name
            if lock_record(lock_state(path)) != record:
                raise ValueError(f"Interrupted install found changes at {path}")
            path.unlink()
        retired.rmdir()
        cleanup.rmdir()
    except (OSError, ValueError) as error:
        raise ValueError(f"Recovery kept remaining files at {retired}: {error}") from error


def recover(target):
    transaction = target / TRANSACTION
    if not transaction.exists() and not is_link(transaction):
        return
    journal = transaction / "journal.json"
    if is_link(transaction) or not transaction.is_dir() or is_link(journal) or not journal.is_file():
        raise ValueError(f"Invalid install transaction: {transaction}")
    journal_state = lock_state(journal)
    if journal_state is None:
        raise ValueError(f"Invalid install journal: {journal}")
    metadata = json.loads(journal_state[0])
    if not isinstance(metadata, dict) or metadata.keys() != {"version", "lock", "skills"} or metadata["version"] != 1:
        raise ValueError(f"Invalid install journal: {journal}")
    records = metadata["skills"]
    lock = metadata["lock"]
    if not isinstance(records, dict) or not records or any(not NAME.fullmatch(name) for name in records):
        raise ValueError(f"Invalid install journal: {journal}")
    if any(not isinstance(record, list) or len(record) != 4
           or any(type(value) is not int for value in record[:3])
           or not isinstance(record[3], str) or not re.fullmatch(r"[0-9a-f]{64}", record[3])
           for record in [lock, *records.values()]):
        raise ValueError(f"Invalid install journal: {journal}")

    pending = lock_record(lock_state(transaction / "skills-lock.json"))
    if pending is None:
        if lock_record(lock_state(target / "skills-lock.json")) != lock:
            raise ValueError(f"Cannot verify the interrupted install's lockfile; inspect {transaction}")
        cleanup_metadata = {"journal.json": lock_record(journal_state)}
    else:
        if pending != lock:
            raise ValueError(f"Interrupted install found changes to the staged lockfile; inspect {transaction}")
        cleanup_metadata = {"skills-lock.json": pending, "journal.json": lock_record(journal_state)}
    cleanup_skills = records if pending is not None else {}
    expected = cleanup_metadata.keys() | cleanup_skills.keys()
    if any(path.name not in expected for path in transaction.iterdir()):
        raise ValueError(f"Interrupted install found unexpected files; inspect {transaction}")

    if pending is not None:
        skills = project_skills(target)
        moved = []
        for name, record in records.items():
            staged = transaction / name
            dest = skills / name
            if staged.exists() or is_link(staged):
                if skill_record(staged, tree(staged, include_modes=True)) != record:
                    raise ValueError(f"Interrupted install found changes at {staged}; inspect {transaction}")
                continue
            if not (dest.exists() or is_link(dest)):
                continue
            try:
                actual = skill_record(dest, tree(dest, include_modes=True))
            except (OSError, ValueError):
                actual = None
            if actual is None or actual != record:
                raise ValueError(f"Interrupted install found changes at {dest}; inspect {transaction}")
            moved.append((dest, staged))
        for dest, staged in moved:
            dest.rename(staged)
    # Retire the transaction atomically before removing verified entries.
    retire_transaction(transaction, cleanup_metadata, cleanup_skills)


def promote(target, source, new_entries, snapshots):
    with project_lock(target):
        recover(target)
        selected = sorted(new_entries)
        skills, lock_path, lock, original = read_target(target, selected)
        lock["skills"].update(new_entries)
        transaction = target / TRANSACTION
        created_dirs = []
        stage = Path(tempfile.mkdtemp(prefix=".skill-pack-stage-", dir=target))
        try:
            records = {}
            for name in selected:
                shutil.copytree(source / name, stage / name)
                if tree(stage / name) != snapshots[name]:
                    raise ValueError("Project copy failed verification: " + name)
                records[name] = skill_record(stage / name, tree(stage / name, include_modes=True))
            pending_lock = stage / "skills-lock.json"
            pending_lock.write_text(json.dumps(lock, indent=2) + "\n")
            if original is not None:
                pending_lock.chmod(original[1])
            journal = {"version": 1, "lock": lock_record(lock_state(pending_lock)), "skills": records}
            (stage / "journal.json").write_text(json.dumps(journal))
            stage.rename(transaction)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
        try:
            for path in (skills.parent, skills):
                if not path.exists():
                    path.mkdir()
                    created_dirs.append(path)
            for name in selected:
                dest = skills / name
                if dest.exists() or is_link(dest):
                    raise ValueError("Skill appeared during install; will not overwrite: " + name)
                (transaction / name).rename(dest)
            if lock_state(lock_path) != original:
                raise ValueError("Project lockfile changed during install; retry the install")
            (transaction / "skills-lock.json").replace(lock_path)
        except BaseException:
            recover(target)
            for path in reversed(created_dirs):
                try:
                    path.rmdir()
                except OSError:
                    pass
            raise
        recover(target)


def locked_skill(name, entry):
    if not NAME.fullmatch(name) or not isinstance(entry, dict):
        raise ValueError("Invalid locked skill")
    repo, pin, path = (entry.get(key) for key in ("source", "commit", "skillPath"))
    if (not isinstance(repo, str) or not GITHUB_REPO.fullmatch(repo) or repo.endswith(".git")
            or entry.get("sourceType", "github") != "github"):
        raise ValueError("Expected a public GitHub owner/repo source")
    if not isinstance(pin, str) or not SHA.fullmatch(pin):
        raise ValueError("Expected a full pinned commit")
    parts = path.split("/") if isinstance(path, str) else []
    if (len(parts) < 2 or parts[0] != "skills" or parts[-1] != "SKILL.md"
            or any(part in ("", ".", "..") or "\\" in part or ":" in part for part in parts)):
        raise ValueError("Expected a repo-relative skills/.../SKILL.md path")
    return repo, pin, parts


def pinned_tree(source, parts):
    path = source
    for part in parts:
        path /= part
        if is_link(path):
            raise ValueError("Pinned skill path contains a symlink")
    if not path.is_file():
        raise ValueError("Pinned skill path does not contain SKILL.md")
    return {Path(name).as_posix(): value for name, value in tree(path.parent).items()}


def skill_differences(root, expected):
    if is_link(root) or (root.exists() and not root.is_dir()):
        return [("Changed", root.name)]
    missing = set(expected)
    changed, extra = [], []
    if root.exists():
        if WINDOWS:
            def walk():
                for directory, dirs, files in os.walk(root, onerror=raise_walk_error):
                    linked = [name for name in dirs if is_link(Path(directory) / name)]
                    dirs[:] = [name for name in dirs if name not in linked]
                    yield directory, dirs, files + linked, None
            entries = walk()
        else:
            entries = os.fwalk(root, onerror=raise_walk_error)
        for directory, dirs, files, fd in entries:
            relative = Path(directory).relative_to(root)
            for name in dirs + files:
                file = Path(directory) / name
                path = (relative / name).as_posix()
                if WINDOWS:
                    mode = stat.S_IFLNK if is_link(file) else file.lstat().st_mode
                else:
                    mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                if path in expected:
                    missing.remove(path)
                    data, executable = expected[path]
                    actual = (lock_state(file if WINDOWS else name, dir_fd=fd, limit=len(data) + 1)
                              if stat.S_ISREG(mode) else None)
                    if actual is None or (actual[0], executable_mode(actual[1])) != (data, executable):
                        changed.append(path)
                elif not stat.S_ISDIR(mode):
                    extra.append(path)
    return [(label, root.name + "/" + path)
            for label, paths in (("Missing", missing), ("Changed", changed), ("Extra", extra))
            for path in sorted(paths)]


def verify(target):
    with project_lock(target):
        skills = project_skills(target)
        original = lock_state(target / "skills-lock.json")
        if original is None:
            raise ValueError("No project skills-lock.json found")
        entries = project_lockfile(original[0])["skills"]
        extra = sorted(path.name for path in skills.iterdir() if path.name not in entries) if skills.exists() else []
        for name in extra:
            print(f"Extra (no lock entry): {name!r}")
        groups = {}
        for name, entry in sorted(entries.items()):
            try:
                repo, pin, parts = locked_skill(name, entry)
            except ValueError as error:
                print(f"Unverifiable {name!r}: {error}")
                continue
            groups.setdefault((repo.lower(), pin), []).append((name, parts))

        verified = 0
        if groups:
            candidates = [tempfile.gettempdir(), Path.home()]
            if not WINDOWS:
                candidates.extend(["/tmp", "/var/tmp"])
            roots = [Path(path).resolve() for path in candidates]
            temp_root = next((path for path in roots
                              if path != target and target not in path.parents and path.is_dir()), None)
            if temp_root is None:
                raise ValueError("Cannot create temporary checkouts outside this project")
            with tempfile.TemporaryDirectory(prefix="skill-pack-verify-", dir=temp_root) as temp:
                scratch = Path(temp)
                for index, ((repo, pin), locked) in enumerate(groups.items()):
                    source = scratch / f"source-{index}"
                    try:
                        checkout_source(repo, pin, source, git_environment(scratch), capture_output=True)
                    except (OSError, ValueError, subprocess.SubprocessError) as error:
                        print(f"Unverifiable {repo}@{pin} ({', '.join(name for name, _ in locked)}): {error}")
                        continue
                    for name, parts in locked:
                        try:
                            differences = skill_differences(skills / name, pinned_tree(source, parts))
                        except (OSError, ValueError) as error:
                            print(f"Unverifiable {name!r}: {error}")
                            continue
                        for label, path in differences:
                            print(f"{label}: {path!r}")
                        if not differences:
                            print(f"Verified {name} at {pin}")
                            verified += 1
        if WINDOWS and verified:
            print("Windows verification checks file contents. Executable bits are unavailable.")
        print(f"Verified {verified} of {len(entries)} locked skills.")
        return int(verified != len(entries) or bool(extra))


def main():
    if sys.argv[1:2] == ["audit"]:
        parser = argparse.ArgumentParser(prog="skill-pack audit",
                                         description="Audit project Codex and Claude Code skills without modifying them.")
        parser.add_argument("--agent", choices=("codex", "claude-code"))
        parser.add_argument("--compare-source", action="store_true", help="fetch recorded public GitHub pins")
        parser.add_argument("--scan", action="store_true", help="run a locally installed Cisco Skill Scanner")
        parser.add_argument("--json", action="store_true")
        args = parser.parse_args(sys.argv[2:])
        from skill_pack_audit import audit
        return audit(Path.cwd(), args.agent, args.compare_source, args.scan, args.json)

    if sys.argv[1:2] == ["verify"]:
        parser = argparse.ArgumentParser(prog="skill-pack verify",
                                         description="Compare project skills with their pinned commits.")
        parser.parse_args(sys.argv[2:])
        return verify(Path.cwd())

    parser = argparse.ArgumentParser(description=__doc__, epilog="Use skill-pack audit to inspect a project, or verify to check pinned skills.")
    parser.add_argument("source", help="public GitHub owner/repo, optionally @full-commit")
    parser.add_argument("--scan-only", action="store_true")
    parser.add_argument("--skill", action="append", help="limit the install to this skill; repeatable")
    a = parser.parse_args()
    m = re.fullmatch(rf"({GITHUB_REPO.pattern})(?:@({SHA.pattern}))?", a.source)
    if not m or m[1].endswith(".git"):
        parser.error("Use owner/repo or owner/repo@full-commit.")
    review = Path(tempfile.mkdtemp(prefix="skill-pack-review-")).resolve()
    source = review / "source"
    print("Review files:", review, flush=True)
    cache_home = os.environ.get("LOCALAPPDATA" if WINDOWS else "XDG_CACHE_HOME")
    cache = (Path(cache_home) if cache_home else Path.home() / ".cache") / "skill-pack"
    env = dict(git_environment(review), DISABLE_TELEMETRY="1", npm_config_ignore_scripts="true",
               npm_config_cache=str(cache / "npm"), RUST_LOG="error", PYTHONUTF8="1",
               UV_CACHE_DIR=str(cache / "uv"), UV_PYTHON_INSTALL_DIR=str(cache / "python"),
               UV_TOOL_DIR=str(cache / "tools"), UV_NO_CONFIG="1")
    sha = checkout_source(m[1], m[2], source, env)
    print("Commit:", sha, flush=True)
    pack = source / "skills"
    if not pack.is_dir() or is_link(pack):
        raise ValueError("This helper expects a repository with a skills/ directory")
    paths = set()
    for directory, dirs, files in os.walk(pack, followlinks=False):
        for name in dirs + files:
            p = Path(directory) / name
            if is_link(p):
                raise ValueError("Unsupported symlink in skills/; inspect this repository manually")
        if "SKILL.md" in files:
            paths.add(Path(directory).resolve())
    if not paths or len(paths) > 200:
        raise ValueError("Expected 1 to 200 skills inside skills/")
    for p in paths:
        tree(p)
    scan = review / "scan.json"
    bundled_uv = HOME / ("uv.exe" if WINDOWS else "uv")
    uv = str(bundled_uv) if bundled_uv.is_file() and os.access(bundled_uv, os.X_OK) else shutil.which("uv")
    if not uv:
        raise ValueError("uv is required. Install it from https://docs.astral.sh/uv/getting-started/installation/ and add it to PATH.")
    with scan.open("w", encoding="utf-8") as out:
        run([str(uv), "-q", "tool", "run", "--python", "3.12", "--from",
             "cisco-ai-skill-scanner==2.3.3", "skill-scanner", "scan-all",
             str(pack), "--recursive", "--format", "json"], review, env, stdout=out)
    results = classify(json.loads(scan.read_text(encoding="utf-8")), paths)
    eligible = sorted(n for n, (level, _) in results.items() if RISK[level] < RISK["LOW"])
    withheld = sorted((n, level) for n, (level, _) in results.items() if n not in eligible)
    print(f"Scanned {len(results)} skills. {len(eligible)} have no low-or-higher findings.")
    for n, level in withheld:
        print(f"  Withheld: {n} ({level})")
    print("Scanner report:", scan)
    if a.scan_only:
        return
    selected = sorted(set(a.skill or eligible))
    if not selected or any(n not in eligible for n in selected):
        raise ValueError("Nothing eligible to install or a requested skill was withheld/not found")
    target = Path.cwd()
    transaction = target / TRANSACTION
    with project_lock(target):
        needs_recovery = transaction.exists() or is_link(transaction)
        if not needs_recovery:
            read_target(target, selected)
    print("Project:", target)
    print("Proposed install:", ", ".join(selected))
    if needs_recovery:
        print("Approval also starts recovery of an earlier install.")
    print("A scan is not a safety or behavior check. Review the files above before approving.")
    if not sys.stdin.isatty() or input("Type install to confirm, or press Enter to stop: ").strip().casefold() != "install":
        print("Nothing installed.")
        return
    snapshots = {n: tree(results[n][1]) for n in selected}
    with tempfile.TemporaryDirectory(prefix="skill-pack-staging-") as temp:
        project = Path(temp).resolve()
        run(["git", "init", "-q"], project, env)
        run(["npx.cmd" if WINDOWS else "npx", "--yes", "skills@1.10.1", "add", m[1] + "@" + sha,
             "--skill", *selected, "--agent", "codex", "--copy", "--yes"], project, env)
        lock = json.loads((project / "skills-lock.json").read_text())
        staged = project / ".agents" / "skills"
        if lock["version"] != 2 or set(lock["skills"]) != set(selected) or {p.name for p in staged.iterdir()} != set(selected):
            raise ValueError("Installer did not produce the exact selected set")
        for n in selected:
            entry = lock["skills"][n]
            if (entry["commit"] != sha or entry["installMode"] != "copy"
                    or snapshots[n] != tree(staged / n)):
                raise ValueError("Skill differs from the reviewed source: " + n)
        promote(target, staged, lock["skills"], snapshots)
    print("Verified install in:", target)
    print("No skills were run. Use a fresh restricted Codex session to test behavior.")


def cli():
    try:
        return main()
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, EOFError) as error:
        print("Stopped:", str(error), file=sys.stderr)
        return 1
