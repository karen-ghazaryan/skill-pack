# skill-pack

Screen a public GitHub agent-skill pack in one command, then install a reviewed selection in a fresh local Codex project. No global skills or existing projects are changed.

## Requirements

- Git, Python 3.9 or newer, Node.js with `npx`, and [uv](https://docs.astral.sh/uv/getting-started/installation/) on your PATH.
- A public GitHub repository with a `skills/` directory containing `SKILL.md` files. Packs with other layouts are not supported in this version.
- Network access to fetch the public repository and install the tool dependencies. The first run may download a Python 3.12 runtime through uv. Verified on Apple Silicon macOS; other platforms have not been tested.

## Quick start

```sh
./skill-pack coreyhaines31/marketingskills --scan-only
```

Install a selection from the exact commit you reviewed:

```sh
./skill-pack coreyhaines31/marketingskills@911ac974ec2f6891e99622f6fa4b5233fde86878 \
  --skill copywriting --skill cro
```

Read the report and the selected skills' instructions and referenced files. Type `INSTALL` once to proceed, or press Enter to stop. Without any `--skill` flags, the tool proposes the entire batch that has no low-or-higher findings. `--scan-only` never installs skills. A source without a commit resolves the default branch when you run it; pass `@<full-commit>` to repeat a previous review.

## What happens

1. The tool checks out one commit and scans every discovered skill with [Cisco Skill Scanner](https://github.com/cisco-ai-defense/skill-scanner) (`2.3.3`), without enabling cloud-assisted analysis. It prints the path to the checkout and the JSON report.
2. It withholds skills with findings rated low or higher, and stops if scanner coverage is incomplete, the output is inconsistent, or an explicitly requested skill is withheld.
3. With your approval, it uses [Vercel's Skills CLI](https://github.com/vercel-labs/skills) (`1.10.1`) to copy the approved batch into a new temporary Git project. It verifies the selected names, the pinned commit in `skills-lock.json`, and the installed file contents and executable bits against the reviewed checkout.
4. Open the printed `Verified scratch project` path in a fresh Codex session. Use fake or public inputs with shell networking off and browser and account integrations disconnected. If you want to keep that scratch project, move the entire folder, including `.agents` and `skills-lock.json`, to a persistent location.

## Limits

A scan is a filter, not a safety guarantee. `skill-pack` does not execute skills, test their behavior, verify external dependencies they might request later, or set Codex's runtime permissions. A Markdown-only skill can still tell an agent to read or send information. Review updates as new commits before using them.

The report and scratch project are temporary; the dependency cache stays in `cache/` next to this script. The optional local `uv` binary and the cache are ignored by Git and are not distributed with this repo.

## Tested example

At the pinned example commit, the tool screened 53 skills, withheld three, verified a two-skill scratch install (`copywriting` and `cro`), and refused a direct request for the withheld `conversion-tracking` skill. This tests the installer workflow, not the behavior or safety of the other skills.
