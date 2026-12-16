"""No network. Use built-in demo, fake transport and a deterministic judge."""
from pathlib import Path
import sys,io,os,tempfile,json,unittest,contextlib
from types import SimpleNamespace
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import n7_run as n
from pipeline import llm,frontier
from pipeline.config import LLMConfig

def reply(action="finish",usage=7):
    fields={"model":"gpt-6.2-sol","choices":[{"delta":{"content":json.dumps({"action":action})},"finish_reason":"stop"}]}
    if usage is not None:
        fields['usage']={'prompt_tokens':111,'completion_tokens':usage}
    body=io.BytesIO(b'data: '+json.dumps(fields).encode()+b'\n\ndata: [DONE]\n')
    body.headers={'X-Request-ID':'example-id','Authorization':'secret-test-only'}
    return body

class TestReceiptFlow(unittest.TestCase):
    def setUp(self):
        self.stack=contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        enter=self.stack.enter_context
        self.tmp=Path(enter(tempfile.TemporaryDirectory()))
        self.out=self.tmp/'batch.json'
        self.trace=self.tmp/'batch_trace'
        task=next((ROOT/'tasks/_demo').iterdir())
        args={'N7_TASK':str(task),'N7_OUT':str(self.out),'N7_RUNS':'2','N7_POLICY':'fixed',
              'N7_PROFILE':'oneapi-gpt62-sol','N7_MODE':'agent','ALE_RUN_SANDBOX':'docker',
              'ALE_RUN_PYTHON_TIMEOUT':'600','ALE_LLM_MAX_TOKENS':'32000','ALE_LLM_RETRIES':'1',
              'ALE_LLM_API_BASE':'https://test.invalid','N7_RESUME':'0','N7_MAX_STEPS':'4',
              'ALE_PILOT_REQUIRE_USAGE':'1','ALE_PILOT_STREAM_SECONDS':'600'}
        config=n.PipelineConfig(llm=LLMConfig(provider='openai',model='gpt-6.2-sol',
                                  api_key='not-a-key',api_base='https://test.invalid'))
        enter(patch.dict(os.environ,args,clear=True))
        enter(patch.object(sys,'argv',['n7_run.py']))
        enter(patch.object(n,'PipelineConfig',return_value=config))
        enter(patch('pipeline.docker_sandbox.probe',return_value={'imageId':'fake'}))
        enter(patch.object(llm,'_ssl_context'))
        self.transport=enter(patch.object(llm.urllib.request,'urlopen'))
        def setup(_,wd):
            (Path(wd)/'input').mkdir()
            (Path(wd)/'output').mkdir()
        enter(patch.object(n.agentsolve.harness,'setup_env',side_effect=setup))
        self.judge=enter(patch.object(n.agentsolve.harness,'evaluate',return_value=SimpleNamespace(
            score=1.,passed=True,fault=None,errors=[],raw={'score':1.,'passed':True})))
    def run_batch(self,*bodies):
        self.transport.side_effect=iter(bodies)
        n.main()
    def read(self):
        return json.loads(self.out.read_text())
    def assert_blocked(self):
        os.environ['N7_RESUME']='1'
        b=self.out.read_bytes()
        old=self.transport.call_count
        with self.assertRaisesRegex(SystemExit,'N7_RESUME'):
            self.run_batch(reply(),reply())
        self.assertEqual(old,self.transport.call_count)
        self.assertEqual(b,self.out.read_bytes())
    def test_complete_no_second_calls(self):
        self.run_batch(reply('list_files'),reply(),reply())
        self.assertEqual(self.transport.call_count,3)
        first=self.read()
        self.assertEqual(first['entry']['nRuns'],2)
        self.assertTrue(first['entry']['selectorConfig']['requireReportedUsage'])
        items=list(self.trace.glob('run*/step*usage.json'))
        self.assertEqual(len(items),3)
        for f in items:
            m=f.read_text()
            self.assertEqual(json.loads(m)['status'],'reported')
            self.assertFalse(any(k in m for k in ['not-a-key','example-id','secret-test-only','messages']))
        os.environ['N7_RESUME']='1'
        self.run_batch()
        self.assertEqual(self.transport.call_count,3)
        self.assertEqual(self.read()['_perRun'],first['_perRun'])
        self.assertEqual(self.read()['_unpricedModels'],first['_unpricedModels'])
    def test_missing_usage(self):
        with self.assertRaises(SystemExit) as e:self.run_batch(reply(),reply(usage=None))
        self.assertEqual(e.exception.code,3)
        self.assertEqual(self.read()['entry']['nRuns'],1)
        self.assertEqual(self.judge.call_count,1)
        self.assertEqual(self.read()['_faults'][0]['slot'],'run2')
        self.assert_blocked()
    def test_disconnect_after_one_step(self):
        with self.assertRaises(SystemExit):self.run_batch(reply('list_files'),OSError('demo disconnect'))
        self.assertEqual(self.read()['entry']['nRuns'],0)
        self.assertEqual(self.judge.call_count,0)
        self.assert_blocked()
    def test_crash_mid_slot(self):
        with self.assertRaises(KeyboardInterrupt):self.run_batch(reply(),reply('list_files'),KeyboardInterrupt())
        self.assertEqual(self.read()['entry']['nRuns'],1)
        self.assert_blocked()
    def test_missing_saved_evidence(self):
        self.run_batch(reply(),reply())
        next(self.trace.glob('run1/*usage.json')).unlink()
        self.assert_blocked()
    def test_saved_evidence_altered(self):
        self.run_batch(reply(),reply())
        item=next(self.trace.glob('run1/*usage.json'))
        data=json.loads(item.read_text())
        data['completionTokens']+=1
        item.write_text(json.dumps(data))
        self.assert_blocked()
    def test_orphan_before_commit(self):
        with self.assertRaises(KeyboardInterrupt):
            self.run_batch(KeyboardInterrupt())
        marker=json.loads(next(self.trace.glob('run1/*usage.json')).read_text())
        self.assertEqual(marker,{'status':'pending'})
        self.assert_blocked()
    def test_unsupported_automatic_retry(self):
        os.environ['ALE_LLM_RETRIES']='2'
        with self.assertRaisesRegex(SystemExit,'ALE_LLM_RETRIES'):
            self.run_batch(reply(),reply())
        self.transport.assert_not_called()
    def test_over_budget_not_graded(self):
        with self.assertRaises(SystemExit):
            self.run_batch(reply(usage=32001))
        self.assertEqual(self.read()['entry']['nRuns'],0)
        self.judge.assert_not_called()
        self.assert_blocked()
    def test_frame_guard_stops_without_retry_or_grading(self):
        os.environ['ALE_PILOT_MAX_FRAMES'] = '1'
        stream = reply()
        extra = b'data: {"choices":[]}\n\n' + stream.getvalue()
        stream.seek(0)
        stream.write(extra)
        stream.seek(0)
        with self.assertRaises(SystemExit):
            self.run_batch(stream)
        self.assertEqual(self.transport.call_count, 1)
        self.assertTrue(stream.closed)
        self.judge.assert_not_called()
        receipt = json.loads(next(self.trace.glob('run1/*usage.json')).read_text())
        self.assertEqual(receipt, dict(status='request_failed', errorType='PilotFrameLimit',
                                       frameLimit=1, acceptedFrames=1))
        self.assertEqual(self.read()['entry']['nRuns'], 0)
        self.assert_blocked()

    def test_frame_limit_pinned_on_resume(self):
        os.environ['ALE_PILOT_MAX_FRAMES'] = '1'
        self.run_batch(reply(), reply())
        self.assertEqual(self.read()['entry']['selectorConfig']['streamFrameLimit'], 1)
        os.environ['ALE_PILOT_MAX_FRAMES'] = '2'
        self.assert_blocked()

    def test_guard_change_rejected(self):
        self.run_batch(reply(),reply())
        os.environ['ALE_PILOT_REQUIRE_USAGE']='0'
        self.assert_blocked()
    def test_resume_at_clean_boundary(self):
        self.run_batch(reply(),reply())
        report=self.read()
        # Recreate a fully saved first slot immediately before issuing the next request.
        report['_perRun']=report['_perRun'][:1]
        report['entry']['nRuns']=report['_slotsDone']=1
        report['_partial']=True
        self.out.write_text(json.dumps(report))
        (self.trace/'run2').rename(self.tmp/'synthetic-unused')
        self.transport.reset_mock()
        os.environ['N7_RESUME']='1'
        self.run_batch(reply())
        self.assertEqual(self.transport.call_count,1)
        self.assertEqual(self.read()['entry']['nRuns'],2)
    def test_exceeded_limit_preserves_only_observed_counts(self):
        os.environ["ALE_PILOT_LIMIT_FIELD"] = "max_completion_tokens"
        with self.assertRaises(SystemExit):
            self.run_batch(reply(usage=32001), reply())
        self.assertEqual(self.transport.call_count, 1)
        marker = json.loads(next(self.trace.glob("run1/*_usage.json")).read_text())
        self.assertEqual(marker, {
            "status": "request_failed", "errorType": "PilotBudgetExceeded",
            "observedPromptTokens": 111, "observedCompletionTokens": 32001,
            "limitField": "max_completion_tokens", "limit": 32000})
        self.assertEqual(self.read()["entry"]["nRuns"], 0)
        self.assert_blocked()

    def test_invalid_usage_is_not_a_measured_overrun(self):
        with self.assertRaises(SystemExit):
            self.run_batch(reply(usage=True), reply())
        self.assertEqual(self.transport.call_count, 1)
        marker = json.loads(next(self.trace.glob("run1/*_usage.json")).read_text())
        self.assertEqual(marker, {"status": "request_failed", "errorType": "GatewayMeasurementFault"})
        self.assert_blocked()

    def test_strict_400_is_one_attempt(self):
        from urllib.error import HTTPError
        detail={'error':{'param':'max_tokens','message':'Unsupported max_tokens. Use max_completion_tokens.'}}
        err=HTTPError('https://test.invalid',400,'Bad Request',{},io.BytesIO(json.dumps(detail).encode()))
        with self.assertRaises(SystemExit):
            self.run_batch(err,reply(),reply())
        self.assertEqual(self.transport.call_count,1)
        self.assertEqual(self.read()['entry']['nRuns'],0)
        self.judge.assert_not_called()
        marker=json.loads(next(self.trace.glob('run1/*usage.json')).read_text())
        self.assertEqual(marker['status'],'request_failed')
        self.assert_blocked()
    def test_pinned_limit_field(self):
        os.environ['ALE_PILOT_LIMIT_FIELD']='max_completion_tokens'
        self.run_batch(reply(),reply())
        self.assertEqual(self.transport.call_count,2)
        for call in self.transport.call_args_list:
            payload=json.loads(call.args[0].data)
            self.assertNotIn('max_tokens',payload)
            self.assertEqual(payload['max_completion_tokens'],32000)
        self.assertEqual(self.read()['entry']['selectorConfig']['strictLimitField'],'max_completion_tokens')
        for f in self.trace.glob('run*/*usage.json'):
            self.assertEqual(json.loads(f.read_text())['limitField'],'max_completion_tokens')
        del os.environ['ALE_PILOT_LIMIT_FIELD']
        self.assert_blocked()
    def test_bad_pinned_field_stops_before_call(self):
        os.environ['ALE_PILOT_LIMIT_FIELD']='output_tokens'
        with self.assertRaisesRegex(SystemExit,'ALE_PILOT_LIMIT_FIELD'):
            self.run_batch(reply(),reply())
        self.transport.assert_not_called()
        self.assertFalse(self.out.exists())
if __name__=='__main__':unittest.main(verbosity=2)
