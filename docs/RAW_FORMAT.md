# What a repo writes, so a viewer can read it right

A viewer (the research workbench, or anything else) has only the repo's files. This is what each part means to it, and
what it cannot show when a part is missing. `trajectory check` tests all of it; `check --all` adds what is legal and
reads badly. Fields are in `schema/trajectory.schema.json`; which files exist and who writes them is the research log
standard (`research-log/1`, any 1.x).

## `.ai_trajectory.json`

### One step

A step is one action, one observation, and at most one state it reached.

| Field | Means | Without it |
|---|---|---|
| `action.from_state` | The state that owns what the action used. Not the latest one | The line drawn is false |
| `action.actioned` | Artifacts it used | Its branch point cannot be checked |
| `action.informed_by` (proposal) | States it only learned from. Becomes an edge `S → A`, kind `transitions`, note `informed by` | The lesson becomes a parent, or is lost |
| `action.builds_on` | In words, what it uses from a failed step that cannot be an artifact | Starting there is refused |
| `action.happened` | `{at, to?, note?}`: when it was done, if it is logged later. `YYYY-MM`, `YYYY-MM-DD` or an ISO time; `note` says how sure. Two separate days go in the note, not in `to` | It is placed at the moment it was logged, and shown as "logged" when others share that moment |
| `action.spent` | `{human_h, agent_h, machine_h}`, hours, each optional. Measured or noted. Missing is not recorded; 0 is none | Shown as not recorded, never as zero |
| `observation.title` | The result in one line, with its number | A step with no result |
| `observation.verdict` | What the result says of the **idea** (below) | Neutral |
| `observation.primary_metric` | `{name, value, unit, higher_is_better}`. Same `name` **and** `unit` along a line are compared | No gain can be read |
| `observation.leads_to_state` | The state reached; its `parent_action` is this action | A state from nowhere |
| `artifact.originating_state`, `modified_at` | Where a path was first registered, and which states' steps changed it since. List a changed path in `artifacts` again | Later work on it looks like it used nothing |

### Verdicts and statuses are two questions

- **Verdict** (observation): did the idea hold? `success`, `insight`, `neutral`, `dead_end` (it failed), `pending`.
- **Status** (state): is the line still worked on? `default`, `success`, `paused`, `dead_end`. A `paused` or `dead_end`
  state has no actions after it; when work resumes there, set it to `default`.

A viewer shows a failed idea as **ruled out** when something that did not fail came of it, and as a **dead end** where
the line stopped. Nobody writes that; it follows from the branch points, so they have to be right.

When a result is withdrawn later, amend its verdict. Do not leave `success` on it with the retraction in a note.

### After a failed step

(s, a, r, s'): if the action failed and made nothing, s' = s. The next action starts from the state before it. It starts
from the failed step's state only if it uses something that step made. The CLI holds this when a step is logged.

### What counts as a gain

1. **Measured**: its `primary_metric` beat the last step back along its own line with the same name and unit, in the
   direction `higher_is_better` gives, and the step did not fail.
2. **Stated**: the verdict is `success` and the result says a change (`F1 0.575 to 0.645`, `42% to 48%`, `+20pp`).

A plus sign in a failed, pending or neutral step is neither. Prefer 1: a stated change is not checked by anything.

## `.research/`

`trajectory notes` makes the files that are missing and overwrites none.

| File | Form a viewer reads |
|---|---|
| `project.json` | `standard` ("research-log/1", or any 1.x), `name`, `trajectory`, `updated`; optional `one_line`, `status`, `focus`, `board`, `notes`, `links`, and in a sub-project `parent` (1.2: the name or key of the project whose folder holds this one; `check` matches it against the `project.json` above). Board: `state` is todo, doing, blocked (with `why`) or done; `ref` is a step id that exists. Notes are Markdown or text inside the repo |
| `decisions.md` | Tables with the columns **Date** and **Decision** (and Before, What changed it, Step). One row a decision, dated `YYYY-MM-DD` or `YYYY-MM` |
| `reflection.md` | Free. Numbers name their step |
| `ideas.md` | One idea per `## ` heading; under it Why, Cheapest test, Kills it, Ref |
| `roadmap.json` | The road to the north star: north star, lanes, items with status and `depends`. See [ROADMAP_FORMAT.md](ROADMAP_FORMAT.md); written with `trajectory roadmap` and a step's `roadmap` block |
| ledgers and notes | A dated line becomes a line of the log: a heading with an ISO date anywhere in it, a table row whose first cell is a date, or a list item or paragraph line that starts with one. A date inside a sentence is not read |

Step ids (S37, A41, O20) in any note become links if the step exists.

## A sub-project (1.2)

A folder inside the repo with its own `.research/project.json` (naming `parent`) and its own `.ai_trajectory.json`,
written with `trajectory --repo <folder>`. Its paths and step ids are its own. A viewer finds it by the `parent` field,
so that field must match; the parent's trajectory records the opening in one step.

## Before committing the file to git

```
trajectory check          # exit 1: something is wrong
trajectory check --all    # and what reads badly
```
