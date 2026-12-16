import sys,os,json,tempfile,unittest
from pathlib import Path
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from pipeline import pilot_receipt as pr, qc, llm

class Receipt(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.d=self.temp.name
        self.res=llm.LLMResult("secret-body",model="m",finish_reason="stop",raw={
            "request":{"max_tokens":None,"max_completion_tokens":32000},
            "usage":{"prompt_tokens":199,"completion_tokens":130},
            "headers":{"X-Request-ID":"secret-id","Authorization":"secret-key"}})
        self.client=Mock(expected_response="m")
        self.client.chat.return_value=self.res
        self.env=patch.dict(os.environ,{"ALE_PILOT_REQUIRE_USAGE":"1"})
        self.env.start()
        self.addCleanup(self.env.stop)
    def invoke(self,a=1):
        return pr.record(self.client,self.d,7,a,qc._save_trace,[])
    def read(self):
        s=(Path(self.d)/'step_07_attempt_01_usage.json').read_text()
        self.assertNotIn('secret',s)
        return json.loads(s)
    def test_good(self):
        self.assertIs(self.invoke(),self.res)
        self.invoke(2)
        d=self.read()
        self.assertEqual(d['completionTokens'],130)
        self.assertEqual(d['status'],'reported')
        self.assertEqual(len(d['requestIdSHA256']),64)
        self.assertEqual(len(list(Path(self.d).glob('*.json'))),2)
    def bad(self):
        with self.assertRaises(llm.GatewayMeasurementFault):self.invoke()
        self.assertEqual(self.read()['status'],'unverified')
        self.client.chat.assert_called_once()
    def test_missing(self):self.res.raw.pop('usage');self.bad()
    def test_over(self):self.res.raw['usage']['completion_tokens']=32001;self.bad()
    def test_zero_with_text(self):self.res.raw['usage']['completion_tokens']=0;self.bad()
    def test_bool(self):self.res.raw['usage']['prompt_tokens']=True;self.bad()
    def test_dns(self):
        self.client.chat.side_effect=OSError('secret-dns')
        with self.assertRaises(OSError):self.invoke()
        self.assertEqual(self.read(),{'errorType':'OSError','status':'request_failed'})
        self.client.chat.assert_called_once()
    def test_without_trace(self):
        self.d=None
        with self.assertRaises(llm.GatewayMeasurementFault):self.invoke()
        self.client.chat.assert_not_called()
    def test_legacy(self):
        self.client.expected_response=None
        self.res.raw=None
        self.assertIs(self.invoke(),self.res)
        self.assertFalse(list(Path(self.d).iterdir()))
    def test_off(self):
        os.environ['ALE_PILOT_REQUIRE_USAGE']='0'
        self.res.raw=None
        self.assertIs(self.invoke(),self.res)
        self.assertFalse(list(Path(self.d).iterdir()))
if __name__=='__main__':unittest.main(verbosity=2)
