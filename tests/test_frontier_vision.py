"""Cross-profile behavior with a mock CLI and synthetic, local archives only."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import n7
import n7_codex as runner
import n7_run
from pipeline import codex_profile as cp, frontier
from pipeline.tasks import load_task


class VisionSwitch(unittest.TestCase):
    def setUp(self):
        dependency_check = patch.object(runner, 'check_dependencies')
        dependency_check.start()
        self.addCleanup(dependency_check.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = shutil.copytree(next((ROOT / 'tasks/_demo').iterdir()), self.root / 'example')
        self.card = self.path / 'task_card.json'
        self.set_vision(True)
        self.folder = self.root / 'campaign'
        self.folder.mkdir()
        self.slot = self.folder / 'round-001'
        self.args = argparse.Namespace(profile=frontier.LEGACY_CODEX, runs=1, policy='fixed',
                                        replay=False, resume=False, sign_key=None, vision_pilot=True)
        self.row = dict(thread='archived', outputSHA256='a'*64, score=1.0, passed=True)
        for ctx in (redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            ctx.__enter__()
            self.addCleanup(ctx.__exit__, None, None, None)

    def set_vision(self, active):
        raw = json.loads(self.card.read_text())
        raw['evaluation']['visionRequired'] = active
        self.card.write_text(json.dumps(raw))
        self.task = load_task(self.path)

    def launch(self):
        return runner.campaign(self.task, self.folder, self.args)

    def report(self):
        return json.loads((self.folder / 'report.json').read_text())

    def archive(self, task, slot, prompt, route, vision):
        self.assertTrue(vision)
        self.assertIn('view_image', prompt)
        self.assertEqual(route.model, cp.MODEL)
        (slot / 'output').mkdir(parents=True)
        image = dict(route='view_image', sha256='a'*64, width=2, height=2, bytes=76)
        runner.save(slot / 'view_image.json', dict(images=1, routes={'view_image':1}, delivered=[image]))
        runner.save(slot / 'result.json', self.row)
        return self.row

    def test_selector_opt_in(self):
        for vision, opt, route, ok in [
                (True, True, frontier.LEGACY_CODEX, True), (True, False, frontier.LEGACY_CODEX, False),
                (True, True, 'codex-gpt63-astra', False), (True, True, 'oneapi-gpt62-sol', False),
                (False, True, frontier.LEGACY_CODEX, False), (False, False, 'codex-gpt63-astra', True)]:
            self.set_vision(vision)
            cmd = ['n7.py', '--task', str(self.path), '--out', str(self.root / 'new'),
                   '--profile', route] + (['--vision-pilot'] if opt else [])
            with self.subTest(vision=vision, opt=opt, route=route), patch.object(sys, 'argv', cmd), \
                 patch.object(n7.subprocess, 'call', return_value=0) as call:
                if ok:
                    self.assertEqual(n7.main(), 0)
                    self.assertEqual('--vision-pilot' in call.call_args.args[0], opt)
                    self.assertEqual(call.call_args.kwargs['env']['N7_WRITE_CARD'], '0')
                else:
                    with self.assertRaises(SystemExit):
                        n7.main()
                    call.assert_not_called()

    def test_cli_model_and_rollout(self):
        for route_name, vision in [(frontier.LEGACY_CODEX, True), (frontier.LEGACY_CODEX, False),
                                   ('codex-gpt63-astra', False)]:
            dest = self.root / (route_name + str(vision))
            dest.mkdir()
            route = frontier.ROUTES[route_name]
            with patch.object(runner, 'codex_bin', return_value='/mock/cli'), \
                 patch.object(runner.subprocess, 'Popen') as popen, patch.object(runner, '_rollouts', return_value=[]), \
                 patch.object(runner, 'completed_thread', return_value='mock'), patch.object(runner, 'collect_vision') as collect:
                popen.return_value.returncode = 0
                runner.candidate(self.root, dest, 'probe', [self.path], route, vision)
                cmd = popen.call_args.args[0]
                self.assertEqual(cmd.count('--ephemeral'), int(not vision))
                self.assertEqual(cmd[cmd.index('--model') + 1], route.model)
                self.assertEqual(cmd[0], '/mock/cli')
                self.assertEqual(collect.call_count, int(vision))

    def test_pixel_probe_requires_exact_digits_and_actual_tool(self):
        def simulate(answer, route):
            def candidate(work, slot, *args, **kwargs):
                (work / 'output/answer.txt').write_text(answer)
            with patch.object(runner, 'check_setup'), patch.object(runner, 'runtime'), \
                 patch.object(runner.secrets, 'randbelow', return_value=3742), \
                 patch.object(runner, 'candidate', side_effect=candidate), \
                 patch.object(runner, 'vision_summary', return_value={'images':1,'routes':{route:1}}):
                runner.probe_vision(self.root / 'unused.pub')
        simulate('4742\n', 'view_image')
        with self.assertRaisesRegex(ValueError, 'digits'):
            simulate('147420', 'view_image')
        with self.assertRaisesRegex(ValueError, 'view_image'):
            simulate('4742', 'image')

    def test_absolute_path_hint_and_legacy_replay(self):
        with patch.object(runner, 'check_host'), patch.object(runner, 'run_slot', side_effect=self.archive), \
             patch.object(runner, 'judge', return_value=self.row):
            self.assertEqual(self.launch(), 0)
            prompt = self.folder / "prompt.txt"
            self.assertIn("绝对路径", prompt.read_text())
            old = runner.exam_prompt(self.task, True, absolute_hint=False)
            self.assertNotIn("绝对路径", old)
            prompt.write_text(old)
            self.assertEqual(runner.replay(self.task, self.folder), self.report())
            prompt.write_text(old + "changed")
            with self.assertRaisesRegex(ValueError, "exam prompt changed"):
                runner.replay(self.task, self.folder)

    def test_vision_not_written(self):
        before = self.card.read_bytes()
        with patch.object(runner, 'check_host'), patch.object(runner, 'run_slot', side_effect=self.archive), \
             patch.object(runner, 'judge', return_value=self.row):
            self.assertEqual(self.launch(), 0)
            entry = self.report()['entry']
            self.assertTrue(cp.valid_entry(entry, self.task.task_id, entry['scorerVersion'], vision=True))
            self.assertFalse(cp.valid_entry(entry, self.task.task_id, entry['scorerVersion'], vision=False))
            self.assertFalse(n7_run.write_card(self.task, entry)[0])
            self.assertEqual(before, self.card.read_bytes())
            with patch.object(sys, 'argv', ['n7_run.py', '--write-card', '--from', str(self.folder / 'report.json')]), \
                 self.assertRaisesRegex(SystemExit, '不可回填'):
                n7_run.main()

    def test_damaged_evidence_never_buys_replacement(self):
        with patch.object(runner, 'check_host'), patch.object(runner, 'run_slot', side_effect=self.archive) as buy, \
             patch.object(runner, 'judge', return_value=self.row):
            self.assertEqual(self.launch(), 0)
            (self.slot / 'view_image.json').unlink()
            self.args.resume = True
            self.assertEqual(self.launch(), 1)
            self.assertEqual(self.report()['entry']['nRuns'], 0)
            self.assertTrue(self.report()['_faults'])
            self.args.sign_key, self.args.replay = self.root / 'unused', True
            with patch.object(runner.subprocess, 'run') as sign, self.assertRaisesRegex(ValueError, 'incomplete'):
                self.launch()
            self.assertFalse(sign.called)
            buy.assert_called_once()

    def test_vision_judge_outage(self):
        def outage(*args):
            self.archive(*args)
            (self.slot / 'result.json').unlink()
            raise runner.JudgeUnavailable('offline')
        with patch.object(runner, 'check_host'), patch.object(runner, 'run_slot', side_effect=outage) as buy, \
             patch.object(runner, 'judge', return_value=self.row) as judge:
            self.assertEqual(self.launch(), 1)
            judge.assert_not_called()
            self.assertEqual(self.report()['_pendingJudge'], ['round-001'])
            self.args.resume = True
            self.assertEqual(self.launch(), 0)
            self.assertEqual(self.report()['entry']['rounds'][0]['vision']['images'], 1)
            buy.assert_called_once()
            judge.assert_called_once()

    def test_legacy_vision_replay_only(self):
        with patch.object(runner, 'check_host'), patch.object(runner, 'run_slot', side_effect=self.archive) as buy, \
             patch.object(runner, 'judge', return_value=self.row):
            self.assertEqual(self.launch(), 0)
            file = self.folder / 'campaign.json'
            raw = json.loads(file.read_text())
            runner.save(file, dict(raw, profile=cp.LEGACY_VISION_PROFILE, toolset=cp.LEGACY_VISION_TOOLSET))
            self.args.resume = True
            with self.assertRaisesRegex(ValueError, 'offline replay only'):
                self.launch()
            self.args.resume, self.args.replay = False, True
            self.assertEqual(self.launch(), 0)
            self.assertTrue(cp.is_legacy(self.report()['entry']))
            self.args.sign_key = self.root / 'unused'
            with self.assertRaisesRegex(ValueError, 'offline replay only'):
                self.launch()
            buy.assert_called_once()

    def test_changed_exam_does_not_resume_or_sign(self):
        with patch.object(runner, 'check_host'), patch.object(runner, 'run_slot', side_effect=self.archive) as buy, \
             patch.object(runner, 'judge', return_value=self.row):
            self.assertEqual(self.launch(), 0)
            self.set_vision(False)
            self.args.resume, self.args.vision_pilot = True, False
            with self.assertRaisesRegex(ValueError, 'offline replay only'):
                self.launch()
            self.args.replay, self.args.sign_key = True, self.root / 'unused'
            with self.assertRaisesRegex(ValueError, 'offline replay only'):
                self.launch()
            buy.assert_called_once()

    def test_astra_cannot_use_vision_profile(self):
        self.args.profile = 'codex-gpt63-astra'
        with patch.object(runner, 'check_host') as host, patch.object(runner, 'run_slot') as buy:
            with self.assertRaisesRegex(ValueError, 'vision pilot only'):
                self.launch()
            host.assert_not_called()
            buy.assert_not_called()
            with self.assertRaises(ValueError):
                runner.campaign_identity(self.args.profile, True)


if __name__ == '__main__':
    unittest.main()
