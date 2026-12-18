"""Offline profile/early stop invariants. No model, login or real tasks needed."""
import io
import itertools
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import n7
import n7_codex
import n7_run
from pipeline import codex_profile, frontier, llm, qc
from pipeline.config import LLMConfig


class ProfileTests(unittest.TestCase):
    def test_all_sequences(self):
        for bits in itertools.product((True, False), repeat=10):
            # Pass/fail comes from the scorer's strict boolean, not a score equality test.
            rows = [{'passed': b, 'score': 1.0} for b in bits]
            for policy in ('fixed', 'reject4'):
                state = dict(slots_done=0, runs=[], faults=[], errors=[])
                source = iter(rows)
                done = n7_run.collect_runs(lambda _: next(source), 10, state, 0, 1,
                                           log=lambda _: None, policy=policy)
                stop = frontier.screen(state['runs'], policy)
                if done:
                    self.assertEqual(state['runs'], [dict(r, slot='run%d' % (i+1)) for i,r in enumerate(rows)])
                    self.assertIsNone(stop)
                    self.assertTrue(policy == 'fixed' or sum(bits[:9]) < 4)
                else:
                    self.assertEqual(policy, 'reject4')
                    self.assertEqual(stop['full'], 4)
                    self.assertGreater(sum(bits), 3)
                    self.assertLess(stop['valid'], 10)

    def test_codex_reject4_never_signs_or_resumes_a_screened_report(self):
        task = n7_run.tasks.load_task(next((ROOT / 'tasks/_demo').iterdir()))
        args = n7_codex.argparse.Namespace(profile=frontier.LEGACY_CODEX, runs=10, policy='reject4',
                                          replay=False, resume=False, sign_key=None)
        with tempfile.TemporaryDirectory() as t:
            folder = Path(t)
            outcomes = iter((True, False, True, True, True))
            calls = {}

            def archived(_task, dest, *_args):
                row = dict(thread=dest.name, score=1.0, passed=next(outcomes), outputSHA256='a'*64)
                dest.mkdir()
                n7_codex.save(dest / 'result.json', row)
                calls[dest] = row
                return row

            with patch.dict(os.environ, {'N7_PROFILE': frontier.LEGACY_CODEX}), \
                 patch.object(n7_codex, 'check_host'), patch.object(n7_codex, 'check_dependencies'), \
                 patch.object(n7_codex, 'run_slot', side_effect=archived) as launch, \
                 patch.object(n7_codex, 'judge', side_effect=lambda _t, slot: calls[slot]), \
                 patch.object(n7_codex.subprocess, 'run') as sign:
                self.assertEqual(n7_codex.campaign(task, folder, args), 0)
                path = folder / 'report.json'
                report = json.loads(path.read_text())
                self.assertTrue(report['_partial'])
                self.assertEqual(report['entry']['nRuns'], 5)
                self.assertEqual(report['_screen']['full'], 4)
                self.assertEqual(report['_screen']['possibleFullAt10'], [4, 9])
                self.assertEqual(report['entry']['meanScore'], 1.0)
                self.assertEqual(report['entry']['fullPassRate'], 0.8)
                self.assertTrue(report['_screen']['notForGrading'])
                self.assertFalse(n7_run.complete_report(report))
                with patch.object(sys, 'argv', ['n7_run.py', '--write-card', '--from', str(path)]), \
                     self.assertRaisesRegex(SystemExit, '不可回填'):
                    n7_run.main()
                args.resume = True
                self.assertEqual(n7_codex.campaign(task, folder, args), 0)
                self.assertEqual(launch.call_count, 5)
                args.replay, args.sign_key = True, folder / 'unused'
                with self.assertRaisesRegex(ValueError, 'cannot sign an incomplete'):
                    n7_codex.campaign(task, folder, args)
                sign.assert_not_called()

    def test_identity(self):
        client = llm.OpenAICompatClient(LLMConfig(model='gpt-6.2-sol', api_key='dummy', api_base='https://test.invalid'))
        client.expected_response = 'gpt-6.2-sol'
        for stream in ('1', '0'):
            for actual in ('gpt-6.2-sol', 'gpt-6.1-sol', None):
                packet = {'choices': [{'message': {'content':'ok'}, 'delta': {'content':'ok'}, 'finish_reason':'stop'}]}
                if actual:
                    packet['model'] = actual
                data = json.dumps(packet)
                if stream == '1':
                    data = 'data: ' + data + '\n\ndata: [DONE]\n'
                response = io.BytesIO(data.encode())
                response.headers = {}
                with patch.dict(os.environ, {'ALE_LLM_STREAM':stream}), patch.object(llm, '_ssl_context'), \
                     patch.object(llm.urllib.request, 'urlopen', return_value=response) as call:
                    if actual == client.expected_response:
                        self.assertEqual(client.chat([]).model, actual)
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'responseModel'):
                            client.chat([])
                    self.assertEqual(call.call_count, 1)
        name = client.expected_response
        content = b'data: {"model":"gpt-6.2-sol","choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}'
        self.assertEqual(llm._read_stream([content, b'data: {"choices":[],"usage":{"total_tokens":4}}',
                                          b'data: [DONE]'], name)['model'], name)
        for chunks, message in (([content], '未完整结束'),
                                ([b'data: {"model":"gpt-6.2-sol"}', b'data: [DONE]'], 'finish_reason'),
                                ([content, b'data: {"error":{"message":"upstream_error"}}'], 'upstream_error'),
                                ([content, b'data: {"model":"wrong"}'], 'responseModel')):
            with self.assertRaisesRegex(llm.GatewayMeasurementFault, message):
                llm._read_stream(chunks, name)

    def test_first_fault_is_not_scored(self):
        state = dict(slots_done=0, runs=[], errors=[], faults=[])
        flushed = []
        with patch.object(llm.OpenAICompatClient, 'chat', side_effect=llm.GatewayMeasurementFault('truncated')) as chat:
            client = llm.OpenAICompatClient(LLMConfig())
            done = n7_run.collect_runs(lambda _: client.chat([]), 10, state, 0, 1,
                                       flush=lambda: flushed.append(state['slots_done']), log=lambda _: None)
        self.assertFalse(done)
        self.assertEqual(chat.call_count, 1)
        self.assertEqual(state['runs'], [])
        self.assertEqual(flushed, [1])
        self.assertIn('truncated', state['faults'][0]['error'])

    def test_resume_and_write(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / 'out.json'
            entry = dict(profile='oneapi-gpt62-sol', pilot=True, taskSHA256='abc', responseModel='a',
                         expectedResponseModel='a', nRuns=1, budget={'maxSteps':80},
                         selectorConfig={'policy': 'fixed', 'imageId': 'img-a'})
            report = dict(entry=entry, task_id='t', _perRun=[{'passed':True, 'responseModel':'a'}],
                          _runsRequested=10)
            f.write_text(json.dumps(report))
            self.assertEqual(len(n7_run._load_resume(f, 't', entry, 10)[0]), 1)
            for key in ('profile','budget','taskSHA256','expectedResponseModel','selectorConfig'):
                with self.assertRaises(SystemExit):
                    n7_run._load_resume(f, 't', dict(entry, **{key:'different'}), 10)
            with self.assertRaisesRegex(SystemExit, 'trial count'):
                n7_run._load_resume(f, 't', entry, 9)
            report['_perRun'][0]['responseModel'] = 'wrong'
            f.write_text(json.dumps(report))
            with self.assertRaisesRegex(SystemExit, 'responseModel'):
                n7_run._load_resume(f, 't', entry, 10)
            self.assertFalse(n7_run.write_card(None, entry)[0])
            with patch.object(sys, 'argv', ['n7_run.py','--write-card','--from',str(f)]), self.assertRaises(SystemExit):
                n7_run.main()

    def test_gateway_checkpoint_round_trip(self):
        task = next((ROOT / 'tasks/_demo').iterdir())
        with tempfile.TemporaryDirectory() as t:
            out = Path(t) / 'result.json'
            route = frontier.ROUTES['oneapi-gpt62-sol']
            env = {'N7_TASK': str(task), 'N7_OUT': str(out), 'N7_RUNS': '2', 'N7_POLICY': 'fixed',
                   'N7_PROFILE': 'oneapi-gpt62-sol', 'N7_MODE': 'agent', 'ALE_RUN_SANDBOX': 'docker',
                   'ALE_RUN_PYTHON_TIMEOUT': '600', 'ALE_LLM_MAX_TOKENS': '32000',
                   'ALE_LLM_API_BASE': 'https://test.invalid', 'N7_RESUME': '0'}
            cfg = n7_run.PipelineConfig(llm=LLMConfig(provider='openai', model=route.model,
                                                       api_key='dummy', api_base='https://test.invalid'))

            def good(_task, client, *_args, **kwargs):
                self.assertTrue(out.is_file(), 'checkpoint must precede the first call')
                client.response_model = route.response
                return True, {'score': 1.0, 'passed': True, 'trace_dir': kwargs['trace_dir']}

            with patch.dict(os.environ, env, clear=True), patch.object(sys, 'argv', ['n7_run.py']), \
                 patch.object(n7_run, 'PipelineConfig', return_value=cfg), \
                 patch('pipeline.docker_sandbox.probe', return_value={'imageId': 'image-a'}), \
                 patch.object(n7_run.agentsolve, 'agent_solve') as agent:
                attempts = iter((True, False))

                def first_process(*args, **kwargs):
                    if next(attempts):
                        return good(*args, **kwargs)
                    # A later slot that produces no model evidence cannot reuse run1's identity.
                    return True, {'score': 1.0, 'passed': True}

                agent.side_effect = first_process
                with self.assertRaises(SystemExit) as exc:
                    n7_run.main()
                self.assertEqual(exc.exception.code, 3)
                partial = json.loads(out.read_text())
                self.assertTrue(partial['_partial'])
                self.assertEqual(partial['entry']['nRuns'], 1)
                self.assertEqual(partial['_perRun'][0]['responseModel'], route.response)
                self.assertEqual(partial['entry']['responseModel'], route.response)
                self.assertEqual(partial['_slotsDone'], 2)
                self.assertIn('没有可核验的实际模型响应', partial['_faults'][0]['error'])
                os.environ['N7_RESUME'] = '1'
                agent.side_effect = good
                n7_run.main()
                done = json.loads(out.read_text())
                self.assertTrue(n7_run.complete_report(done))
                self.assertTrue(done['entry']['pilot'])
                self.assertEqual([r['slot'] for r in done['_perRun']], ['run1', 'run3'])
                self.assertEqual(len(done['_faults']), 1)

    def test_switch(self):
        task = next((ROOT / 'tasks/_demo').iterdir())
        with tempfile.TemporaryDirectory() as t:
            for name, route in frontier.ROUTES.items():
                args = ['n7.py', '--task', str(task), '--profile', name, '--out', t+'/trial.json']
                with patch.object(sys, 'argv', args), patch.dict(os.environ, {'N7_MAX_STEPS':'80'}), \
                     patch.object(n7.subprocess, 'call', return_value=0) as call:
                    self.assertEqual(n7.main(), 0)
                    cmd = call.call_args.args[0]
                    env = call.call_args.kwargs['env']
                    self.assertEqual(env['N7_RUNS'], '1')
                    if route.cli:
                        self.assertIn(name, cmd)
                        self.assertTrue(cmd[1].endswith('n7_codex.py'))
                    else:
                        self.assertEqual(env['ALE_LLM_MODEL'], route.model)
                        self.assertEqual(env['ALE_LLM_RETRIES'], '1')
                        self.assertEqual(env['N7_WRITE_CARD'], '0')

    def test_pilot_not_v3(self):
        entry = n7_codex.campaign_identity('codex-gpt63-astra')
        self.assertTrue(entry['pilot'])
        self.assertIsNone(entry['responseModel'])
        self.assertFalse(codex_profile.matches(entry, 't', '1'))
        self.assertIsNone(qc._frontier_run([dict(entry,model=qc.FRONTIER_MODEL,toolset=qc.AGENT_TOOLSET,
                                                 nRuns=10, scorerVersion='1', fullPassRate=0)], '1')[0])

    def test_pilot_and_screen_excluded_from_both_rulers_and_card(self):
        task = n7_run.tasks.load_task(next((ROOT / 'tasks/_demo').iterdir()))
        base = dict(budget={'maxSteps':30}, toolset=qc.AGENT_TOOLSET,
                    scorerVersion=task.card['evaluation']['scorerVersion'], fullPassRate=1.0,
                    meanScore=1.0, nRuns=10, measuredAt='2026-12-15')
        two_rulers = [(next(iter(qc.CHEAP_MODELS)), qc._cheap_pool), (qc.FRONTIER_MODEL, qc._frontier_run)]
        for model, pool in two_rulers:
            control = dict(base, model=model)
            self.assertIs(pool([control], str(base['scorerVersion']))[0], control)
            for markers in (dict(pilot=True), dict(profile='oneapi-opus55'),
                            dict(screenPolicy='reject4', nRuns=4), dict(notForGrading=True)):
                entry = dict(control, **markers)
                with self.subTest(model=model, markers=markers):
                    self.assertIsNone(pool([entry], str(base['scorerVersion']))[0])
                    task.card['measuredDifficulty'] = [entry]
                    self.assertFalse(qc.difficulty_tier(task)[0])
                    self.assertFalse(n7_run.write_card(None, entry)[0])
                    self.assertIs(pool([entry, control], str(base['scorerVersion']))[0], control)

    def test_codex_judge_outage_checkpoint_and_resume(self):
        task = n7_run.tasks.load_task(next((ROOT / 'tasks/_demo').iterdir()))
        args = n7_codex.argparse.Namespace(profile=frontier.LEGACY_CODEX, runs=1, policy='fixed',
                                          replay=False, resume=False, sign_key=None)
        with tempfile.TemporaryDirectory() as t:
            folder = Path(t)
            slot = folder / 'round-001'
            def archive_then_judge_fault(_task, dest, *_args):
                self.assertEqual(dest, slot)
                (dest / 'output').mkdir(parents=True)
                self.assertEqual(read_report()['entry']['nRuns'], 0)
                (dest / 'output' / 'answer').write_text('synthetic output')
                raise n7_codex.JudgeUnavailable('judge unavailable')

            def read_report():
                return json.loads((folder / 'report.json').read_text())

            with patch.object(n7_codex, 'check_host'), patch.object(n7_codex, 'check_dependencies'), \
                 patch.object(n7_codex, 'run_slot', side_effect=archive_then_judge_fault) as launch, \
                 patch.object(n7_codex, 'judge', side_effect=n7_codex.JudgeUnavailable('judge still unavailable')) as judge:
                self.assertEqual(n7_codex.campaign(task, folder, args), 1)
                self.assertTrue(read_report()['_partial'])
                self.assertEqual(read_report()['_faults'], ['round-001'])
                self.assertEqual(read_report()['_pendingJudge'], ['round-001'])
                self.assertEqual(read_report()['entry']['rounds'], [])
                judge.assert_not_called()
                args.resume = True
                self.assertEqual(n7_codex.campaign(task, folder, args), 1)
                self.assertEqual(read_report()['entry']['nRuns'], 0)
                self.assertEqual(read_report()['_pendingJudge'], ['round-001'])
                launch.assert_called_once()
                judge.assert_called_once()
                self.assertFalse((slot / 'result.json').exists())
                judge.side_effect = None
                judge.return_value = dict(thread='synthetic-thread', score=1.0, passed=True,
                                          outputSHA256=n7_codex.tree_hash(slot / 'output'))
                self.assertEqual(n7_codex.campaign(task, folder, args), 0)
                self.assertTrue(n7_run.complete_report(read_report()))
                self.assertNotIn('_pendingJudge', read_report())
                self.assertEqual(judge.call_count, 2)
                launch.assert_called_once()
                self.assertTrue((slot / 'fault.json').is_file())


if __name__ == '__main__':
    unittest.main()
