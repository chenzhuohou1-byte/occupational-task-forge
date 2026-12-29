"""Offline checks for candidate provenance, regrading, ruler selection and split eligibility."""
import base64
import argparse
import copy
import io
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
from pipeline import codex_profile as profile, codex_runtime, frontier, harness, qc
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

    def test_signed_vision_archive_only(self):
        path = Path(self.task.dir) / "task_card.json"
        card = self.task.card
        card["evaluation"]["visionRequired"] = True
        card["tier"], card["用途"] = "L3", "测试集"
        path.write_text(json.dumps(card, ensure_ascii=False))
        before = copy.deepcopy(card)
        digest = runner.tree_hash(path.parent, task=True)
        seen = dict(images=1, routes={"view_image":1}, evidenceSHA256="a"*64)
        rows = [dict(thread=str(i), passed=False, score=0.0, outputSHA256="b"*64, vision=seen)
                for i in range(10)]
        entry = dict(self.header, budget=profile.VISION_BUDGET, taskSHA256=digest,
                     rounds=rows, nRuns=10, fullPassRate=0, meanScore=0)
        del entry["requested"]
        key = self.root / "signing-key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        def sign(e):
            sig = subprocess.check_output(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", "ale-n7"],
                                          input=profile.signable(e)).decode()
            return dict(e, signature=sig)
        reg = {profile.PROFILE: {"ruler":"test", "publicKeys":{"test":key.with_suffix(".pub").read_text()}}}
        signed = sign(entry)
        report = dict(task_id=self.task.task_id, entry=signed, _partial=False, _runsRequested=10)
        runner.save(self.folder / "report.json", report)
        runner.save(self.folder / "signature.json", signed["signature"])
        with patch.dict(profile.QUALIFIED, reg):
            for bad in (entry, dict(signed, measuredAt="changed"), sign(dict(entry, taskSHA256="d"*64)),
                        sign(dict(entry, nRuns=1, rounds=rows[:1])), sign(dict(entry, pilot=True)),
                        sign(dict(entry, scorerVersion="old"))):
                with self.assertRaises(ValueError):
                    n7_run.archive_vision(self.task, bad)
            self.assertEqual(json.loads(path.read_text()), before)
            with patch.object(sys, "argv", ["n7_run.py", "--write-card", "--from", str(self.folder / "report.json")]), \
                 patch.object(n7_run, "resolve_task", return_value=self.task), \
                 patch.object(runner, "replay", side_effect=lambda *_: copy.deepcopy(report)) as replay:
                n7_run.main()
                n7_run.main()
                self.assertEqual(replay.call_count, 2)
            after = json.loads(path.read_text())
            self.assertEqual(after["元数据"].pop("看图试测"), [signed])
            if "元数据" not in before:
                self.assertEqual(after.pop("元数据"), {})
            self.assertEqual(after, before)
            self.assertEqual(runner.tree_hash(path.parent, task=True), digest)
            after["evaluation"]["visionRequired"] = False
            path.write_text(json.dumps(after))
            with self.assertRaises(ValueError):
                n7_run.archive_vision(self.task, sign(dict(entry, taskSHA256=runner.tree_hash(path.parent, task=True))))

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
        seen = {"images": 1, "routes": {"view_image": 1}, "evidenceSHA256": "a" * 64}
        vision_trial = {**trial, "budget": profile.VISION_BUDGET,
                        "rounds": [{**r, "vision": seen} for r in trial["rounds"]]}
        vision_sig = subprocess.check_output(["ssh-keygen","-Y","sign","-f",str(key),"-n","ale-n7"],
                                             input=profile.signable(vision_trial)).decode()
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
            d = self.detail({**vision_trial,"signature":vision_sig}, vision=True)
            self.assertEqual((d["tier"],d["级别来源"]), ("L4","推定"))
            self.assertEqual(d["前沿档"]["前沿档版本"], profile.VISION_RULER)
            gateway_vision = dict(old, toolset=qc.VISION_TOOLSET)
            signed_pilot = {**vision_trial, "signature":vision_sig}
            for pair in ((gateway_vision, signed_pilot), (signed_pilot, gateway_vision)):
                kept = self.detail(*pair, vision=True)
                self.assertEqual((kept["tier"], kept["级别来源"], kept["前沿档"]["前沿档版本"]),
                                 ("L3", "实测", "frontier-v2"))
            self.task.card["evaluation"]["codexProfile"] = "other-runtime"
            self.assertEqual(self.detail(signed,old)["tier"], "L3")
            del self.task.card["evaluation"]["codexProfile"]
            self.assertEqual(self.detail(trial,old)["tier"], "L3")
            self.assertEqual(self.detail({**signed,"measuredAt":"changed"},old)["tier"], "L3")
            (Path(self.task.dir)/"main.py").touch()
            (Path(self.task.dir)/"main.py").write_text("# changed")
            self.assertEqual(self.detail(signed,old)["tier"], "L3")
        self.assertFalse(qc.purpose_tier_ok("测试集","L2","推定")[0])

    def test_plain_task_rejects_vision_budget(self):
        # 普通题不认看图预算：即使 10 轮全带证据，vision=False 的入口也必须拒绝。
        row = runner.judge(self.task, self.slot)
        seen = {"images": 1, "routes": {"view_image": 1}, "evidenceSHA256": "a" * 64}
        entry = dict(self.header, budget=profile.VISION_BUDGET,
                     rounds=[{**row, "thread": str(i), "vision": seen} for i in range(10)],
                     nRuns=10, fullPassRate=0, meanScore=row["score"])
        self.assertIsNone(self.detail(entry)["tier"])

    def test_backlog(self):
        base = dict(model=qc.FRONTIER_MODEL, budget={"maxSteps":30}, scorerVersion="1.0",
                    toolset=qc.AGENT_TOOLSET, nRuns=10, fullPassRate=0.4, meanScore=0.5)
        self.assertEqual(self.detail(base)["已测区间"], ["L1","L2"])
        self.assertNotIn("已测区间", self.detail({**base,"nRuns":3}))
        cheap = {**base, "model":"glm-5.3-flash","nRuns":3,"fullPassRate":1.0}
        self.assertEqual(self.detail(cheap,{**base,"toolset":qc.LEGACY_AGENT_TOOLSET})["级别来源"], "实测")
        self.assertEqual(self.detail({**cheap,"fullPassRate":0.6667})["级别来源"], "推定")

    def test_vision_budget(self):
        # 看图不是独立 profile：同一个前沿档多一套预算，但 visionRequired 必须带逐轮送达证据。
        row = runner.judge(self.task, self.slot)
        seen = {"images": 1, "routes": {"view_image": 1}, "evidenceSHA256": "a" * 64}
        vision = dict(self.header, budget=profile.VISION_BUDGET,
                      rounds=[{**row, "thread": "v1", "vision": seen}],
                      nRuns=1, fullPassRate=0, meanScore=row["score"])
        self.assertTrue(profile.valid_entry(vision, self.task.task_id, "1.0", profile.PROFILE, vision=True))
        self.assertTrue(profile.valid_entry(vision, self.task.task_id, "1.0", profile.PROFILE))
        self.assertFalse(profile.valid_entry(vision, self.task.task_id, "1.0", profile.PROFILE, vision=False))
        text = dict(self.header, rounds=[{**row, "thread": "v1"}],
                    nRuns=1, fullPassRate=0, meanScore=row["score"])
        self.assertFalse(profile.valid_entry(text, self.task.task_id, "1.0", profile.PROFILE, vision=True))
        self.assertTrue(profile.valid_entry(text, self.task.task_id, "1.0", profile.PROFILE, vision=False))
        no_evidence = {**vision, "rounds": [{**row, "thread": "v1"}]}
        self.assertFalse(profile.valid_entry(no_evidence, self.task.task_id, "1.0", profile.PROFILE))
        self.assertFalse(profile.valid_entry(no_evidence, self.task.task_id, "1.0", profile.PROFILE, vision=True))
        legacy = {**vision, "profile": profile.LEGACY_VISION_PROFILE, "toolset": profile.LEGACY_VISION_TOOLSET}
        self.assertTrue(profile.valid_entry(legacy, self.task.task_id, "1.0", profile.PROFILE, vision=True))
        self.assertEqual(profile.profile_of(legacy), profile.PROFILE)
        self.assertTrue(profile.is_legacy(legacy))
        self.assertIsNone(self.detail(legacy, vision=True)["tier"])
        self.assertIsNone(profile.profile_of({"profile": "codex-other-v9"}))
        # 像素路由：view_image 与 code 模式注入都算已登记，其余一律 unknown
        self.assertEqual(runner.route_of("image((await tools.view_image({path:'a.png'})).image_url)"),
                         "view_image")
        self.assertEqual(runner.route_of("store('view', x); await eval(load('view'))"), "code_mode")
        self.assertEqual(runner.route_of("text('hello')"), "unknown")
        self.assertEqual(set(profile.VISION_ROUTES), {"view_image", "code_mode"})

    def test_vision_calls_mixed_output(self):
        # 同一 call 先落纯文本 "ok"、再落 [text, image]：文本跳过，图片仍只计 1 张。
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (3, 2), (1, 2, 3)).save(buf, "PNG")
        data = base64.b64encode(buf.getvalue()).decode()
        records = [
            {"type":"response_item","payload":{"type":"custom_tool_call","call_id":"c1",
                                               "input":"await tools.view_image({path:'input/a.png'})"}},
            {"type":"response_item","payload":{"type":"custom_tool_call_output","call_id":"c1",
                                               "output":"ok"}},
            {"type":"response_item","payload":{"type":"custom_tool_call_output","call_id":"c1",
                                               "output":[{"type":"input_text","text":"ok"},
                                                         {"type":"input_image",
                                                          "image_url":"data:image/png;base64," + data}]}},
            {"type":"event_msg","payload":{"item":{"type":"ImageView","path":"file:///input/a.png"}}},
        ]
        rollout = self.root / "rollout-thread-1.jsonl"
        rollout.write_text("\n".join(json.dumps(r) for r in records))
        images, viewed, bodies = runner.vision_calls([rollout])
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["route"], "view_image")
        self.assertEqual((images[0]["width"], images[0]["height"]), (3, 2))
        self.assertEqual(viewed, ["/input/a.png"])
        # 纯文本 output 不报错；看起来是图但解不出来，必须是明确的测量故障。
        rollout.write_text(json.dumps(records[1]))
        self.assertEqual(runner.vision_calls([rollout]), ([], [], {}))
        rollout.write_text(json.dumps(
            {"type":"response_item","payload":{"type":"custom_tool_call_output","call_id":"c1",
                                               "output":[{"type":"input_image",
                                                          "image_url":"data:image/png;base64,not-base64"}]}}))
        with self.assertRaisesRegex(ValueError, "malformed input_image"):
            runner.vision_calls([rollout])

    def test_reject_header_only_and_empty_evidence(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (2, 3, 4)).save(buf, format="PNG")
        fragment = base64.b64encode(buf.getvalue()[:48]).decode()
        rollout = self.root / "fake.jsonl"
        rollout.write_text(json.dumps({"type":"response_item", "payload":{
            "type":"custom_tool_call_output", "call_id":"demo",
            "output":[{"type":"input_image", "image_url":"data:image/png;base64," + fragment}]}}))
        with self.assertRaisesRegex(ValueError, "malformed input_image"):
            runner.vision_calls([rollout])
        runner.save(self.slot / "view_image.json", {"images":0, "routes":{}, "delivered":[]})
        with self.assertRaises(ValueError):
            runner.vision_summary(self.slot)

    def test_vision_evidence_recomputed(self):
        # 汇总必须和逐图记录一致；空 delivered 却写 images=1 不能算有效证据。
        runner.save(self.slot / "view_image.json",
                    {"images": 1, "routes": {"view_image": 1}, "delivered": []})
        with self.assertRaisesRegex(ValueError, "images="):
            runner.vision_summary(self.slot)
        one = {"route":"view_image","callId":"c1","bytes":100,"width":3,"height":2,"sha256":"b" * 64}
        two = {"route":"view_image","callId":"c1","bytes":200,"width":4,"height":5,"sha256":"c" * 64}
        # 并行多图、逆序送达是合法正例：不按请求顺序配对，只按逐图记录重算。
        runner.save(self.slot / "view_image.json",
                    {"images": 2, "routes": {"view_image": 2}, "delivered": [two, one]})
        seen = runner.vision_summary(self.slot)
        self.assertEqual(seen["images"], 2)
        self.assertEqual(seen["routes"], {"view_image": 2})
        bad = dict(two, width=0)
        runner.save(self.slot / "view_image.json",
                    {"images": 2, "routes": {"view_image": 2}, "delivered": [bad, one]})
        with self.assertRaisesRegex(ValueError, "width"):
            runner.vision_summary(self.slot)
        runner.save(self.slot / "view_image.json",
                    {"images": 2, "routes": {"code_mode": 2}, "delivered": [two, one]})
        with self.assertRaisesRegex(ValueError, "routes="):
            runner.vision_summary(self.slot)

    def test_replay_skips_invalid_vision_evidence(self):
        header = {**self.header, "budget": profile.VISION_BUDGET}
        runner.save(self.folder / "campaign.json", header)
        (self.folder / "prompt.txt").write_text(runner.exam_prompt(self.task, True))
        harness.golden_solver(self.task, str(self.slot))
        runner.save(self.slot / "view_image.json",
                    {"images": 1, "routes": {"view_image": 1}, "delivered": []})
        report = runner.replay(self.task, self.folder)
        self.assertEqual(report["entry"]["nRuns"], 0)
        self.assertTrue(report["_partial"])
        self.assertTrue(any("vision" in fault for fault in report["_faults"]))

    def test_runtime_selection(self):
        # 一个默认 runtime + 任务卡 tag；未登记或 codex:false 的 runtime 不能顶默认。
        self.assertEqual(codex_runtime.DEFAULT, "macos-arm64-py3.12-sci-v3")
        self.assertEqual(profile.budget(False), profile.BUDGET)
        self.assertEqual(profile.budget(True), profile.VISION_BUDGET)
        self.assertEqual(codex_runtime.task_tag(self.task.card), codex_runtime.DEFAULT)
        self.assertIsNone(codex_runtime.get("not-registered"))
        for tag in ("macos-arm64-py3.12-sci-v3", "macos-arm64-py3.12-ext-v3",
                    "macos-arm64-py3.12-bio-v2", "macos-arm64-py3.12-office-v1",
                    "macos-arm64-py3.12-power-v4", "macos-arm64-py3.11-neuro-v1",
                    "macos-arm64-py3.11-medical-v1", "macos-arm64-py3.12-pdf-v1"):
            self.assertTrue(codex_runtime.codex_ok(tag), tag)
        self.assertFalse(codex_runtime.codex_ok("examinee-qgis"))
        self.task.card["evaluation"]["runtime"] = "macos-arm64-py3.12-ext-v3"
        self.assertIn("pydicom", runner.exam_prompt(self.task))
        # The fixture's archived probe belongs to sci-v3, not the ext card.
        with self.assertRaisesRegex(ValueError, "probe"):
            runner.judge(self.task, self.slot)
        self.task.card["evaluation"].pop("runtime")

        row = runner.judge(self.task, self.slot)
        seen = {"images": 1, "routes": {"view_image": 1}, "evidenceSHA256": "a" * 64}
        entry = dict(self.header, budget=profile.budget(True, codex_runtime.DEFAULT),
                     rounds=[{**row, "thread": "r1", "vision": seen}],
                     nRuns=1, fullPassRate=0, meanScore=row["score"])
        self.assertTrue(profile.valid_entry(entry, self.task.task_id, "1.0", profile.PROFILE,
                                            vision=True, runtime=codex_runtime.DEFAULT))
        self.assertFalse(profile.valid_entry(entry, self.task.task_id, "1.0", profile.PROFILE,
                                             vision=True, runtime="examinee-qgis"))

        # 题面必须跟着 runtime 的 prompt 走，不能写死 sci-v3 的包列表。
        fake = {"platform": codex_runtime.host_tag(), "codex": True,
                "prompt": "FAKE-RUNTIME-PACKAGES"}
        with patch.dict(codex_runtime.RUNTIMES, {"test-runtime": fake}):
            self.task.card["evaluation"]["runtime"] = "test-runtime"
            self.assertIn("FAKE-RUNTIME-PACKAGES", runner.exam_prompt(self.task))

        # 任务卡换 runtime 后，旧 campaign 不能重放。
        self.task.card["evaluation"]["runtime"] = "examinee-qgis"
        with self.assertRaisesRegex(ValueError, "runtime or candidate profile changed"):
            runner.replay(self.task, self.folder)

        # 不支持的 runtime 不给 Codex 定级，原因写进前沿档的「缺」。
        self.task.card["measuredDifficulty"] = [entry]
        detail = qc.difficulty_tier(self.task)[1]
        self.assertIn("runtime examinee-qgis 不支持 Codex", detail["前沿档"]["缺"])

    def test_runtime_probe_and_replay(self):
        for tag, spec in codex_runtime.RUNTIMES.items():
            if not spec["codex"]:
                continue
            with self.subTest(tag=tag):
                slot_item = self.events[1]["item"]
                marker = spec["probe"]["marker"]
                slot_item["aggregated_output"] = "ready\n" + marker + "\n"
                self.events_file.write_text("\n".join(map(json.dumps, self.events)))
                self.assertEqual(runner.completed_thread(self.slot, tag), "thread-1")
                self.task.card["evaluation"]["runtime"] = tag
                if profile.runtime_profile(tag) != profile.PROFILE:
                    # Mac archive with a Linux label is invalid. Linux replay covers its
                    # own usage and guest tool evidence in test_codex_linux.py.
                    runner.save(self.folder / "campaign.json", dict(self.header, budget=profile.budget(False, tag)))
                    with self.assertRaisesRegex(ValueError, "runtime or candidate profile changed"):
                        runner.replay(self.task, self.folder)
                    self.task.card["evaluation"].pop("runtime")
                    continue
                runner.save(self.folder / "campaign.json", dict(self.header, budget=profile.budget(False, tag)))
                (self.folder / "prompt.txt").write_text(runner.exam_prompt(self.task))
                self.assertEqual(runner.replay(self.task, self.folder)["entry"]["nRuns"], 1)
                for wrong in ("prefix" + marker, marker + "-suffix", None,
                              "ALE-SCI-V3-READY" if tag != codex_runtime.DEFAULT else "ALE-EXT-V3-READY"):
                    slot_item["aggregated_output"] = wrong
                    self.events_file.write_text("\n".join(map(json.dumps, self.events)))
                    with self.assertRaisesRegex(ValueError, "probe"):
                        runner.completed_thread(self.slot, tag)
                    with self.assertRaisesRegex(ValueError, "probe"):
                        runner.judge(self.task, self.slot)

    def test_failed_preflight_does_not_start_model(self):
        runner.save(self.folder / "campaign.json", dict(self.header, requested=2))
        args = argparse.Namespace(profile=frontier.LEGACY_CODEX, runs=2, policy="fixed",
                                  replay=False, resume=True, sign_key=None, vision_pilot=False)
        with patch.object(runner, "check_host"), \
                patch.object(runner, "check_dependencies", side_effect=subprocess.CalledProcessError(1, "software/check-runtime")) as probe, \
                patch.object(runner, "run_slot") as candidate:
            with self.assertRaises(subprocess.CalledProcessError):
                runner.campaign(self.task, self.folder, args)
        probe.assert_called_once_with(codex_runtime.require(codex_runtime.DEFAULT))
        candidate.assert_not_called()

    def test_dependencies_once_per_campaign(self):
        args = argparse.Namespace(profile=frontier.LEGACY_CODEX, runs=3, policy="fixed",
                                  replay=False, resume=False, sign_key=None, vision_pilot=False)
        folder = self.root / "new-campaign"
        folder.mkdir()
        def archive(task, slot, prompt, route, vision):
            slot.mkdir()
            (slot / "output").mkdir()
            harness.golden_solver(task, str(slot))
            events = copy.deepcopy(self.events)
            events[0]["thread_id"] = slot.name
            (slot / "events.jsonl").write_text("\n".join(map(json.dumps, events)))
            return runner.judge(task, slot)
        with patch.object(runner, "check_host"), \
                patch.object(runner, "check_dependencies") as probe, \
                patch.object(runner, "run_slot", side_effect=archive) as buy:
            self.assertEqual(runner.campaign(self.task, folder, args), 0)
            probe.assert_called_once()
            self.assertEqual(buy.call_count, 3)
            args.resume = True
            self.assertEqual(runner.campaign(self.task, folder, args), 0)
            args.resume, args.replay = False, True
            self.assertEqual(runner.campaign(self.task, folder, args), 0)
            probe.assert_called_once()
            self.assertEqual(buy.call_count, 3)

    def test_runtime_invalid_not_default(self):
        row = runner.judge(self.task, self.slot)
        trial = dict(self.header, rounds=[row], nRuns=1, fullPassRate=0, meanScore=row["score"])
        self.assertIsNotNone(self.detail(trial)["tier"])
        for value in ("", None, False, 0, [], {}):
            with self.subTest(value=value):
                self.task.card["evaluation"]["runtime"] = value
                with self.assertRaises(ValueError):
                    runner.exam_prompt(self.task)
                outcome = self.detail(trial)
                self.assertIsNone(outcome["tier"])
                self.assertIn("不支持 Codex", outcome["前沿档"]["缺"])

    def test_runtime_prompt_default_unchanged(self):
        # 默认 runtime 的题面必须逐字保持旧 campaign 的口径，否则 replay 会误报。
        prompt = runner.exam_prompt(self.task)
        self.assertIn("Python 3.12，含 NumPy、SciPy、pandas、RDKit、Pinocchio、"
                      "GeoPandas、pyproj、openpyxl", prompt)


    def test_runtime_markers(self):
        # 每个 runtime 的探针 marker 都要能通过；别的 marker 不能冒充。
        tags = ("macos-arm64-py3.12-sci-v3", "macos-arm64-py3.12-bio-v2",
                "macos-arm64-py3.12-ext-v3", "macos-arm64-py3.12-office-v1",
                "macos-arm64-py3.12-power-v4", "macos-arm64-py3.11-neuro-v1",
                "macos-arm64-py3.11-medical-v1", "macos-arm64-py3.12-pdf-v1")
        for tag in tags:
            marker = codex_runtime.get(tag)["probe"]["marker"]
            events = copy.deepcopy(self.events)
            events[1]["item"]["aggregated_output"] = marker
            self.events_file.write_text("\n".join(map(json.dumps, events)))
            self.assertEqual(runner.completed_thread(self.slot, tag), "thread-1")
            events[1]["item"]["aggregated_output"] = marker + "-WRONG"
            self.events_file.write_text("\n".join(map(json.dumps, events)))
            with self.assertRaisesRegex(ValueError, "missing successful"):
                runner.completed_thread(self.slot, tag)
        events[1]["item"]["aggregated_output"] = "ALE-SCI"
        self.events_file.write_text("\n".join(map(json.dumps, events)))
        with self.assertRaisesRegex(ValueError, "missing successful"):
            runner.completed_thread(self.slot)

    def test_replay_non_default_runtime(self):
        tag = "macos-arm64-py3.12-ext-v3"
        spec = codex_runtime.get(tag)
        self.task.card["evaluation"]["runtime"] = tag
        header = {**self.header, "budget": profile.budget(False, tag),
                  "taskSHA256": runner.tree_hash(Path(self.task.dir), task=True)}
        runner.save(self.folder / "campaign.json", header)
        (self.folder / "prompt.txt").write_text(runner.exam_prompt(self.task, False, spec))
        harness.golden_solver(self.task, str(self.slot))
        events = copy.deepcopy(self.events)
        events[1]["item"]["aggregated_output"] = spec["probe"]["marker"]
        self.events_file.write_text("\n".join(map(json.dumps, events)))
        report = runner.replay(self.task, self.folder)
        self.assertEqual(report["entry"]["nRuns"], 1)
        self.assertEqual(report["entry"]["budget"]["runtime"], tag)

    def test_formal_measurement_beats_pilot(self):
        # 正式 v2 实测（哪怕更旧）必须压过更新的看图试测；两种排列都不许把 L3 顶成 L4 推定。
        self.task.card["evaluation"]["visionRequired"] = True
        seen = {"images": 1, "routes": {"view_image": 1}, "evidenceSHA256": "a" * 64}
        rows = [{"thread": "p%d" % i, "outputSHA256": "a" * 64, "score": 0.0,
                 "passed": False, "vision": seen} for i in range(10)]
        pilot = dict(self.header, budget=profile.budget(True, codex_runtime.DEFAULT),
                     rounds=rows, nRuns=10, fullPassRate=0, meanScore=0,
                     measuredAt="2026-12-15")
        formal = dict(model=qc.FRONTIER_MODEL, toolset=qc.VISION_TOOLSET,
                      budget={"maxSteps": 30}, scorerVersion="1.0", nRuns=10,
                      fullPassRate=0.2, meanScore=0.5, measuredAt="2020-01-01")
        for entries in ([pilot, formal], [formal, pilot]):
            hit, _why, ver = qc._frontier_run(entries, "1.0", self.task)
            self.assertIs(hit, formal)
            self.assertEqual(ver, "frontier-v2")

    def test_invalid_runtime_is_not_default(self):
        # 只有字段缺失才用默认；显式无效值不能被 `or DEFAULT` 吞掉。
        seen = {"images": 1, "routes": {"view_image": 1}, "evidenceSHA256": "a" * 64}
        entry = dict(self.header, rounds=[{"thread": "r1", "outputSHA256": "a" * 64,
                                           "score": 0.0, "passed": False, "vision": seen}],
                     nRuns=1, fullPassRate=0, meanScore=0)
        for value in ("", None, False, 0, [], {}):
            self.task.card["evaluation"]["runtime"] = value
            self.assertEqual(codex_runtime.task_tag(self.task.card), value)
            self.assertFalse(codex_runtime.codex_ok(value))
            self.task.card["measuredDifficulty"] = [entry]
            detail = qc.difficulty_tier(self.task)[1]
            self.assertIn("不支持 Codex", detail["前沿档"]["缺"])
        with self.assertRaises(ValueError):
            runner.exam_prompt(self.task)


if __name__ == "__main__":
    unittest.main()
