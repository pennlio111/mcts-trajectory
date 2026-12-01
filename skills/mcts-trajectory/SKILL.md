---
name: mcts-trajectory
description: MCTS-style research trajectory manager + UI tree-style dev management workbench. Tracks work as a State→Action→Observation tree (DAG) with a parallel artifact registry, supports backtracking via state jumps, renders a two-mode HTML workbench (📜 Overview for review + 🎛 Dev for composing next actions via typed formula slots), emits an ASCII tree outline, supports cross-branch dependency edges (state→action or state→state) for actions that consume input artifacts from a sibling branch, and ships a paired `PROGRESS.md` companion doc that stays in sync via marker-based auto-regen. Use when the user says "trajectory", "sync the tree", "jump to S<n>", "amend <id>", "render trajectory map", "outline", "progress", "log this experiment branch", "plan next action", or asks for cross-repo experiment/project tracking. The artifact/category/formula ontology is swappable via profiles (`ml-research` default, `software`) pinned in an optional `.ai_trajectory.config.json`. Also keeps the repo's roadmap to its north star (`.research/roadmap.json`: lanes, items, status, dependencies), moved together with the steps that move it — use when the user says "roadmap", "north star", "what's next on the plan". Per-repo state lives in `.ai_trajectory.json` + `PROGRESS.md`; CLI is at `${CLAUDE_PLUGIN_ROOT}/scripts/trajectory.py`.
version: 0.9.0
---

# MCTS Research Trajectory Manager

Models exploratory AI research as a **Tree / DAG**, not a linear log. Prevents context collapse, makes branches/dead-ends/insights visible, and supports explicit backtracking.

## Data Model

Three structural elements + an artifact registry, all in `.ai_trajectory.json` at the repo root:

- **State `S<n>`** — codebase + config + premise snapshot. Anchored to a git commit; lists owned artifacts.
- **Action `A<n>`** — hypothesis being tested or technical step executed from a state. Records commands run.
- **Observation `O<n>`** — empirical result, eval feedback, error, or insight from an action. May spawn a new state.
- **Artifact** — a durable deliverable mapped to its **single originating state**. The valid kinds come from the repo's active **profile** (see below); the default `ml-research` profile allows exactly 6: `dataset` · `model` · `adapter` · `prompt` · `config` · `code`.

Every artifact MUST be registered against a state — no orphan files. Counters (`S`, `A`, `O`) are monotonic; ids never get reused.

**Convention — only durable deliverables are artifacts.** Three cuts:

1. **Only the profile's kinds.** Eval results, logs, charts, reports and notebooks are **not** artifacts. An eval's numbers belong in the **observation's `metrics`**, not the registry; logs belong in a logs dir; a write-up belongs in a `dev_doc` pointer, not an artifact.
2. **No process logs.** Per-run output files belong next to the action's `commands`, not in the registry.
3. **No throwaway code.** `kind: code` under the profile's transient prefixes (default `scripts/`, `notebooks/`, `tmp/`, `experimental/`) is utility / one-off code — it shouldn't earn a registry entry. Register **permanent code** only. Run `trajectory config` to see both lists for the current repo.

Enforced at three surfaces:
- `propose-sync` silently drops any artifact whose (declared or inferred) kind is not in the profile, and `kind: code` under the transient prefixes (stderr notes list what was dropped). Override the transient-code cut with `--keep-scripts`.
- `register-artifact` refuses a non-deliverable kind; it also refuses `kind: code` under the transient prefixes (override with `--allow-script-code`).
- `commit` refuses to write a non-root state that would own **no** valid-kind artifact (Rule 1, below). `validate` errors on the same; pass `--allow-legacy-kinds` to inspect an un-migrated tree.

## Profiles — adapting the ontology to the project

Which artifact kinds exist, which dirs hold throwaway code, which `cat:` values the Ledger groups by, and which formulas the Dev-mode Plan card offers are all **per-project**. They come from a profile, optionally pinned by `.ai_trajectory.config.json` at the repo root.

| Profile | For | Artifact kinds |
|---|---|---|
| `ml-research` *(default)* | train / eval / distill work | `dataset` `model` `adapter` `prompt` `config` `code` |
| `software` | feature / bugfix / refactor work | `code` `config` `schema` `doc` `dataset` `asset` |

```bash
trajectory config --list-profiles    # what's installed
trajectory config                    # what THIS repo resolves to
trajectory config --init --profile software
```

With no config file the default `ml-research` profile applies, so existing repos behave exactly as before. To customise, write `.ai_trajectory.config.json`:

```json
{
  "profile": "software",
  "categories": ["feature", "bugfix", "infra", "perf"],
  "transient_code_prefixes": ["sandbox/", "tmp/"],
  "kind_by_ext": { ".vue": "code" }
}
```

