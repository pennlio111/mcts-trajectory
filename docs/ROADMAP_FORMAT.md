# The roadmap: what a repo writes, so a viewer can draw the road ahead

`.ai_trajectory.json` records what was done. `.research/roadmap.json` is the road ahead: one north star, the lanes of
work toward it, and every item on the way with its status and what it depends on. This CLI writes it; a viewer (the
research workbench's Track › Roadmap, or `.ai_trajectory/roadmap.html`) only reads it. `trajectory roadmap --check`
and `trajectory check` test it.

## The file

```json
{"updated": "2026-01-05",
 "north_star": {"id": "NS", "title": "A toy robot pairs every sock in the basket",
                "metric": "socks paired per hour", "target": "100 % paired, no odd socks", "depends": ["M1"]},
 "lanes": ["Vision", "Grip"],
 "nodes": [
   {"id": "V1", "lane": "Vision", "status": "done", "title": "See a sock",
    "resolving": "find every sock in a messy basket", "why": "nothing can be paired that is not seen",
    "evidence": "finds 49 of 50 on the test basket", "refs": ["S3"]},
   {"id": "G1", "lane": "Grip", "status": "active", "title": "Pick one up", "depends": ["V1"],
    "why": "pairing means moving socks", "next": "try the soft gripper on wool"},
   {"id": "M1", "lane": "Grip", "status": "planned", "kind": "milestone", "title": "Pair a basket",
    "depends": ["G1"], "why": "the north star at small scale"}],
 "policy": "optional: a standing rule for how work is chosen"}
```

| Field | Means | Without it |
|---|---|---|
| `updated` | `YYYY-MM-DD` of the last change. Set by the CLI | Staleness cannot be told |
| `north_star.title` | The end goal, one sentence | Invalid |
| `north_star.metric` / `target` | How it is measured / what counts as reaching it | Nothing can be judged done |
| `north_star.depends` | The items (usually milestones) that together reach it | Nothing leads to the star |
| `lanes` | Workstreams, in display order. A lane an item names but this list leaves out is drawn after them | — |
| `nodes[].id` | Unique, short, prefixed by lane (`D1`, `D2`; `M1` for milestones) | Invalid |
| `nodes[].status` | `done` · `active` (in flight now) · `planned` · `blocked` · `parked` · `rejected` | Invalid |
| `nodes[].kind` | `milestone`, or absent | Drawn as an ordinary item |
| `nodes[].title` | A few words | Invalid |
| `nodes[].resolving` | What it settles | — |
| `nodes[].why` | Its link to the north star | Its purpose has to be guessed |
| `nodes[].evidence` | What has been shown so far; for `rejected`, what killed it; for `blocked`, by what | A result nobody can find |
| `nodes[].next` | The next concrete step | An `active` item no one can pick up |
| `nodes[].depends` | Ids it needs first. No cycles | Drawn with no place on the road |
| `nodes[].refs` | Trajectory ids (`S12`, `A7`) it came from; a viewer opens them in the map | — |
| `policy` | A standing rule shown above the road | — |

Unknown fields are kept and ignored.

## What makes it read clearly

`trajectory roadmap` and `check` print these as advice, and a viewer shows the same list. None is an error.

- The north star has a `metric` and a `target`.
- Something is `active`.
- Every open item (`active`, `planned`, `blocked`) leads to the north star: something in its `depends` chain is named
  in `north_star.depends`. Work that leads nowhere is linked or `parked`.
- Every `active` item has a `next`; every open item has a `why`.
- A `blocked` item says by what (`evidence`) and what would unblock it (`next`). A `rejected` item keeps the
  `evidence` that killed it — dead ends stay on the map, as in the tree.
- It is current: three or more states logged after `updated` reads as stale.

## Keeping it current, with the steps

Write it through the CLI so it is validated and stays in the file's own indent:

```bash
trajectory roadmap init --title "..." --metric "..." --target "..." --lanes "Vision,Grip"
trajectory roadmap set G1 --lane Grip --title "Pick one up" --status active --depends V1 --why "..." --next "..."
trajectory roadmap set M1 --lane Grip --title "Pair a basket" --kind milestone --depends G1 --star
trajectory roadmap set G1 --status done --evidence "lifts 9 of 10" --ref S7
trajectory roadmap            # validate, print advice, render .ai_trajectory/roadmap.html
```

A step that moves an item says so in its proposal, and `commit` applies both together — the item gets the step as a
ref, and `updated` moves:

```json
{"action": {...}, "observation": {...}, "new_state": {...},
 "roadmap": {"item": "G1", "status": "done", "evidence": "lifts 9 of 10", "next": "..."}}
```

The block is checked when the proposal is staged and again before anything is written: an unknown item or status
refuses the step, so the tree and the roadmap never disagree. Fields left as template placeholders (`<...>`) are
ignored. When several steps go by without touching the roadmap, `commit` says so.
