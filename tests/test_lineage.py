"""Where a step may start from, refused when it is logged.

    python3 -m unittest discover -s tests

Every test logs through the CLI, the way an agent does, in a throwaway repo.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "scripts" / "trajectory.py"


class Lineage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.ok("init")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-B", str(CLI), "--repo", str(self.repo), *args],
                              capture_output=True, text=True)

    def ok(self, *args: str) -> str:
        p = self.run_(*args)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout + p.stderr

    def no(self, *args: str) -> str:
        p = self.run_(*args)
        self.assertNotEqual(p.returncode, 0, p.stdout)
        return p.stdout + p.stderr

    @property
    def tree(self) -> dict:
        return json.loads((self.repo / ".ai_trajectory.json").read_text("utf-8"))

    def propose(self, verdict="success", makes=None, state="next", frm=None, **action) -> dict:
        for m in makes or []:
            (self.repo / m).write_text("x")
        p = {"action": {"title": "try", **action}, "observation": {"title": "saw", "verdict": verdict},
             "new_state": {"title": state} if state else None,
             "artifacts": [{"path": m, "kind": "model"} for m in makes or []]}
        if frm:
            p["from_state"] = frm
        (self.repo / "p.json").write_text(json.dumps(p))
        return p

    def log(self, **kw) -> str:
        self.propose(**kw)
        out = self.ok("propose-sync", "--force", "--from-json", str(self.repo / "p.json"))
        return out + self.ok("commit")

    def refused(self, **kw) -> str:
        self.propose(**kw)
        return self.no("propose-sync", "--force", "--from-json", str(self.repo / "p.json"))

    def art(self, name: str) -> str:
        return next(k for k, a in self.tree["artifacts"].items() if a["path"] == name)

    def failed_with_model(self) -> str:
        """S0 -> S1 (worked) -> S2 (failed, but made bad.bin)."""
        self.log(makes=["good.bin"])
        self.log(verdict="dead_end", makes=["bad.bin"], actioned=[self.art("good.bin")])
        return self.art("bad.bin")

    def test_a_failed_step_does_not_move_the_project(self):
        self.failed_with_model()
        self.assertEqual(self.tree["current_state"], "S1")
        self.log(makes=["c.bin"], actioned=[self.art("good.bin")])   # nothing said: starts from S1
        self.assertEqual(self.tree["actions"]["A3"]["from_state"], "S1")

    def test_starting_from_a_failure_is_refused_and_says_where_instead(self):
        self.failed_with_model()
        out = self.refused(frm="S2", makes=["c.bin"], actioned=[self.art("good.bin")])
        self.assertIn("Start from S1", out)
        self.assertIn("informed_by", out)
        self.assertNotIn("A3", self.tree["actions"])

    def test_using_what_the_failure_made_is_allowed(self):
        bad = self.failed_with_model()
        self.log(frm="S2", makes=["c.bin"], actioned=[bad])
        self.assertEqual(self.tree["actions"]["A3"]["from_state"], "S2")

    def test_naming_what_it_builds_on_is_allowed_and_kept(self):
        self.failed_with_model()
        self.refused(frm="S2", makes=["c.bin"], builds_on="  ")
        self.log(frm="S2", makes=["c.bin"], builds_on="the calibration measured there")
        self.assertEqual(self.tree["actions"]["A3"]["builds_on"], "the calibration measured there")

    def test_changing_a_file_in_place_counts_as_making_it(self):
        self.log(makes=["a.bin"])
        self.log(makes=["b.bin"], actioned=[self.art("a.bin")])
        self.log(verdict="dead_end", frm="S2", makes=["a.bin"], actioned=[self.art("a.bin")])   # a new version of a.bin
        a = self.tree["artifacts"][self.art("a.bin")]
        self.assertEqual((a["originating_state"], a["modified_at"]), ("S1", ["S3"]))
        self.refused(frm="S3", makes=["c.bin"], actioned=[self.art("b.bin")])
        out = self.log(frm="S3", makes=["c.bin"], actioned=[self.art("a.bin")])
        self.assertNotIn("branch point", out)
        self.assertIn("check: OK", self.ok("check"))

    def test_the_lesson_is_linked(self):
        self.failed_with_model()
        self.log(makes=["c.bin"], informed_by=["S2"])
        self.assertIn({"from": "S2", "to": "A3", "kind": "transitions", "note": "informed by"}, self.tree["edges"])
        self.assertIn("no such state", self.refused(makes=["d.bin"], informed_by=["S99"]))

    def test_a_failure_that_made_nothing_reaches_no_state(self):
        self.log(makes=["good.bin"])
        out = self.refused(verdict="dead_end", actioned=[self.art("good.bin")])
        self.assertIn("s' = s", out)
        self.log(verdict="dead_end", state=None, actioned=[self.art("good.bin")])
        self.assertEqual((self.tree["current_state"], len(self.tree["states"])), ("S1", 2))

    def test_failures_in_a_row_lead_back_to_the_last_thing_that_held(self):
        bad = self.failed_with_model()
        self.log(verdict="dead_end", frm="S2", makes=["worse.bin"], actioned=[bad])
        self.assertIn("Start from S1", self.refused(frm="S3", makes=["c.bin"]))

    def test_branching_is_not_drift_but_a_moved_tree_is(self):
        self.log(makes=["a.bin"])
        self.log(makes=["b.bin"], actioned=[self.art("a.bin")])
        self.log(frm="S1", makes=["c.bin"], actioned=[self.art("a.bin")])   # an earlier state, no flag needed
        self.assertEqual(self.tree["actions"]["A3"]["from_state"], "S1")
        self.propose(makes=["d.bin"], actioned=[self.art("c.bin")])
        self.ok("propose-sync", "--from-json", str(self.repo / "p.json"))
        self.ok("jump", "S1", "--force") if "--force" in self.run_("jump", "--help").stdout else self.ok("jump", "S1")
        self.assertIn("DRIFT", self.no("commit"))

    def test_links_across_branches_are_drawn_by_themselves(self):
        self.log(makes=["a.bin"])
        self.log(frm="S0", makes=["b.bin"])
        out = self.log(frm="S2", makes=["c.bin"], actioned=[self.art("a.bin"), self.art("b.bin")])
        self.assertIn({"from": "S1", "to": "A3", "kind": "transitions"}, self.tree["edges"])
        self.assertIn("cross-link S1", out)

    def test_a_better_branch_point_is_suggested(self):
        self.log(makes=["a.bin"])
        self.log(makes=["b.bin"], actioned=[self.art("a.bin")])
        self.assertIn("branch from S1", self.log(makes=["c.bin"], actioned=[self.art("a.bin")]))

    def test_amend_cannot_put_it_back(self):
        self.failed_with_model()
        self.log(makes=["c.bin"], actioned=[self.art("good.bin")])
        self.assertIn("refused", self.no("amend", "A3", "--reason", "r", "--set", "from_state=S2"))
        self.assertEqual(self.tree["actions"]["A3"]["from_state"], "S1")

    def test_marking_a_step_failed_later_names_what_hangs_off_it(self):
        self.log(makes=["a.bin"])
        self.log(makes=["b.bin"], actioned=[self.art("a.bin")])
        self.log(makes=["c.bin"], actioned=[self.art("a.bin")])
        out = self.ok("amend", "O2", "--reason", "r", "--set", "verdict=dead_end")
        self.assertIn("A3 starts from S2", out)
        out = self.no("check")
        self.assertIn("A3: S2 was made by a failed step", out)

    def test_check_passes_a_good_tree_and_reads_the_card(self):
        self.log(makes=["a.bin"])
        self.assertIn("check: OK", self.ok("check"))
        (self.repo / ".research").mkdir()
        (self.repo / "n.md").write_text("x")
        card = {"standard": "research-log/1", "name": "n", "trajectory": ".ai_trajectory.json", "updated": "2026-11-22",
                "board": [{"id": "b", "text": "t", "state": "doing", "ref": "A1"}],
                "notes": [{"title": "N", "path": "n.md", "kind": "notes"}], "links": [{"title": "l", "url": "https://x.y"}]}
        f = self.repo / ".research" / "project.json"
        f.write_text(json.dumps(card))
        self.assertIn("check: OK", self.ok("check"))
        card["board"] = [{"id": "b", "text": "t", "state": "blocked", "ref": "A9"}, {"id": "c", "state": "soon"}]
        card["notes"] = [{"path": "../x.md"}, {"path": "gone.md"}, {"path": "a.bin"}]
        card["links"] = [{"url": "javascript:1"}]
        f.write_text(json.dumps(card))
        out = self.no("check")
        for part in ("blocked without a why", "refers to A9", "c has no text", "got 'soon'", "'../x.md'", "gone.md does not exist",
                     "a.bin must be Markdown", "not an http"):
            self.assertIn(part, out)
        f.write_text("{")
        self.assertIn("not valid JSON", self.no("check"))

    def test_check_reads_a_sub_projects_parent(self):
        """research-log/1.2: a sub-project's parent must match the project.json above it."""
        (self.repo / ".research").mkdir()
        (self.repo / ".research" / "project.json").write_text(json.dumps(
            {"standard": "research-log/1", "name": "big_repo", "trajectory": ".ai_trajectory.json",
             "updated": "2026-11-24"}))
        sub = self.repo / "glasses"
        sub.mkdir()
        run = lambda *a: subprocess.run([sys.executable, "-B", str(CLI), "--repo", str(sub), *a],  # noqa: E731
                                        capture_output=True, text=True)
        self.assertEqual(run("init").returncode, 0)
        (sub / ".research").mkdir()
        f = sub / ".research" / "project.json"
        card = {"standard": "research-log/1", "name": "glasses", "trajectory": ".ai_trajectory.json",
                "updated": "2026-11-24", "parent": "big-repo"}
        for ok in ("big-repo", "big_repo"):
            card["parent"] = ok
            f.write_text(json.dumps(card))
            p = run("check")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        card["parent"] = "bigrepo"
        f.write_text(json.dumps(card))
        p = run("check")
        self.assertEqual(p.returncode, 1)
        self.assertIn("does not match the project above it", p.stdout + p.stderr)

    def test_check_sees_a_tree_edited_by_hand(self):
        self.log(makes=["a.bin"])
        d = self.tree
        d["observations"]["O1"]["leads_to_state"] = None
        d["actions"]["A1"]["created_at"] = "yesterday"
        (self.repo / ".ai_trajectory.json").write_text(json.dumps(d))
        out = self.no("check")
        self.assertIn("no observation leads to it", out)
        self.assertIn("not an ISO date", out)

    def test_hours_are_kept_and_nonsense_is_not(self):
        self.log(makes=["a.bin"], spent={"human_h": 1.5, "agent_h": 0})
        self.assertEqual(self.tree["actions"]["A1"]["spent"], {"human_h": 1.5, "agent_h": 0})
        for bad in ({}, {"human_h": -1}, {"hours": 3}, "2 weeks", {"human_h": True}):
            self.refused(makes=["b.bin"], spent=bad)

    def test_when_it_happened_is_kept_apart_from_when_it_was_logged(self):
        self.log(makes=["a.bin"], happened={"at": "2026-11-04", "to": "2026-11-05", "note": "ledger undated"})
        a = self.tree["actions"]["A1"]
        self.assertEqual(a["happened"]["at"], "2026-11-04")
        self.assertNotEqual(a["created_at"][:10], "2026-11-04")
        for bad in ({}, {"at": "yesterday"}, {"at": "2026-13-01"}, {"at": "2026-11-04", "to": "2026-11-01"},
                    {"at": "2026-11-04", "on": "x"}, "2026-11-04", {"at": "2026-11-04", "note": ""}):
            self.refused(makes=["b.bin"], happened=bad)
        for good in ({"at": "2026-11"}, {"at": "2026-11-04T09:30:00-05:00"}, {"at": "2026-11-04", "to": "2026-11-04"}):
            self.propose(makes=["b.bin"], happened=good)
            self.ok("propose-sync", "--force", "--from-json", str(self.repo / "p.json"))

    def test_check_names_what_will_read_badly(self):
        self.log(makes=["a.bin"])
        self.log(makes=["b.bin"], actioned=[self.art("a.bin")])
        d = self.tree
        d["actions"]["A2"]["created_at"] = d["actions"]["A1"]["created_at"]
        d["observations"]["O1"] |= {"primary_metric": {"name": "f1", "value": 1, "unit": "%", "higher_is_better": True}}
        d["observations"]["O2"] |= {"primary_metric": {"name": "f1", "value": 2}}
        (self.repo / ".ai_trajectory.json").write_text(json.dumps(d))
        out = self.ok("check", "--all")
        self.assertIn("A1, A2 were logged at one moment", out)
        self.assertIn("no higher_is_better", out)
        self.assertIn("not compared", out)
        d["observations"]["O2"].pop("primary_metric")
        d["observations"]["O2"]["title"] = "F1 0.575 to 0.645"
        (self.repo / ".ai_trajectory.json").write_text(json.dumps(d))
        self.assertIn("no primary_metric to measure it by", self.ok("check", "--all"))

    def test_notes_are_made_once_and_never_overwritten(self):
        self.log(makes=["a.bin"])
        (self.repo / ".research").mkdir()
        (self.repo / ".research" / "ideas.md").write_text("mine")
        self.assertIn("decisions.md", self.ok("notes"))
        self.assertEqual((self.repo / ".research" / "ideas.md").read_text(), "mine")
        self.assertIn("nothing missing", self.ok("notes"))
        out = self.ok("check", "--all")
        self.assertIn("decisions.md: no dated heading", out)
        f = self.repo / ".research" / "decisions.md"
        f.write_text(f.read_text().replace("|---|---|---|---|---|\n", "|---|---|---|---|---|\n| 2026-11-04 | a | b | c | A1 |\n", 1))
        self.assertNotIn("decisions.md", self.ok("check", "--all"))
        f.write_text("| When | What |\n|---|---|\n| 2026-11-04 | x |\n")
        self.assertIn("columns Date and Decision", self.ok("check", "--all"))

    def test_the_template_is_valid_to_fill_in(self):
        t = json.loads(self.ok("propose-sync", "--template"))
        self.assertEqual(t["new_state"]["status"], "default")
        self.assertIn("informed_by", t["action"])


if __name__ == "__main__":
    unittest.main()
