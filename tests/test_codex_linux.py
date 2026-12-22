"""Linux examination protocol. No model, network or private tasks are used."""
import argparse
import copy
import hashlib
import json
import os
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
from pipeline import codex_linux as linux, codex_profile as profile, codex_runtime, frontier, qc
from pipeline.tasks import load_task

TAG = "linux-amd64-test-only"
SPEC = dict(codex=True, backend=linux.BACKEND, platform="darwin-arm64", dockerPlatform="linux/arm64",
            imageID="sha256:" + "d"*64, suite="python", prompt="synthetic Python",
            probe={"marker": "ALE-TEST-LINUX"}, cpus=2, memoryMiB=1024)


class LinuxRuntime(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / "exam"
        for name in linux.DIRECTORIES:
            (self.work / name).mkdir(parents=True)
        self.spec = copy.deepcopy(SPEC)
        reg = patch.dict(codex_runtime.RUNTIMES, {TAG: self.spec})
        reg.start()
        self.addCleanup(reg.stop)
        self.task = load_task(shutil.copytree(next((ROOT / "tasks/_demo").iterdir()), self.root / "task"))
        self.task.card["evaluation"].update(runtime=TAG, codexProfile=linux.PROFILE)
        runner.save(Path(self.task.dir) / "task_card.json", self.task.card)
        self.folder = self.root / "campaign"
        self.folder.mkdir()
        self.args = argparse.Namespace(profile=frontier.LEGACY_CODEX, runs=10, policy="reject4",
                                       vision_pilot=False, replay=False, resume=False, sign_key=None)

    def test_strict_spec(self):
        linux.validate(self.spec)
        for key, bad in (("backend", "unknown"), ("platform", "linux"), ("imageID", "tag:latest"),
                         ("memoryMiB", 2), ("cpus", True), ("probe", {"marker": "unexpected"}),
                         ("dockerPlatform", "arm64"), ("suite", "not found")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                linux.validate({**self.spec, key:bad})

    def test_docker_boundary(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY":"secret-never-exported"}):
            cmd = linux.docker_command(self.spec, self.work, "only-a-test", 100)
        for arg in ("--pull=never", "--read-only", "--cap-drop=ALL", "--network=none",
                    "--security-opt=no-new-privileges", "--pids-limit=512", self.spec["imageID"]):
            self.assertIn(arg, cmd)
        mounts = [x for x in cmd if x.startswith("type=bind,")]
        self.assertEqual(len(mounts), 4)
        self.assertEqual(len([x for x in mounts if x.endswith(",readonly")]), 2)
        self.assertTrue(all("docker.sock" not in x and "secret-never-exported" not in x for x in cmd))
        (self.work / "input").rmdir()
        (self.work / "input").symlink_to(self.root)
        with self.assertRaises(ValueError):
            linux.docker_command(self.spec, self.work, "no-symlinks", 100)
        with self.assertRaises(ValueError):
            runner.exam_filesystem([self.root], linux=True)

    def test_queue_rejects_links_pipes_and_oversize(self):
        linux.prepare(self.work)
        q = self.work / "_linux"
        fd = os.open(q, os.O_RDONLY | os.O_DIRECTORY)
        try:
            (q / "too-long").write_bytes(b"x" * (linux.MAX_REQUEST + 1))
            (q / "link").symlink_to(self.root / "task/task_card.json")
            os.link(self.root / "task/task_card.json", q / "hard")
            os.mkfifo(q / "pipe")
            for name in ("too-long", "link", "hard", "pipe"):
                with self.subTest(name=name), self.assertRaises((ValueError,OSError)):
                    linux._request(fd, name)
            with self.assertRaises(FileExistsError):
                linux._reply(fd, "link", b"no write")
        finally:
            os.close(fd)

    def test_default_unchanged_and_no_implicit_grants(self):
        self.assertEqual(profile.budget(), profile.BUDGET)
        self.assertFalse(codex_runtime.codex_ok("examinee-qgis"))
        self.assertIsNone(profile.registration(TAG))
        self.assertNotIn(TAG, profile.QUALIFIED[linux.PROFILE]["runtimes"])
        with patch.object(runner, "candidate") as buy, self.assertRaisesRegex(ValueError, "not qualified"):
            runner.campaign(self.task, self.folder, self.args)
        buy.assert_not_called()
        self.assertFalse((self.folder / "campaign.json").exists())
        with self.assertRaisesRegex(ValueError, "pinned"):
            runner.campaign_identity("codex-gpt63-astra", tag=TAG)
        self.task.card["evaluation"]["codexProfile"] = profile.PROFILE
        with self.assertRaisesRegex(ValueError, "separate"):
            runner.campaign(self.task, self.folder, self.args)

    def test_registration_is_bound_to_image_host_and_limits(self):
        reg = dict(ruler="test-linux", publicKeys={"test":"test"},
                   runtimes={TAG:linux.identity(self.spec)["runtimeSHA256"]})
        with patch.dict(profile.QUALIFIED, {linux.PROFILE:reg}):
            self.assertEqual(profile.registration(TAG), reg)
            for k, v in (("imageID","sha256:"+"a"*64), ("cpus",4),
                         ("platform","linux-x86_64"), ("dockerPlatform","linux/amd64")):
                with self.subTest(k=k), patch.dict(self.spec, {k:v}):
                    self.assertIsNone(profile.registration(TAG))
            with patch.dict(reg, ruler=profile.QUALIFIED[profile.PROFILE]["ruler"]):
                self.assertIsNone(profile.registration(TAG))
            with patch.object(runner, "check_login"), patch.object(runner, "candidate") as buy, \
                    patch.object(linux, "smoke", side_effect=RuntimeError("bad guest")), \
                    self.assertRaisesRegex(RuntimeError, "bad guest"):
                runner.campaign(self.task, self.folder, self.args)
            buy.assert_not_called()

    def archive(self, n=1):
        header = dict(runner.campaign_identity(self.args.profile, tag=TAG), taskId=self.task.task_id,
                      scorerVersion="1.0", requested=n, measuredAt="2026-12-22",
                      taskSHA256=runner.tree_hash(Path(self.task.dir), task=True))
        runner.save(self.folder / "campaign.json", header)
        (self.folder/"prompt.txt").write_text(runner.exam_prompt(self.task))
        probe = (linux._PROBE + linux.SUITES[self.spec["suite"]] + "\n").encode()
        calls = [dict(kind=kind,exit=0,elapsedMs=1,scriptSHA256=hashlib.sha256(body).hexdigest(),
                      replySHA256="a"*64) for kind,body in (("probe",probe),("run",b"true"))]
        for i in range(n):
            slot = self.folder/("round-%03d"%(i+1))
            (slot/"output").mkdir(parents=True)
            events = [{"type":"thread.started","thread_id":"test-"+str(i)},
                      {"type":"item.completed", "item":{"type":"command_execution","exit_code":0,
                         "aggregated_output":self.spec["probe"]["marker"]}},
                      {"type":"turn.completed","usage":{"input_tokens":100,"output_tokens":10}}]
            for name, lines in (("events",events),("linux",calls)):
                (slot/(name+".jsonl")).write_text("\n".join(map(json.dumps,lines)))
            runner.save(slot / "submission.json", runner.submission(self.task, slot))
        return slot

    def test_replay_requires_usage_and_real_tool_receipt(self):
        slot = self.archive()
        entry = runner.replay(self.task, self.folder)["entry"]
        self.assertTrue(profile.valid_entry(entry, self.task.task_id, "1.0", linux.PROFILE))
        self.assertFalse(profile.valid_entry(entry, self.task.task_id, "1.0", profile.PROFILE))
        self.assertFalse(profile.valid_entry(dict(entry,profile=profile.PROFILE), self.task.task_id, "1.0"))
        with patch.dict(self.spec, {"cpus": 4}), self.assertRaisesRegex(ValueError, "changed"):
            runner.replay(self.task, self.folder)
        log = slot/"linux.jsonl"
        saved = log.read_text()
        log.write_text(saved.splitlines()[0])
        with self.assertRaisesRegex(ValueError, "usage"):
            runner.replay(self.task, self.folder)
        log.write_text(saved)
        events = slot/"events.jsonl"
        data = events.read_text()
        events.write_text(data.replace('"input_tokens": 100', '"input_tokens": -1'))
        with self.assertRaisesRegex(ValueError, "usage"):
            runner.replay(self.task, self.folder)
        events.write_text(data.replace('"input_tokens": 100', '"input_tokens": 101'))
        with self.assertRaisesRegex(ValueError, "differs"):
            runner.replay(self.task, self.folder)

    def test_pending_judge_checks_original_output_before_replay(self):
        slot = self.archive()
        with patch.object(runner.harness, "evaluate", side_effect=RuntimeError("judge offline")):
            pending = runner.replay(self.task, self.folder)
        self.assertEqual(pending["_pendingJudge"], [slot.name])
        self.assertEqual(pending["entry"]["nRuns"], 0)
        self.assertFalse((slot / "result.json").exists())
        (slot / "output/new").write_bytes(b"changed")
        with patch.object(runner.harness, "evaluate") as evaluate, self.assertRaisesRegex(ValueError, "differs"):
            runner.replay(self.task, self.folder)
        evaluate.assert_not_called()

    def test_registered_runtimes_do_not_inherit_qualification(self):
        keys = profile.QUALIFIED[linux.PROFILE]["publicKeys"]
        old = profile.QUALIFIED[profile.PROFILE]["publicKeys"]
        self.assertFalse({tuple(k.split()[:2]) for k in keys.values()} &
                         {tuple(k.split()[:2]) for k in old.values()})
        for tag in ("linux-amd64-godot472-v1", "linux-amd64-web-v1"):
            spec = codex_runtime.require(tag)
            self.assertEqual(profile.runtime_profile(tag), linux.PROFILE)
            self.assertEqual(profile.registration(tag)["ruler"], linux.PROFILE)
            self.assertEqual(profile.budget(False,tag)["linux"]["dockerPlatform"], "linux/arm64")
            self.assertEqual(profile.budget(False,tag)["linux"]["guest"], "linux/amd64")
            self.assertNotEqual(profile.budget(False,tag), profile.BUDGET)
            self.assertEqual(spec["memoryMiB"],3072)
            self.assertEqual(spec["cpus"],2)
            self.assertIn("software/linux", runner.exam_prompt(self.task, spec=spec))
            with patch.dict(spec, {"dockerPlatform":"linux/amd64"}):
                self.assertIsNone(profile.registration(tag))

    def test_native_cli_reexec_is_file_only_and_transport_opt_in(self):
        exe = self.root / 'cli with spaces'
        exe.write_bytes(b"synthetic")
        exe.chmod(0o700)
        proxy = "http://127.0.0.1:9999"
        with patch.dict(os.environ, {"N7_CODEX_BIN": str(exe), "OPENAI_API_KEY": "hidden",
                                     "HTTPS_PROXY": "do-not-inherit"}, clear=True):
            with patch.object(sys, "platform", "linux"):
                fs = runner.exam_filesystem([], linux=True)
                self.assertIn(json.dumps(str(exe)) + '="read"', fs)
                self.assertNotIn(json.dumps(str(exe.parent)), fs)
                self.assertIn('":slash_tmp"="deny"', fs)
                self.assertNotIn("HTTPS_PROXY", runner.cli_env())
                os.environ["N7_CODEX_HTTPS_PROXY"] = proxy
                self.assertEqual(runner.cli_env(), {"HTTPS_PROXY": proxy})
                self.assertNotIn(proxy, str(linux.docker_command(self.spec, self.work, "test", 1)))
                with self.assertRaises(ValueError):
                    runner.exam_filesystem([self.root], linux=True)
            with patch.object(sys, "platform", "darwin"):
                self.assertNotIn(str(exe), runner.exam_filesystem([], linux=True))
                self.assertNotIn("HTTPS_PROXY", runner.cli_env())

    def test_native_gis_registration_is_bound_to_host_cli_and_resources(self):
        tag = "linux-amd64-gis-v1"
        spec = codex_runtime.require(tag)
        self.assertEqual(profile.registration(tag)["ruler"], linux.PROFILE)
        actual = profile.budget(False, tag)["linux"]
        self.assertEqual(actual["platform"], "linux-x86_64")
        self.assertEqual(actual["dockerPlatform"], "linux/amd64")
        self.assertEqual((actual["cpus"], actual["memoryMiB"]), (4, 15259))
        self.assertEqual(actual["suite"], "gis")
        for change in ({"cpus": 2}, {"memoryMiB": 15258}, {"platform": "darwin-arm64"},
                       {"cliSHA256": "1"*64}, {"imageID": "sha256:" + "a"*64}):
            with self.subTest(change=change), patch.dict(spec, change):
                self.assertIsNone(profile.registration(tag))
        with patch.object(codex_runtime, "host_tag", return_value="darwin-arm64"), \
                self.assertRaisesRegex(ValueError, "requires linux-x86_64"):
            runner.check_host(spec)

    def test_operator_lock_cannot_overlap(self):
        with patch.object(Path, "home", return_value=self.root), linux.operator_lock():
            with self.assertRaisesRegex(RuntimeError, "another Linux"):
                with linux.operator_lock():
                    self.fail("double admission")

    def test_early_stop_and_persistent_usage_fault(self):
        def run(fault):
            self.args.resume = False
            reg = dict(ruler="test-linux",publicKeys={"test":"temporary"},
                       runtimes={TAG:linux.identity(self.spec)["runtimeSHA256"]})
            results = {}
            def buy(task,slot,*args):
                slot.mkdir()
                (slot / "output").mkdir()
                if fault:
                    raise ValueError("missing usage")
                row = dict(thread=slot.name,outputSHA256="0"*64,passed=True,score=1.0,
                           linux=dict(usage={"input_tokens":1,"output_tokens":1},
                                      commands=1,eventsSHA256="1"*64,callsSHA256="2"*64))
                results[slot] = row
                runner.save(slot / "result.json",row)
                return row
            with patch.dict(profile.QUALIFIED, {linux.PROFILE:reg}), \
                    patch.object(runner,"check_login"), patch.object(runner,"check_dependencies",return_value={}), \
                    patch.object(runner,"run_slot",side_effect=buy) as launch, \
                    patch.object(runner,"judge",side_effect=lambda task,slot: results[slot]):
                expected = 1 if fault else 0
                for resume in (False, True):
                    self.args.resume = resume
                    self.assertEqual(runner.campaign(self.task,self.folder,self.args),expected)
                    rep = json.loads((self.folder/"report.json").read_text())
                    self.assertTrue(rep["_partial"])
                    if fault:
                        self.assertEqual(rep["_faults"],["round-001"])
                        self.assertEqual(rep["entry"]["nRuns"],0)
                        self.assertIsNone(rep["entry"]["meanScore"])
                        self.assertEqual(launch.call_count,1)
                    else:
                        self.assertTrue(rep["_screen"]["notForGrading"])
                        self.assertEqual(rep["entry"]["nRuns"],4)
                        self.assertEqual(launch.call_count,4)
        run(False)
        self.folder = self.root / "fault"
        self.folder.mkdir()
        run(True)

    def test_unsigned_profile_and_resource_limits_rejected(self):
        self.args.policy = "fixed"
        for runs in (0,11):
            self.args.runs = runs
            with patch.object(profile,"registration",return_value={"ruler":"test"}), \
                    patch.object(runner,"check_login") as login, self.assertRaisesRegex(ValueError,"at most 10"):
                runner.campaign(self.task,self.folder,self.args)
            login.assert_not_called()
        for vals in ({"Architecture":"amd64","NCPU":2,"MemTotal":2**31},
                     {"Architecture":"arm64","NCPU":2,"MemTotal":2**27},
                     {"Architecture":"arm64","NCPU":1,"MemTotal":2**31}):
            with patch.object(linux.os,"getuid",return_value=1000), \
                    patch.object(linux.os,"getgid",return_value=1000), \
                    patch.object(linux.os,"uname",return_value=argparse.Namespace(machine="arm64")), \
                    patch.object(linux.sys,"platform","darwin"), \
                    patch.object(linux.subprocess,"check_output",return_value=json.dumps(dict(vals,OSType="linux"))), \
                    self.assertRaisesRegex(ValueError,"architecture|capacity"):
                linux.inspect_image(self.spec)

    def test_timeout_stops_without_reply_or_second_tool(self):
        import time
        linux.prepare(self.work)
        directory = self.work / "_linux"
        (directory/"ABCDEFGHIJ.req").write_bytes(b"probe\n")
        child = argparse.Namespace(poll=lambda: None)
        with patch.object(linux,"execute",return_value=(124,b"")) as run, \
                self.assertRaisesRegex(RuntimeError,"timeout"):
            linux.serve(child,self.spec,self.work,self.root/"calls",time.monotonic()+2)
        run.assert_called_once()
        self.assertFalse((directory/"ABCDEFGHIJ.ready").exists())
        self.assertEqual(json.loads((self.root/"calls").read_text())["exit"],124)

    def test_inner_timeout_returns_status_and_accepts_next_command(self):
        import time
        linux.prepare(self.work)
        directory = self.work / "_linux"
        for i, data in enumerate((b"probe\n", b"run\ntimeout 1 sleep 5", b"run\ntrue")):
            (directory / ("%010d.req" % i)).write_bytes(data)
        child = argparse.Namespace(poll=lambda: 0 if (directory/"0000000002.ready").exists() else None)
        with patch.object(linux, "execute", side_effect=[(0,b""),(124,b"timed out"),(0,b"ok")]):
            records = linux.serve(child, self.spec, self.work, self.root/"calls", time.monotonic()+500)
        self.assertEqual([c["exit"] for c in records], [0,124,0])
        self.assertEqual(records[1]["limitSeconds"], linux.MAX_SECONDS)
        self.assertEqual((directory/"0000000001.code").read_bytes(), b"124\n")
        self.assertEqual((directory/"0000000001.out").read_bytes(), b"timed out")
        self.assertEqual((directory/"0000000002.out").read_bytes(), b"ok")

    def test_outer_timeout_near_shortened_deadline_still_stops(self):
        linux.prepare(self.work)
        directory = self.work / "_linux"
        (directory/"0000000000.req").write_bytes(b"probe\n")
        (directory/"0000000001.req").write_bytes(b"run\nsleep 500")
        child = argparse.Namespace(poll=lambda: None)
        with patch.object(linux,"execute",side_effect=[(0,b""),(124,b"")]), \
                patch.object(linux.time,"monotonic",side_effect=[0,0,0,1,9.5]), \
                self.assertRaisesRegex(RuntimeError, "Linux command timeout"):
            linux.serve(child, self.spec, self.work, self.root/"calls", 10)
        row = json.loads((self.root/"calls").read_text().splitlines()[-1])
        self.assertEqual((row["limitSeconds"], row["elapsedMs"]), (9,8500))
        self.assertFalse((directory/"0000000001.ready").exists())

    def test_replay_only_allows_unambiguously_early_124(self):
        slot = self.archive()
        log = slot / "linux.jsonl"
        probe, command = map(json.loads, log.read_text().splitlines())
        command.update(exit=124, elapsedMs=115893)
        def check(**fields):
            log.write_text(json.dumps(probe)+"\n"+json.dumps({**command, **fields})+"\n")
            return linux.receipt(slot,self.spec)
        self.assertEqual(check(limitSeconds=300)["commands"],1)
        for bad in ({}, {"limitSeconds":116}, {"limitSeconds":115}, {"limitSeconds":301},
                    {"limitSeconds":300.0}, {"limitSeconds":True}, {"limitSeconds":300,"elapsedMs":-1},
                    {"limitSeconds":300,"elapsedMs":299000}, {"limitSeconds":300,"elapsedMs":300000},
                    {"limitSeconds":300,"exit":137}, {"limitSeconds":300,"exit":125},
                    {"limitSeconds":300,"kind":"probe"}):
            with self.subTest(fields=bad), self.assertRaisesRegex(ValueError,"invalid Linux evidence"):
                check(**bad)

    def test_linux_signing_and_qc_are_separate(self):
        # Ephemeral test key and synthetic archive; no changes to the production registry.
        self.archive(10)
        self.args.replay = True
        key = self.root / "test"
        subprocess.run(["ssh-keygen","-q","-t","ed25519","-N","","-f",str(key)], check=True)
        self.args.sign_key = key
        with self.assertRaisesRegex(ValueError, "not qualified"):
            runner.campaign(self.task, self.folder, self.args)
        reg = dict(ruler="test-linux", publicKeys={"test":key.with_suffix(".pub").read_text().strip()},
                   runtimes={TAG:linux.identity(self.spec)["runtimeSHA256"]})
        with patch.dict(profile.QUALIFIED, {linux.PROFILE:reg}):
            self.assertEqual(runner.campaign(self.task, self.folder, self.args), 0)
            entry = json.loads((self.folder/"report.json").read_text())["entry"]
            self.assertEqual(profile.verified_ruler(entry), "test-linux")
            self.assertEqual(qc._frontier_run([entry],"1.0",self.task)[2], "test-linux")
            self.assertIsNone(profile.verified_ruler({**entry, "profile": profile.PROFILE}))
            self.assertIsNone(profile.verified_ruler({**entry, "budget": profile.BUDGET}))
            with patch.dict(self.spec, {"memoryMiB":2048}):
                self.assertIsNone(profile.verified_ruler(entry))
        self.assertIsNone(profile.verified_ruler(entry))


if __name__ == "__main__":
    unittest.main()
