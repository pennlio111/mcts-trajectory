# mcts-trajectory

**Track exploratory work as a tree, not a linear log.**

Research and hard debugging don't advance in a straight line — you try something, it fails, you back up three steps and branch off in a different direction. A chat transcript or a commit log flattens all of that into one sequence, so the branch structure (and every dead end you already paid for) disappears.

This plugin models the work as a **State → Action → Observation** tree with a parallel artifact registry:

- **State `S<n>`** — a snapshot: codebase + config + premise, anchored to a git commit
- **Action `A<n>`** — the hypothesis you're testing or step you're executing from that state
- **Observation `O<n>`** — what actually happened; may spawn a new state
- **Artifact** — a durable deliverable owned by exactly one originating state

You can `jump` back to any earlier state and branch from there. Nothing is overwritten; the abandoned branch stays on the map, labelled as a dead end, so you don't re-run it in three weeks.

Beside the tree it keeps the **roadmap**: the road ahead to the project's north star, as lanes of work whose items are done, active, planned or blocked and depend on one another. A step that moves an item updates it in the same commit, so what was done and what is planned never drift apart.

It is the writing half of a pair. The files it keeps in a repo — the tree, the roadmap, `.research/` notes — are a documented format ([docs/RAW_FORMAT.md](docs/RAW_FORMAT.md), [docs/ROADMAP_FORMAT.md](docs/ROADMAP_FORMAT.md)) that a viewer reads without asking anything of the repo; [research-workbench](https://github.com/pennlio111/research-workbench) is one, and draws every bound repo's tree and roadmap side by side with its papers and notes.

---

## Install

```
/plugin marketplace add pennlio111/mcts-trajectory
/plugin install mcts-trajectory@mcts-trajectory
```

Or, as a user skill that follows a local clone (`git pull` updates it):

```bash
git clone https://github.com/pennlio111/mcts-trajectory.git && mcts-trajectory/scripts/install_skills.sh
```

Then in any repo:

```
/trajectory init
```

Requires Python 3.9+. **No third-party packages** — standard library only.

## Use

Ask in natural language ("sync the tree", "jump to S12", "render the map") or drive the slash command:

```
/trajectory sync        # propose + commit an S→A→O triple
/trajectory outline     # ASCII tree
/trajectory render      # interactive HTML workbench
/trajectory progress    # refresh PROGRESS.md
/trajectory jump S12    # backtrack; reloads that state's context
/trajectory roadmap     # the road to the north star: validate, advise, render
```

A roadmap is started once and then moved item by item, or by the step that moved it:

```bash
trajectory roadmap init --title "The end goal" --metric "how it is measured" --target "what counts"
trajectory roadmap set D1 --lane Data --title "Clean the labels" --status active --why "..." --next "..."
trajectory roadmap set D1 --status done --evidence "2 % label noise, down from 9 %"
```

The CLI is usable on its own, too:

```bash
alias trajectory='python ~/.claude/plugins/.../scripts/trajectory.py'
trajectory status
```

## What you get

**An interactive HTML workbench** (`trajectory render`) with two modes:

- **📜 Overview** — the DAG on a git-trunk spine, click-to-highlight paths, metric sparklines, a filterable Ledger of every experiment grouped by type × result, and a Loose Ends panel
- **🎛 Dev** — an element library of your registered artifacts plus a typed Plan card for composing the next action from formula slots

Run `trajectory serve` and edits made in the UI write straight back to `.ai_trajectory.json`.

**A roadmap page** (`.ai_trajectory/roadmap.html`): lanes of work laid out by dependency, ending at the ★ north star, with what is being resolved now; click an item to trace what it needs and what it unlocks. `trajectory roadmap` and `check` also say what would make it clearer — open work that leads nowhere, an active item with no next step, a roadmap gone stale.

**A `PROGRESS.md` that maintains itself.** Auto-regen sections (status, outline, loose ends) sit between sentinel markers and refresh on every commit; your hand-written sections around them are left alone.

## Profiles

The ontology — which artifact kinds exist, which dirs hold throwaway code, which categories the Ledger groups by, which formulas the Plan card offers — is per-project. Two presets ship:

| Profile | For | Artifact kinds |
|---|---|---|
| `ml-research` *(default)* | train / eval / distill work | `dataset` `model` `adapter` `prompt` `config` `code` |
| `software` | feature / bugfix / refactor work | `code` `config` `schema` `doc` `dataset` `asset` |

```bash
trajectory config --list-profiles
trajectory config --init --profile software
```

Override any preset key in `.ai_trajectory.config.json`:

```json
{
  "profile": "software",
  "categories": ["feature", "bugfix", "infra", "perf"],
  "kind_by_ext": { ".vue": "code" }
}
```

Lists and scalars replace the preset's value; dicts (`kind_by_ext`, `element_categories`, `formulas`, …) merge key-by-key. Add a whole new preset by dropping a JSON file in `profiles/` — no code change.

## Files

Per repo, the tool creates `.ai_trajectory.json` (the tree), `PROGRESS.md` (the companion doc), `.ai_trajectory/` (rendered HTML + pre-destructive-op backups), optionally `.ai_trajectory.config.json`, and under `.research/` the notes a viewer reads and `roadmap.json`.

## Design rules worth knowing

The raw format, field by field, as a viewer reads it: [docs/RAW_FORMAT.md](docs/RAW_FORMAT.md).

Three conventions do most of the work; the skill enforces all of them:

1. **Branch by artifact lineage, not recency.** `from_state` should be the state that owns the assets your action consumes — even if it's far from the frontier. Defaulting to "current state" is what turns a tree back into a list.
2. **Artifacts are inherited only if the action touched them.** List them in the action's `actioned` field. A state's artifact set is not the accumulated history.
3. **Only durable deliverables are artifacts.** Eval numbers go in the observation's `metrics`; logs go in a logs dir; throwaway scripts don't earn a registry entry.

## Caveat

The rendered HTML loads vis-network and web fonts from CDNs, so first view needs network access. Your trajectory data is embedded inline in the file and never leaves the machine.

## License

MIT
