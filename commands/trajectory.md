---
description: Manage the repo's research trajectory tree (sync, jump, render, outline, progress)
argument-hint: "[sync | status | check | notes | outline | render | progress | jump S<n> | amend <id> | config]"
allowed-tools: Bash, Read, Write, Edit, Grep, Glob
---

Run the `mcts-trajectory` skill against this repo. The CLI lives at
`${CLAUDE_PLUGIN_ROOT}/scripts/trajectory.py` and takes `--repo <path>` (default: cwd).

User request: **$ARGUMENTS**

Interpret it as follows, then follow the skill's canonical procedures:

| Request | Do |
|---|---|
| *(empty)* or `status` | `trajectory status`, then summarise the frontier and any pending proposal |
| `sync` / "sync the tree" | Run the **Commit-Gate Flow**: pick `from_state` by artifact lineage (NOT recency), author the proposal JSON, `propose-sync`, confirm with the user in chat, then `commit` on approval |
| `check` | `trajectory check --all`; fix what it names with the user, amending with a reason |
| `notes` | `trajectory notes` to make the missing `.research` files, then fill them from the record only |
| `outline` | `trajectory outline` and show the ASCII tree |
| `render` | `trajectory render`, then give the user the output path |
| `progress` | `trajectory progress` to refresh `PROGRESS.md` |
| `jump S<n>` | `trajectory jump S<n>`, then **consciously reset your working context** to that snapshot: re-read the listed artifacts and treat later work as a sibling branch |
| `amend <id>` | `trajectory amend <id> --reason "<why>" --set k=v` — ask for the reason if not given |
| `config` | `trajectory config` (add `--list-profiles` / `--init --profile <name>` as asked) |
| `init` | `trajectory init`, then offer `trajectory config --init --profile <software\|ml-research>` if the project isn't ML-shaped |

If `.ai_trajectory.json` doesn't exist yet, say so and offer to `init` rather than erroring out.

Never mutate the tree without an explicit user `y` on the proposal — `commit` is the only write, and it is gated on confirmation.
