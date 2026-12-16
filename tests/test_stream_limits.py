"""Local synthetic HTTP only. Run against a staged copy of the switch."""
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import io,json,os,sys,unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from pipeline import llm
MODEL='gpt-6.2-sol'
def event(tokens=12):
    r={'model':MODEL,'choices':[{'message':{'content':'ok'},'delta':{'content':'ok'},'finish_reason':'stop'}]}
    if tokens is not None:r['usage']={'completion_tokens':tokens}
    return json.dumps(r).encode()
class Fake(io.BytesIO):
    headers={}
    clock=0
    def __next__(self):
        b=super().__next__()
        if b.startswith(b':'):self.clock+=1
        return b
class Checks(unittest.TestCase):
    def req(self,*,duration=0,tokens=10,seconds=0,strict=True,stream=True,fail=False):
        client=llm.OpenAICompatClient(SimpleNamespace(api_base='https://test.invalid',model=MODEL,temperature=1,api_key='dummy'))
        if strict:client.expected_response=MODEL
        body=event(tokens)
        if stream:body=b': heartbeat\n'*duration+b'data: '+body+b'\n\ndata: [DONE]\n'
        resp=Fake(body)
        env={'ALE_LLM_STREAM':str(int(stream)),'ALE_LLM_MAX_TOKENS':'32000','ALE_LLM_TIMEOUT':'120','ALE_LLM_RETRIES':'3','ALE_PILOT_STREAM_SECONDS':str(seconds)}
        with patch.dict(os.environ,env,clear=True),patch.object(llm,'_ssl_context'),patch.object(llm.time,'monotonic',side_effect=lambda:resp.clock),patch.object(llm.urllib.request,'urlopen',return_value=resp) as call:
            if fail:
                with self.assertRaises(llm.GatewayMeasurementFault):client.chat([])
                self.assertIsNone(client.response_model)
            else:
                self.assertEqual(client.chat([]).text,'ok')
            self.assertEqual(call.call_count,1)
            self.assertTrue(resp.closed)
            self.assertEqual(call.call_args.kwargs['timeout'],120)
    def test_continuous_frames(self):self.req(duration=1300,seconds=900,fail=True)
    def test_negative_window_rejected_before_request(self):
        with patch.dict(os.environ, {'ALE_PILOT_STREAM_SECONDS':'-1'}):
            with self.assertRaises(ValueError): llm.pilot_stream_seconds()
    def test_negative_frame_limit_before_request(self):
        with patch.dict(os.environ, {'ALE_PILOT_MAX_FRAMES': '-1'}):
            with self.assertRaises(ValueError):
                llm.pilot_frame_limit()

    def test_no_lookahead_after_overflow(self):
        def body():
            yield b': heartbeat'
            yield b'data: ' + event()
            yield b'data: {"choices":[]}'
            self.fail("should have stopped at the first excess frame")
        with self.assertRaises(llm.PilotFrameLimit):
            llm._read_stream(body(), MODEL, frame_limit=1)

    def test_usage_in_a_midstream_chunk(self):
        def body():
            yield b'data: {"usage":{"completion_tokens":40000},"choices":[]}'
            self.fail("should have stopped before the next chunk")
        with self.assertRaises(llm.GatewayMeasurementFault):
            llm._read_stream(body(),MODEL,token_cap=32000)
    def test_legacy_without_guard(self):self.req(duration=1300)
    def test_within_time(self):self.req(duration=850,seconds=900)
    def test_at_token_budget(self):self.req(tokens=32000)
    def test_nonpilot_unchanged(self):self.req(duration=1300,tokens=35000,seconds=900,strict=False)
    def test_no_usage(self):self.req(tokens=None)
    def test_over_budget(self):self.req(tokens=32001,fail=True)
    def test_invalid_usage(self):self.req(tokens=-1,fail=True)
    def test_over_nonstream(self):self.req(tokens=32001,stream=False,fail=True)
if __name__=='__main__':unittest.main(verbosity=2)
