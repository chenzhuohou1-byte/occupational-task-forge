"""Offline checks for candidate provenance, regrading, ruler selection and split eligibility."""
import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import n7_codex as runner
import n7_run
from pipeline import codex_profile as profile, harness, qc
from pipeline.tasks import load_task


class CodexN7(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.task = load_task(shutil.copytree(next((ROOT / "tasks/_demo").iterdir()), self.root / "task"))
        self.folder = self.root / "campaign"
        self.folder.mkdir()
        self.header = dict(model=profile.MODEL, toolset=profile.TOOLSET, profile=profile.PROFILE,
                           budget=profile.BUDGET, cliVersion=profile.CLI_VERSION, taskId=self.task.task_id,
                           measuredAt="2026-12-10", requested=1, scorerVersion="1.0",
                           taskSHA256=runner.tree_hash(Path(self.task.dir), task=True))
        runner.save(self.folder / "campaign.json", self.header)
        (self.folder / "prompt.txt").write_text(runner.exam_prompt(self.task))
        self.slot = self.folder / "round-001"
        self.slot.mkdir()
        (self.slot / "output").mkdir()
        self.events = [{"type":"thread.started", "thread_id":"thread-1"},
                       {"type":"item.completed", "item":{"type":"command_execution", "exit_code":0,
                                                         "aggregated_output":"ALE-SCI-V3-READY"}},
                       {"type":"turn.completed"}]
        self.events_file = self.slot / "events.jsonl"
        self.events_file.write_text("\n".join(map(json.dumps, self.events)))

    def detail(self, *entries, vision=False):
        self.task.card["measuredDifficulty"] = list(entries)
        self.task.card["evaluation"]["visionRequired"] = vision
        return qc.difficulty_tier(self.task)[1]

    def test_replay(self):
        (self.slot / "output").rmdir()
        self.assertTrue(runner.replay(self.task, self.folder)["_partial"])
        harness.golden_solver(self.task, str(self.slot))
        # Reuse an archived complete answer after a judge outage.
        report = runner.replay(self.task, self.folder)
        self.assertTrue(n7_run.complete_report(report))
        self.assertEqual(report["entry"]["fullPassRate"], 1)
        (self.slot / "output/extra").touch()
        with self.assertRaisesRegex(ValueError, "replayed result differs"):
            runner.replay(self.task, self.folder)
        self.events_file.write_text(json.dumps(self.events[0]))
        with self.assertRaises(ValueError):
            runner.completed_thread(self.slot)

    def test_selection(self):
        row = runner.judge(self.task, self.slot)
        self.assertFalse(row["passed"])
        trial = {**self.header, "rounds":[{**row,"thread":str(i)} for i in range(10)],
                 "nRuns":10,"fullPassRate":0,"meanScore":row["score"]}
        old = dict(model=qc.FRONTIER_MODEL, toolset=qc.AGENT_TOOLSET, budget={"maxSteps":30},
                   nRuns=10, fullPassRate=0.3, meanScore=0.5, measuredAt="2026-12-01", scorerVersion="1.0")
        self.assertEqual(self.detail(trial)["级别来源"], "推定")
        self.assertEqual(self.detail(trial,old)["tier"], "L3")
        for key, value in (("profile","other"),("model","different"),("fullPassRate",1),
                           ("scorerVersion","old"),("taskId","unrelated")):
            self.assertIsNone(self.detail({**trial,key:value})["tier"])
        dup = copy.deepcopy(trial)
        dup["rounds"][1] = dup["rounds"][0]
        self.assertIsNone(self.detail(dup)["tier"])

        key = self.root / "key"
        subprocess.run(["ssh-keygen","-q","-t","ed25519","-N","","-f",str(key)], check=True)
        sig = subprocess.check_output(["ssh-keygen","-Y","sign","-f",str(key),"-n","ale-n7"],
                                      input=profile.signable(trial)).decode()
        author = self.root / "author"
        subprocess.run(["ssh-keygen","-q","-t","ed25519","-N","","-f",str(author)], check=True)
        author_sig = subprocess.check_output(["ssh-keygen","-Y","sign","-f",str(author),"-n","ale-n7"],
                                             input=profile.signable(trial)).decode()
        author_entry = {**trial, "signature":author_sig}
        reg = {profile.PROFILE: {"ruler":"frontier-test", "publicKeys":{
            "first":key.with_suffix(".pub").read_text().strip(),
            "author":author.with_suffix(".pub").read_text().strip(),
        }}}
        with patch.dict(profile.QUALIFIED, reg):
            signed = {**trial,"signature":sig}
            self.assertEqual(self.detail(author_entry,old)["前沿档"]["前沿档版本"], "frontier-test")
            del reg[profile.PROFILE]["publicKeys"]["author"]
            self.assertEqual(self.detail(author_entry,old)["前沿档"]["前沿档版本"], "frontier-v2")
            with self.assertRaisesRegex(ValueError, "not registered"):
                runner.check_setup(author.with_suffix(".pub"))
            d = self.detail(signed,old)
            self.assertEqual((d["tier"],d["级别来源"],d["前沿档"]["前沿档版本"]), ("L4","实测","frontier-test"))
            self.assertEqual(self.detail(signed,vision=True)["级别来源"], "推定")
            self.task.card["evaluation"]["codexProfile"] = "other-runtime"
            self.assertEqual(self.detail(signed,old)["tier"], "L3")
            del self.task.card["evaluation"]["codexProfile"]
            self.assertEqual(self.detail(trial,old)["tier"], "L3")
            self.assertEqual(self.detail({**signed,"measuredAt":"changed"},old)["tier"], "L3")
            (Path(self.task.dir)/"main.py").touch()
            (Path(self.task.dir)/"main.py").write_text("# changed")
            self.assertEqual(self.detail(signed,old)["tier"], "L3")
        self.assertFalse(qc.purpose_tier_ok("测试集","L2","推定")[0])

    def test_backlog(self):
        base = dict(model=qc.FRONTIER_MODEL, budget={"maxSteps":30}, scorerVersion="1.0",
                    toolset=qc.AGENT_TOOLSET, nRuns=10, fullPassRate=0.4, meanScore=0.5)
        self.assertEqual(self.detail(base)["已测区间"], ["L1","L2"])
        self.assertNotIn("已测区间", self.detail({**base,"nRuns":3}))
        cheap = {**base, "model":"glm-5.3-flash","nRuns":3,"fullPassRate":1.0}
        self.assertEqual(self.detail(cheap,{**base,"toolset":qc.LEGACY_AGENT_TOOLSET})["级别来源"], "实测")
        self.assertEqual(self.detail({**cheap,"fullPassRate":0.6667})["级别来源"], "推定")


if __name__ == "__main__":
    unittest.main()