Resolution is **profile → repo overrides**. Lists and scalars replace the profile's value; dict-valued keys (`kind_by_ext`, `element_categories`, `synthetic_literals`, `kind_sub_icon`, `formulas`) merge key-by-key, so you can add one extension or one formula without restating the preset. Add a new preset by dropping a JSON file into the plugin's `profiles/` directory — no code change needed.

## Command Surface

Invoke via:

    python ${CLAUDE_PLUGIN_ROOT}/scripts/trajectory.py <cmd> [--repo <path>]

Or alias `trajectory` to that command in your shell.

| Command | Purpose | Status |
|---|---|---|
| `init` | Create `.ai_trajectory.json` with root S0 anchored to HEAD | ✅ |
| `status` | Print current state, totals, pending status | ✅ |
| `config` | Show the repo's resolved ontology profile; `--list-profiles`, `--init --profile <name>`, `--show-json` | ✅ |
| `validate` | Schema + cross-reference integrity check | ✅ |
| `check [--all]` | Will this repo load and read right in a viewer that has only its files: branch points, one observation a step, dates, `current_state`, `.research/project.json` (board, refs, notes, links) and `.research/roadmap.json` (ids, statuses, dependencies, cycles; `--all` adds roadmap advice). Exit 1 on a problem. Run it at the end of a session and before committing the file to git | ✅ |
| `notes` | Make the missing `.research` files (project.json, decisions, reflection, ideas) in the form a viewer reads. Overwrites nothing | ✅ |
| `roadmap [init \| set <ID>] [--check]` | The road to the north star in `.research/roadmap.json`: `init --title --metric --target --lanes` starts one; `set <ID> --status/--evidence/--next/--why/--depends/--ref/--star` moves or adds an item (validated, written in the file's own indent, `updated` bumped); bare `roadmap` validates, prints active/blocked items and advice, and renders `.ai_trajectory/roadmap.html` | ✅ |
| `show <id>` | Dump a single node (state/action/observation/artifact) | ✅ |
| `propose-sync --from-json -` | Stage an `S→A→O` triple in `.ai_trajectory.pending.json` | ✅ |
| `propose-sync --template` | Print a fillable proposal JSON template | ✅ |
| `pending` | Print the pending proposal | ✅ |
| `discard` | Delete the pending proposal | ✅ |
| `commit` | Apply pending → atomic tree update | ✅ |
| `jump <S_id>` / `jump --list` | Move pointer; print artifact-reload context | ✅ |
| `amend <id> --reason ... --set k=v` | Edit a committed node; original preserved in `amend_history` | ✅ |
| `register-artifact <path>` | Link a file to current state (out-of-band) | ✅ |
| `render [--out PATH]` | Write `.ai_trajectory/trajectory_map.html` (vis-network + Tailwind). Auto-refires on `commit`/`amend` if the HTML already exists | ✅ |
| `outline [--out PATH]` | Print the trajectory as an ASCII tree (state markers, action glyphs, verdict glyphs, ⚠/?/artifact-count badges). Same content as the in-UI 📋 Outline panel. | ✅ |
| `progress` | Create or refresh `PROGRESS.md` at repo root — paired companion doc with auto-regen STATUS / OUTLINE / LOOSE_ENDS sections (between sentinel `<!-- TRAJECTORY:*:START -->` markers) plus manual sections (pitch, recent findings). Auto-refires on commit/amend if file exists. | ✅ |
| `serve [--port 5050]` | Run a local HTTP server so the rendered HTML map can persist UI edits directly to `.ai_trajectory.json` via POST `/api/amend`. Without this server, the UI falls back to a localStorage overlay + CLI-export workflow. Open the URL it prints (auto-opens by default) and any ✎ edit you make is written to disk immediately. | ✅ |

## Granularity Rule (HOW CLAUDE USES THIS SKILL)

Two-tier logging:

1. **Passive buffer (in conversation)** — Claude tracks micro-steps (syntax fixes, terminal typos, exploratory greps) implicitly. These do NOT touch `.ai_trajectory.json`.
2. **Commit points (tree writes)** — When a major action resolves OR the user requests sync, Claude proposes the update explicitly in chat, then runs `propose-sync` → user accepts → `commit`. Only `commit` mutates the tree.

## Default companion: `PROGRESS.md`

`trajectory init` creates BOTH:

1. `.ai_trajectory.json` — the structured tree (states / actions / observations / artifacts)
2. `PROGRESS.md` at the repo root — a Markdown progress-tracker doc with:
   - **Manual sections** the user writes themselves (project pitch, recent notable findings)
   - **Auto-regen sections** between `<!-- TRAJECTORY:*:START --> ... :END -->` markers:
     - `STATUS` — counts + current frontier + last-update timestamp
     - `OUTLINE` — the ASCII tree
     - `LOOSE_ENDS` — frontier / pending / open questions / known issues / parked

Every `commit` or `amend` refreshes PROGRESS.md if it exists (alongside the HTML re-render). Run `trajectory progress` to force a manual refresh.

This means every project that starts with this skill ships with BOTH the structured tree and a human-readable companion that stays in sync.

### Dev-doc integration (additional surfaces)

If you want the outline elsewhere too (a daily log, a finding writeup, a commit message), pipe it via:

```bash
python ${CLAUDE_PLUGIN_ROOT}/scripts/trajectory.py outline
# or
trajectory outline --out docs/daily/2026-05-25_tree.txt
```

The outline is also viewable in the rendered HTML map via the **📋 Outline** button in the top toolbar (available in both Overview and Dev modes).

## Brief + Map (landing view)

`render` (and every auto re-render on commit/amend) also writes `.ai_trajectory/index.html`, which `serve` opens at `/`. It has two tabs that share one vocabulary, one legend, one filter and one selection:

- **Colour = the action's outcome** (its observation verdict): ★ worked · ◆ insight · · neutral · ✗ failed · … pending. Success and failure belong to actions, not states.
- **State marker = lifecycle**: ○ open · ● kept (status `success`) · ◌ parked (`paused`) · grey abandoned (`dead_end`).
- **Filter** (both tabs): *Open* (paths that reach an open state) · *Worked* (paths through a worked action) · *All*.

**Brief**: goal (from `## Project pitch` in PROGRESS.md) and Now (current state, its result, `Next:` line, issues). Then *Next up* (open leaves), *Trail* (root → selected, with the other branches tried at each step), a git-style S→A→O *Tree* that only indents at forks, *Failed tries*, and *Open questions*.

**Map**: a left-to-right graph. Each card is one step (the action that produced it, then the state, then the result). The trail to the selected state is highlighted. Cross-link edges (amber dotted) show which artifacts an action reused. You can fold a card by double-clicking it, and filter by category.

Clicking a state anywhere opens the same drawer: Action → Result → State, open issues and questions, what was tried from here, and artifacts. Under `serve` the drawer can set the state's lifecycle. Deep links are `#S12` and `#map/S12`, and the classic vis-network page stays at `trajectory_map.html` ("Workbench", which has Dev mode and the ledger).

End a state summary with a `- Next: ...` bullet when there is a next step, so the Brief can show it.

## Roadmap to north star (forward view)

The tree records what was DONE; the roadmap is the whole plan towards the goal, in `.research/roadmap.json`. Full
format and rules: `${CLAUDE_PLUGIN_ROOT}/docs/ROADMAP_FORMAT.md`. Viewers (the research workbench's Track › Roadmap,
`.ai_trajectory/roadmap.html`) only read it, so write it here, through the CLI:

```bash
trajectory roadmap init --title "<the end goal>" --metric "<how measured>" --target "<what counts>" --lanes "A,B,C"
trajectory roadmap set D1 --lane Data --title "<a few words>" --status active --why "<link to the star>" --next "<step>"
trajectory roadmap set M1 --lane Data --title "<milestone>" --kind milestone --depends D1 --star
trajectory roadmap            # validate, list active/blocked, print advice, render roadmap.html
```

**Move it with the step.** When a step advances, finishes, blocks or kills a roadmap item, put a `roadmap` block in the
proposal — `{"item": "D1", "status": "done", "evidence": "<what the step showed>", "next": "<...>"}` — and `commit`
applies both together: the item takes the new step as a ref and `updated` moves. An unknown item or status refuses the
step before anything is written. If several steps go by without touching the roadmap, `commit` says so.

What keeps the picture clean (`roadmap` and `check --all` print anything that breaks these; the workbench shows the same):
one north star with a metric and a target; 4–8 lanes; every open item leads to the north star through `depends`
(usually via a milestone named with `--star`), or is parked; every `active` item has a `next` and every open item a
`why`; `blocked` says by what and what would unblock it; `rejected` keeps the evidence that killed it. Ask the user for
the north star's metric and target rather than inventing them, and change the plan's content (what depends on what,
what is parked) only with their say.

## UI overview (rendered map)

The HTML output (`.ai_trajectory/trajectory_map.html`, auto-rerendered on commit/amend if present) is a two-mode workbench. Mode toggle is at the top; the same DAG stays visible in both modes — the difference is the side panel.

The DAG follows a **git-trunk aesthetic**: the active path runs as a vertical spine at x=0 (thicker neutral-gray edges); off-trunk branches lean off to the side. State nodes are color-coded by status (default · success · paused · dead_end). Hover does NOT change shape or border weight — only click highlights a path.

**Branch arrangement** is switchable via the segmented control in the top toolbar (choice persists in `localStorage`, key `traj_layout_mode`):
- **⇄ Balanced** (default) — off-trunk subtrees alternate sides down the spine, producing a centered fishbone that uses screen width evenly. Best for trees with many branches.
- **→ Right** — every branch leans right (the classic git-trunk look).
- **← Left** — mirror of Right; every branch leans left.

Switching modes re-flows around the current active leaf and re-fits the view; edge curls flip per side so each branch's curve always opens away from the spine.

Edges come in three styles:
- **solid gray** — structural (state→action, action→next state); native parent-action lineage
- **dotted gray** — evidence trail (action→observation→next state); the causal contribution
- **solid amber** — cross-link (sibling-branch dependency); see "Cross-link edges" section below

**Top toolbar** (right side, all toggle-on-demand to keep the canvas uncluttered):

- **⇄ Balanced · → Right · ← Left** — branch-arrangement segmented control (see "Branch arrangement" above)
- **📋 Outline** — overlays the ASCII tree (same content as the `outline` CLI)
- **🗂 Legend** — pops up the status / kind / verdict legend
- **⚠ Loose Ends** — floating panel: frontier · pending decisions · open questions · known issues · parked insights
- **📊 Ledger** — filterable experiment table: every milestone as a row, grouped by **type** (from a `cat:*` tag) × **result** (working / dead-end / ties-baseline / parked / insight, derived from status + observation verdict). Rollup matrix + type/result filter chips + search — one place to scan *"what did we try, did it work."* Built live from the embedded data; categorize new states with a `cat:<type>` tag (see Commit-Gate step 0c).

### 📜 Overview mode — read the trajectory

- Click any node → **Detail panel** with metadata + ✎ inline edit
- Click → **path highlight**: dims everything off the dev path through the clicked node (nodes AND edges fade to ~18% opacity)
- **Metric trend sparklines** in the state detail when ≥2 observations on the path share a `primary_metric.name`
- Each artifact row carries a **quick-link** (`cursor://file/...` when available, plain path otherwise) so files open straight in the editor
- Summary text renders as bullet-point markdown for readability

### 🎛 Dev mode — compose the next action

The canvas gets a subtle **write-mode tint** so it's obvious you're in edit territory. Side panel becomes:

- **Element Library** (left) — every artifact, grouped by category: `data` · `eval_data` · `base_model` · `adapter` · `api_model` · `recipe` (`config`) · `tools` (`code`, e.g. harness modules) · `prompt` · `hardware`. All items are draggable, with `[Sn]` state-index chips. Synthetic literals with no underlying file (`api_model`, `hardware`) are listed under their category. (There is no `output` category — eval results / logs / charts / reports are not artifacts; eval numbers live in observation metrics.)
  - **Library filter on state click** — clicking a state node in Dev mode filters the Library to only that state's artifact kinds, so you can quickly see what's available to compose with at each branch point
- **Plan card** (right) — typed formula picker. The available formulas come from the active profile (`trajectory config` lists them):
  - `ml-research`: `training_flow` · `eval_flow` · `data_inspection` · `data_cleaning` · `distillation`
  - `software`: `implement_feature` · `bugfix` · `refactor` · `schema_migration` · `perf_tuning` · `dependency_upgrade`
- **Slot dropzones** are typed by element category. Required slots are solid; **optional slots are faded** and don't block generation.
- **Notes** textarea (free text) below the slots, for anything that doesn't fit a typed slot.
- **⚡ Generate Prompt** button — walks the composition and produces a structured Markdown prompt for execution. Phase 3 will close the loop via `trajectory serve` to execute and auto-commit the next S→A→O triple.

### Persistence model

- Without `trajectory serve` running, UI ✎ edits go into a **browser localStorage overlay** (per-repo key). The CLI can export the overlay back into `.ai_trajectory.json`.
- With `trajectory serve` running, the UI persists every edit directly to disk via `POST /api/amend`. Open the URL it prints — every ✎ is written immediately.

## Cross-link edges (sibling-branch dependencies)

Each state has exactly one `parent_action` — the trajectory is a tree, not a multigraph. But actions frequently consume **input artifacts from a sibling branch**. For example: an action that rebuilds a corpus (parent = S14, the corpus-pipeline state) might also depend on a rewritten harness landed at S16 on a different branch. A single `parent_action` can't express that second dependency.

**Solution: cross-link edges in the `edges` array.**

Add an entry of form `{"from": "S<n>", "to": "A<m>", "kind": "transitions"}` (or `"to": "S<m>"` for state-to-state) directly to `.ai_trajectory.json`. The renderer draws these as **solid amber** lines — distinct color from the gray structural lineage, same line style (cross-links ARE structural, just from a different branch).

| Edge form | Meaning | When to use |
|---|---|---|
| `S<n> → A<m>` | Action `A<m>` consumes an input artifact from state `S<n>` | Most common — an action uses code/data from a sibling state |
| `S<n> → S<m>` | State `S<m>` is conceptually derived from two parents | Rare — true semantic merge across branches |

Prefer `S → A` (action-targeted) over `S → S` (state-targeted): the dependency belongs to the *action* that does the work, not to the resulting state. When you find yourself wanting the title of an action to say "<work> against the <other branch> fix," instead leave the title focused on the work and add a cross-link edge to express the dependency.

Both ends must already exist in the tree. The renderer ignores cross-link edges that duplicate the native parent-action lineage (so you can't accidentally double-draw structural lines).

Schema currently uses `kind: "transitions"` for these (no dedicated `depends_on` kind in the enum). The semantic is conveyed visually by the color and by the title tooltip ("cross-link: S16 → A17 (depends-on)").

## The Commit-Gate Flow (canonical)

When Claude reaches a commit point, it should:

**0. Choose the branch point (`from_state`) by ARTIFACT lineage, not by recency.** Do NOT reflexively set `from_state = current_state` — that grows a single linear thread and defeats the whole point of a tree. Ask: *which existing state owns the assets this work actually builds on* (the model / corpus / verifier / data it consumes)? Branch the new action from **that** state, even if it's far from the frontier. If the work draws on assets from several states, pick the most-central one as `from_state` and express the rest as **cross-link edges** (list them in `actioned`, add the amber `S→A` edge). Tell-tale that you branched wrong: the action `actioned`s artifacts owned by a node that is **not an ancestor** of your chosen `from_state` (commit will hint a cross-link — heed it, or re-anchor `from_state`).

> Worked example of the failure: a finding was committed as a node off S51 (whatever happened to be the frontier) when the assets it actually consumed — a verifier module, a training corpus, the models built from them — are **all owned by S30**. That default-append built an 8-node linear spine (S44→…→S52) that hid the real branch structure. Fix: branch from S30 (or, once committed, add cross-link `S30→A53`). Before every `propose-sync`, name the asset-owning state and branch from it.

**0-bis. After a failed step, go back to the state before it (enforced).** Think SARSA: a step is (s, a, r, s′). If the action failed and made nothing, **s′ = s**, so the next action starts from s, however much was learned. The CLI holds this when you log:

- A `dead_end` step does **not** advance `current_state`. Leave `from_state` out and the proposal starts from the last state that held.
- A `dead_end` step that registers no artifact may not create a state: set `new_state: null`, and keep the lesson in `observation.summary` and `open_questions`.
- Starting from a failed step's state is **refused** unless the action uses something that step made: list the artifact in `action.actioned` (register it on the failed step if it should have been), or name it in `action.builds_on` when it cannot be an artifact.
- If a step **changed** a file that is already registered, list the path in `artifacts` again: the step is recorded in the artifact's `modified_at`, and later work on that version counts as using it. Leaving it out makes the change invisible.
- Put states you only **learned from** in `action.informed_by: ["S10"]`. The lesson stays on the map as a dashed link instead of a false parent.
- An explicit earlier `from_state` is normal branching and needs no flag. Links to artifacts of other branches are drawn by themselves.
- If a step is marked `dead_end` later, `amend` lists what hangs off it; move those with `amend <A> --set from_state=<S> --reason …`.

Do not add a `builds_on` just to get past the refusal: say what is really used, or branch from the state it names.

**0-ter. Write it so it reads right somewhere else.** Viewers have only these files. The full format is in `${CLAUDE_PLUGIN_ROOT}/docs/RAW_FORMAT.md`; read it before backfilling a repo or editing these files by hand. What is forgotten most:

- **Verdict is about the idea, status about the line.** `dead_end` as a verdict means the idea failed. When a result is withdrawn later, amend its verdict.
- **Logging later than it happened?** Set `action.happened` (`{"at": "2026-11-04", "to"?, "note"?}`) from a record that gives the date. Several steps logged in one go without it cannot be told apart in time. Do not invent a date.
- **A number that matters goes in `primary_metric`**, with `unit` and `higher_is_better`, under the same name each time. That is what a gain is read from.
- **One observation a step.** A state needs the observation that leads to it.
- **Notes are dated with ISO dates**: in the heading (`## Test 4 (2026-11-04)`), the first cell of a row, or the start of a list item. `decisions.md` has the columns Date and Decision. A finding worth a line in the log is dated; a date inside a sentence is not read.

**0-quater. At the end of a session, in this order:** log the results (with the user's yes), each with its `roadmap` block when it moved an item; update `.research/roadmap.json` for anything else that changed (`trajectory roadmap set`); update `.research/project.json` (focus, board, `updated`), `decisions.md` if the direction changed, `ideas.md` (an idea leaves it when its test is a step) and the ledger; run `check --all`; fix what it names; then commit `.ai_trajectory.json`, `PROGRESS.md` and `.research/` to git by name.

**0-quinquies. Sub-projects (research-log/1.2).** Work with its own board and line of steps inside a project goes in a sub-folder (≤2 deep, not hidden/outputs/data/third_party) with its own record: `trajectory --repo <folder> init`, `trajectory --repo <folder> notes`, then set `"parent": "<parent name or key>"` in `<folder>/.research/project.json`. Log every step of it with `--repo <folder>`; log ONE step in the parent's trajectory when it opens (from the state that owns what it uses, verdict `insight`, no new state). `check` in the folder verifies the parent name. Once committed on the bound branch ("landed"), the workbench adopts and nests it with nothing run by hand; a pre-commit hook (`scripts/hooks/pre-commit` in the repo) runs `check` on the root and every sub-project.

**0a. Artifact inheritance is actioned-only.** A state's artifact blocks are the *relevant, key* inputs/outputs of the step that created it — NOT the whole accumulated history. Three rules:

- **Rule 1 — every non-root state owns ≥1 valid-kind artifact** (one of the 6 kinds). The root S0 is exempt. `commit` and `validate` enforce this hard.
- **Rule 2 — inherit only what the action actioned.** A parent artifact flows to the child *only if the action operated on it* (read it, trained on it, fine-tuned it, ran it). List those ids in the action's **`actioned`** field. If parent `S_{n-1}` owns `{a1, a2, a3}` and `A_n` only used `a3`, then `S_n` inherits `a3` alone — `a1`/`a2` do not carry.
- **Rule 3 — a state owns what its action produced.** New artifacts the action created (`proposal.artifacts`) belong to `S_n`, whether or not anything was inherited. "Modify an existing artifact" = register a new versioned artifact here (Rule 3); the prior version stays on the parent.

So `S_n.artifacts = (parent/sibling artifacts in A_n.actioned)  ∪  (artifacts A_n produced)`.

Procedure when authoring a `sync_proposal`:

1. Put the artifact ids the action operated on in `action.actioned` (these are inherited automatically at commit).
2. Put newly-created artifacts in `proposal.artifacts` (Rule 3).
3. That's it — `commit` seeds `S_n.artifacts` from `actioned` then appends produced. Do NOT re-list the parent's whole artifact set; carrying forward unchanged-but-unused artifacts is exactly the bloat this model removes.

If an `actioned` id comes from a **sibling branch** (a state that isn't an ancestor of `from_state`), commit adds the amber **cross-link edge** `{"from": "S_src", "to": "A_n", "kind": "transitions"}` so the dependency is visible.

Concrete failure mode (2026-05-28, now structurally prevented): committing a state with zero artifacts is refused outright — either declare what the action `actioned` (Rule 2) or what it produced (Rule 3), or set `new_state` to null if the step produced nothing (model it as a `decision`-kind action).

**0b. Write CONCISE text — and only about state-transition / artifact-changing work.** Trajectory blocks render in narrow boxes on the canvas (≤230px wide, 2-line cap practical) AND the side detail panel renders summaries as bullets. The trajectory is NOT a session changelog — it's a record of **what changed in the state**. Default to:

- **Titles** (`action.title`, `observation.title`, `new_state.title`): 2-6 words, ≤60 chars. Treat the title like a git-commit subject — the *what*, not the *why* or *how*. Move all detail to `summary`/`hypothesis`. NEVER stack parenthetical lists in the title — that's a summary signal disguised as a title.
- **Summaries / hypotheses** (`action.hypothesis`, `observation.summary`, `new_state.summary`): always `\n`-separated bullets starting with `- `. The detail panel auto-renders bullets as `<ul>`. Each bullet is one fact / one decision / one consequence — not a sub-paragraph. Aim for 3-6 bullets max; if you need more, split into two actions.
- **Avoid prose walls.** A summary that reads like a commit body (multi-sentence prose) is a sign the proposal is too coarse — break it into smaller actions.
- **Cut the laundry list.** If you did 5 things in a session and only 1 changed the state's premise / artifacts, the trajectory entry is about that 1. The other 4 belong in the session reply, the commit message, or memory — not the tree. Rule of thumb: if removing a bullet wouldn't change which state someone jumps to later, it shouldn't be in the block.
  - Belongs in the tree: harness/engine logic changes, corpus rebuilds, adapter trains, eval runs, new artifact registrations, premise reframes.
  - Does NOT belong in the tree: UI polish, debug-log cleanup, console-spam strips, comment fixes, file renames without behavior change, test-string updates, doc edits.

Good vs. bad examples:

| Field | Bad (laundry list / prose / overloaded) | Good (state-transition-focused / bulleted) |
|---|---|---|
| action.title | `"7th pass: tenpai-ukeire outs + UI labeling polish (leverage_opp_dingque, unified self-kong modal, debug spam strip)"` | `"Tenpai-ukeire outs fix"` |
| observation.summary | `"Updated 841 rows across both files. Outs delta histogram bulk at +1..+8 with long tail to +95. Also rebuilt frontend; removed 30 console.log lines; unified self-kong modal..."` | `"- 841 v5 rows re-derived\n- Δ outs: bulk +1..+8, tail +95\n- ~⅓ of rows re-ranked"` |
| new_state.title | `"v5 corpus tenpai-outs corrected (7th pass); labeling UI production-clean"` | `"v5 corpus 7-pass stable"` |

**0c. Tag the new state's category so the 📊 Ledger stays current (every wrap-up).** The Ledger groups each milestone by an experiment **type** read from a `cat:<type>` tag on the state, and by a **result** derived from its status + observation verdict. So every `new_state.tags` MUST include exactly one `cat:<type>` — pick from the active profile's vocabulary (`trajectory config` prints it; `ml-research` ships `infra` · `data` · `prompt` · `sft` · `tool` · `verif` · `phi` · `rl` · `agent`, `software` ships `feature` · `bugfix` · `refactor` · `perf` · `infra` · `test` · `docs` · `security` · `deps` · `dx`). To see what a repo already uses: `grep -o 'cat:[a-z]*' .ai_trajectory.json | sort -u`. Also add `res:tie` when the result *ties a baseline* (neither a clean success nor a dead-end — the rules can't infer "tie" from status/verdict alone). **Both the UI tree AND the Ledger re-render automatically on commit/amend** (the Ledger is a tab inside the map, built live from the embedded data) — the `cat:` tag is the one manual step that keeps the Ledger accurate. Untagged states fall to the "other" bucket. When amending status/verdict, the Ledger's working/dead/parked classification updates for free on the next render.

**Hours spent (optional, at wrap-up).** If the time a step took was measured or noted, put it in `action.spent`: `{"human_h": 3, "agent_h": 1, "machine_h": 12}`. `human_h` is people's time (labelling, reviewing, deciding); `agent_h` is agents' time; `machine_h` is device time of runs, summed. Leave out a key that was not recorded, and the whole field if neither was; `0` means none was spent. Ask the user for their hours rather than guessing, and never back-fill an old step from memory. (`effort` on an action, where it appears, is an estimate made beforehand, and a different thing.)

**1. Build the proposal payload as JSON.** Use this shape:

```json
{
  "kind": "sync_proposal",
  "from_state": "S4",
  "action": {
    "title": "4-bit quantization on the SFT v3 adapter",
    "hypothesis": "VRAM drops ~40% with acceptable PPL loss",
    "commands": ["python quantize.py --bits 4 --in adapter.bin --out q4.gguf"],
    "actioned": ["adapter_model_5a9f3096"],
    "informed_by": [],
    "spent": { "human_h": 0.5, "machine_h": 2 },
    "tags": ["quant"]
  },
  "observation": {
    "title": "VRAM −40%, PPL +0.2",
    "summary": "Memory: 13.7→8.2 GB; PPL on holdout: 5.41→5.61. Inference latency unchanged.",
    "metrics": { "vram_gb": 8.2, "ppl_delta": 0.2, "latency_ms": 312 },
    "primary_metric": { "name": "vram_gb", "value": 8.2, "unit": "GB", "higher_is_better": false },
    "verdict": "neutral"
  },
  "new_state": {
    "title": "SFT v3 + Q4 quantized",
    "summary": "Same training, post-hoc Q4 quantization.",
    "status": "default",
    "tags": ["cat:sft", "quant", "v3"]
  },
  "artifacts": [
    { "path": "outputs/q4_adapter.gguf", "kind": "model", "description": "Q4 quantized SFT v3" }
  ]
}
```

Here `S5` ends up owning `adapter_model_5a9f3096` (inherited via `actioned`, Rule 2) plus the new `q4_adapter.gguf` model (produced, Rule 3). Set `new_state` to `null` if the observation doesn't spawn a new state (a measurement that doesn't change the snapshot). Set `artifacts` to `[]` if none were produced — but then `action.actioned` must be non-empty, or `commit` refuses the state (Rule 1).

**2. Stage the proposal:**

```bash
cat <<'JSON' | python ${CLAUDE_PLUGIN_ROOT}/scripts/trajectory.py propose-sync --from-json -
{... the JSON above ...}
JSON
```

**3. Confirm in chat with the user:**

> I propose updating the tree:
>   **State [S4: SFT v3]** → **Action [A5: 4-bit quantization]** → **Observation [O5: VRAM −40%, PPL +0.2]** → **New State [S5: SFT v3 + Q4 quantized]**
>   New artifacts: `outputs/q4_adapter.gguf` (model) · inherited (actioned): `adapter_model_5a9f3096`
>
> Accept summary to update tree? (y/n)

**4. On `y` → commit. On `n` → discard:**

```bash
python ${CLAUDE_PLUGIN_ROOT}/scripts/trajectory.py commit
# or
python ${CLAUDE_PLUGIN_ROOT}/scripts/trajectory.py discard
```

The id allocation (`A5`, `O5`, `S5`) happens at commit time using the monotonic counters — Claude does NOT pre-assign ids in the proposal.

## State Navigation (Backtracking)

When the user runs `trajectory jump S2`:

1. The CLI updates `current_state` to `S2`.
2. It prints a **RELOAD CONTEXT** block — title, status, summary, git commit (with checkout hint), registered artifacts, and the path-from-root chain.
3. **Claude must consciously reset its working context** to that snapshot before proposing the next action: re-read the artifacts listed, mentally pin to the recorded git commit, and treat any prior work after S2 as a sibling branch (not the current line).
4. The next `propose-sync` from S2 creates a NEW branch (`A_new` with `from_state: S2`), not an overwrite of any prior A.

To list all states for browsing: `trajectory jump --list`.

## Drift Protection

If the tree moves on after a proposal is staged (a jump, another commit), `commit` refuses by default, because `current_state` is no longer what it was when the proposal was written. A `from_state` that differs from `current_state` is not drift. Options:

- Discard + re-author the proposal from the new state, OR
- `trajectory commit --allow-drift` if its `from_state` still holds.

## Immutability + Amendments

Committed nodes are read-only. The only way to edit them is `trajectory amend <id> --reason "<why>" --set field=value` (repeatable). The prior version of the node is snapshotted into `amend_history` and a self-loop `amends` edge is logged. Structural fields (`id`, `type`, `created_at`, `parent_action`, `from_action`, `leads_to_state`, `originating_state`, `amend_history`) cannot be amended — for those, branch a new node. An action's `from_state` can be, to correct a wrong branch point; the same rule applies.

## Semantic Status (for rendering & decision-making)

**State status** (`status` field, one per state) is intentionally minimal — four values:

| Status | Color | Meaning |
|---|---|---|
| `default` | neutral gray | Ordinary historical node — no judgment |
| `success` | green | Promoted/blessed node on the active path |
| `paused` | amber | Work parked here; may resume later |
| `dead_end` | red | Abandoned branch — don't pick up from here |

**Action kind** (`kind` field on actions, optional) — `implementation` (default: code/model/data work executed) or `decision` (a judgement/choice such as a track switch or strategy pick — not itself an implementation step).

**Observation verdict** (`verdict` field on observations, optional) — `success`, `dead_end`, `insight`, `neutral`, or `pending`.

Verdicts and state statuses are independent: an observation can have `verdict: insight` while the new state it spawns has `status: default`.

## Schema

See `schema/trajectory.schema.json`. `trajectory validate` runs hand-rolled checks that mirror the schema (no external `jsonschema` dependency).

## Files in This Plugin

```
mcts-trajectory/
├── .claude-plugin/
│   ├── plugin.json                       # plugin manifest
│   └── marketplace.json                  # single-plugin marketplace
├── skills/mcts-trajectory/SKILL.md       # this file
├── commands/trajectory.md                # /trajectory slash command
├── scripts/trajectory.py                 # CLI entry point (stdlib only)
├── profiles/
│   ├── ml-research.json                  # default ontology preset
│   └── software.json                     # generic software-project preset
├── schema/trajectory.schema.json         # JSON Schema for .ai_trajectory.json
├── templates/trajectory_map.html.tmpl    # HTML workbench render template
└── examples/example_trajectory.json      # reference structure
```

Per-repo files the tool creates: `.ai_trajectory.json` · `PROGRESS.md` · optional `.ai_trajectory.config.json` · `.ai_trajectory/` (rendered HTML + backups).

**Offline note:** the rendered HTML pulls vis-network and web fonts from CDNs. It needs network access on first view; the trajectory data itself is embedded inline and never leaves the machine.
