"""The roadmap to the north star: started, moved item by item, and moved
together with the step that moved it.

    python3 -m unittest discover -s tests

Every test drives the CLI, the way an agent does, in a throwaway repo, with an
invented roadmap.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "scripts" / "trajectory.py"


class Roadmap(unittest.TestCase):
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
    def rm(self) -> dict:
        return json.loads((self.repo / ".research" / "roadmap.json").read_text("utf-8"))

    def item(self, i: str) -> dict:
        return next(n for n in self.rm["nodes"] if n["id"] == i)

    def started(self) -> None:
        self.ok("roadmap", "init", "--title", "A toy robot pairs every sock in the basket",
                "--metric", "socks paired per hour", "--target", "100 % paired", "--lanes", "Vision,Grip")
        self.ok("roadmap", "set", "V1", "--lane", "Vision", "--title", "See a sock", "--status", "active",
                "--why", "nothing to pair without seeing", "--next", "label 50 photos")
        self.ok("roadmap", "set", "M1", "--lane", "Grip", "--title", "Pair them", "--kind", "milestone",
                "--depends", "V1", "--why", "the goal itself", "--star")

    def step(self, roadmap: dict | None) -> str:
        p = {"action": {"title": "try"}, "observation": {"title": "saw", "verdict": "neutral"},
             "new_state": None}
        if roadmap is not None:
            p["roadmap"] = roadmap
        (self.repo / "p.json").write_text(json.dumps(p))
        return self.run_("propose-sync", "--force", "--from-json", str(self.repo / "p.json")).stdout

    # ------------------------------------------------------------------

    def test_init_and_set_build_a_clean_roadmap(self):
        self.started()
        self.assertEqual(self.rm["north_star"]["depends"], ["M1"])
        self.assertEqual(self.item("M1")["depends"], ["V1"])
        out = self.ok("roadmap", "--check")
        self.assertNotIn("advice", out)                       # a clean picture: nothing to say

    def test_init_refuses_twice_and_needs_a_title(self):
        self.no("roadmap", "init")
        self.started()
        self.no("roadmap", "init", "--title", "again")

    def test_set_refuses_what_would_not_hold_together(self):
        self.started()
        self.no("roadmap", "set", "V1", "--depends", "M1")      # a cycle
        self.no("roadmap", "set", "X9", "--status", "active")   # unknown item, no title/lane to add it
        self.assertEqual(self.item("V1").get("depends", []), [])

    def test_a_step_moves_its_roadmap_item_when_committed(self):
        self.started()
        self.step({"item": "V1", "status": "done", "evidence": "sees 49 of 50", "next": "<optional: ...>"})
        out = self.ok("commit")
        self.assertIn("roadmap V1: status done", out)
        v1 = self.item("V1")
        self.assertEqual((v1["status"], v1["evidence"], v1["next"]), ("done", "sees 49 of 50", "label 50 photos"))
        self.assertEqual(v1["refs"], ["A1"])                  # no new state, so the action is the ref

    def test_a_bad_roadmap_block_is_refused_before_anything_is_written(self):
        self.started()
        self.step({"item": "Z9", "status": "done"})
        self.assertFalse((self.repo / ".ai_trajectory.pending.json").exists())
        self.step({"item": "V1", "status": "finished"})
        self.assertFalse((self.repo / ".ai_trajectory.pending.json").exists())
        self.assertEqual(len(json.loads((self.repo / ".ai_trajectory.json").read_text())["actions"]), 0)

    def test_the_template_block_left_unfilled_is_ignored(self):
        self.started()
        self.step({"item": "<optional: id>", "status": "<optional: done | ...>"})
        out = self.ok("commit")
        self.assertNotIn("roadmap V1", out)
        self.assertEqual(self.item("V1")["status"], "active")

    def test_check_reports_roadmap_problems_and_advice(self):
        self.started()
        rm = self.rm
        rm["nodes"].append({"id": "G1", "lane": "Grip", "status": "active", "title": "Grip it"})   # no why/next, leads nowhere
        (self.repo / ".research" / "roadmap.json").write_text(json.dumps(rm))
        out = self.ok("check", "--all")
        self.assertIn("G1 is active with no `next`", out)
        self.assertIn("not on the road to the north star: G1", out)
        rm["nodes"].append({"id": "G1", "lane": "Grip", "status": "done", "title": "dup"})
        (self.repo / ".research" / "roadmap.json").write_text(json.dumps(rm))
        self.assertIn("duplicate id G1", self.no("check"))


if __name__ == "__main__":
    unittest.main()
