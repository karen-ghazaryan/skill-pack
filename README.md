# skill-pack

Screen a public GitHub agent-skill pack in one command, then install a reviewed selection in the project folder you run the command from. No global skills are changed.

## Quick start

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and make
sure Git is on your PATH. Then run these commands from the project you want to audit:

```sh
uv tool install --python 3.12 "git+https://github.com/karen-ghazaryan/skill-pack.git"
skill-pack audit
```

This works in Windows PowerShell, macOS, and Linux. If Python 3.12 is
unavailable, uv downloads and manages it during setup. The initial install
needs internet access. If `skill-pack` is missing from PATH after installation,
run `uv tool update-shell`, then open a new terminal. For a one-off audit
without installing the command on PATH, run:

```sh
uv tool run --python 3.12 --from "git+https://github.com/karen-ghazaryan/skill-pack.git" skill-pack audit
```

These commands install from the repository's default branch. Append
`@<full-commit>` to the URL to pin a specific revision. The default audit
runs offline once the CLI is installed.

If you already have Python 3.9 or newer, you can also run
`python -m pip install .` from a checkout.

## Screen and install a skill pack

Screening uses Git, uv, and internet access to fetch the source and the scanner
on first use. Installing approved skills also requires Node.js with `npx` on
PATH. The source must be a public GitHub repository with a `skills/` directory
containing `SKILL.md` files.

```sh
skill-pack coreyhaines31/marketingskills --scan-only
```

From your project folder, install a selection from the exact commit you reviewed. Use the installed CLI or the script in your checkout.

```sh
skill-pack coreyhaines31/marketingskills@911ac974ec2f6891e99622f6fa4b5233fde86878 \
  --skill copywriting --skill cro
```

Read the report and the selected skills' instructions and referenced files. Type `install` (any capitalization) once to proceed, or press Enter to stop. Without any `--skill` flags, the tool proposes the entire batch that has no low-or-higher findings. `--scan-only` never installs skills. A source without a commit resolves the default branch when you run it; pass `@<full-commit>` to repeat a previous review.

## Audit installed skills

Run the audit from your project root. It checks `.agents/skills/` for Codex and
`.claude/skills/` for Claude Code, including skills copied by hand and shared
links that point inside the project.

```sh
skill-pack audit
skill-pack audit --agent claude-code --json
skill-pack audit --compare-source
skill-pack audit --scan
```

The default audit works offline and reports recorded pins as unverified.
`--compare-source` fetches supported public GitHub pins and compares the entire
installed bundle. A standalone Claude Code copy remains unmanaged unless it
links to the Codex installation associated with the lockfile. Unmanaged status
means no attributable lock entry was found. It conveys no scan result.
`--scan` requires Cisco `skill-scanner` on PATH. It applies the local static
scanner to temporary copies of the inspected files, outside the project. Scan
findings and integrity results are reported separately.

The command leaves project files unchanged. It reports on project folders and
does not inventory global, plugin, custom, or session-specific skills. Exit 0
means the requested audit completed, even if it found changes or findings.
Exit 2 means some requested evidence could not be inspected or retrieved.

### Companion skill

With the CLI installed on PATH, copy the [companion skill folder](skills/skill-pack-audit)
into `.agents/skills/` for Codex or `.claude/skills/` for Claude Code, then start
a fresh session. Ask “Which agent skills are installed in this project?” The
agent can select the skill automatically for audit requests. For a deterministic
audit, run the CLI directly.

## Verify installed skills

Run verification from the project where you installed the skills.

```sh
skill-pack verify
```

Verification reads `skills-lock.json` and fetches each pinned public GitHub commit into a temporary checkout. It compares file contents and, on macOS and Linux, executable bits in `.agents/skills/` with the pinned source. The report lists missing, changed, and extra files, along with entries it could not verify and installed skills without lock entries. Exit status is 0 when everything matches and 1 if verification finds a discrepancy or cannot complete.

The project and lockfile are read-only during verification. This command needs Git and network access. It checks file integrity against the lockfile pins. The scan and agent behavior tests are separate steps.

## What happens

1. The tool checks out one commit and scans every discovered skill with [Cisco Skill Scanner](https://github.com/cisco-ai-defense/skill-scanner) (`2.3.3`), without enabling cloud-assisted analysis. It prints the path to the checkout and the JSON report.
2. It withholds skills with findings rated low or higher, and stops if scanner coverage is incomplete, the output is inconsistent, or an explicitly requested skill is withheld.
3. With your approval, it uses [Vercel's Skills CLI](https://github.com/vercel-labs/skills) (`1.10.1`) to copy the approved batch into a temporary staging directory. It verifies the selected names, the pinned commit, the file contents, and executable bits against the reviewed checkout before touching your project.
4. It places the verified batch in `.agents/skills/` and merges the entries into your project's `skills-lock.json`. It refuses to overwrite installed or locked skills. Open this same project in a fresh restricted Codex session to test behavior.

After you approve a retry, the installer checks the interrupted transaction and rolls back uncommitted copies that still match its record. If it finds edited copies, unexpected files, or an unverifiable lockfile, it stops and prints where the remaining files were kept. If it detects a lockfile edit while installing, it rolls back its skill copies so you can retry against the updated file. Run other skill installers separately so their lockfile writes do not overlap.

## Limits

A scan is a filter, not a safety guarantee. `skill-pack` does not execute skills, test their behavior, verify external dependencies they might request later, or set Codex's runtime permissions. A Markdown-only skill can still tell an agent to read or send information. Review updates as new commits before using them.

The scan report is temporary. Dependencies are cached in the user's cache directory. The optional local `uv` binary and the cache are ignored by Git and are not distributed with this repo.

## Tested example

In an earlier run at the pinned example commit, the tool screened 53 skills, withheld three, verified a two-skill install in a test project (`copywriting` and `cro`), and refused a direct request for the withheld `conversion-tracking` skill. Later runs with Cisco Skill Scanner 2.3.3 withheld three or four of the same 53 skills. Use the report from your run to decide which skills to review.

## License

[MIT](LICENSE)
