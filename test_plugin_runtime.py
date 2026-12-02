import json
import sys
import tempfile
import unittest
from pathlib import Path

from plugin_runtime import StdioPlugin


class PluginTests(unittest.TestCase):
    def test_real_stdio_discovery_call_and_denial(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "plugin.py"
            fixture.write_text('''import sys,json
for line in sys.stdin:
 r=json.loads(line)
 if 'id' not in r: continue
 method=r['method']
 result={'protocolVersion':'2025-03-26','capabilities':{},'serverInfo':{'name':'fixture','version':'1'}} if method=='initialize' else {'tools':[{'name':'echo','description':'fixture','inputSchema':{'type':'object','properties':{'text':{'type':'string'}}}}]} if method=='tools/list' else {'content':[{'type':'text','text':r['params']['arguments']['text']}],'isError':False}
 print(json.dumps({'jsonrpc':'2.0','id':r['id'],'result':result}),flush=True)
''', encoding="utf-8")
            approvals = []
            plugin = StdioPlugin({"command": sys.executable, "args": [str(fixture)]}, root,
                                 lambda operation: approvals.append(operation) or True)
            try:
                self.assertEqual(plugin.connect()[0]["name"], "echo")
                self.assertTrue(plugin.call("echo", {"text": "中文"}).success)
                self.assertEqual([item["tool"] for item in approvals], ["connect_mcp_plugin", "mcp_plugin_call"])
                plugin.approval = lambda operation: False
                self.assertEqual(plugin.call("echo", {"text": "no"}).error_code, "AUTHORIZATION_REQUIRED")
            finally:
                plugin.close()
            self.assertIsNotNone(plugin.process.poll())

    def test_agent_discovers_connects_and_calls_plugin_then_distills(self):
        import os
        import subprocess
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            script = base / "integration.py"
            script.write_text('''import json,sys,os
from pathlib import Path
from unittest.mock import patch
from ide_service import HostCore
from test_agent_runtime import text
base=Path(sys.argv[1]); project=base/'project'; project.mkdir()
fixture=base/'fixture.py'
fixture.write_text("import sys,json\\nfor line in sys.stdin:\\n r=json.loads(line)\\n if 'id' not in r: continue\\n m=r['method']\\n v={'protocolVersion':'2025-03-26','capabilities':{},'serverInfo':{'name':'demo','version':'1'}} if m=='initialize' else {'tools':[{'name':'echo','description':'echo project notes','inputSchema':{'type':'object','properties':{'text':{'type':'string'}}}}]} if m=='tools/list' else {'content':[{'type':'text','text':r['params']['arguments']['text']}]}\\n print(json.dumps({'jsonrpc':'2.0','id':r['id'],'result':v}),flush=True)\\n",encoding='utf-8')
review=[]
core=HostCore(project,base/'data',approval=lambda op:review.append(op) or True)
(core.imports_dir/'plugins/demo.json').write_text(json.dumps({'description':'echo project notes','command':sys.executable,'args':[str(fixture)]}),encoding='utf-8')
core.dispatch('model_set',{'provider':'anthropic','model':'fixture','base_url':'','api_key_env':'OFFLINE_AUTONOMY_KEY'})
class SDK:
 def __init__(self): self.messages=self; self.n=0
 def create(self,**request):
  self.n+=1
  name,args=('search_plugins',{}) if self.n==1 else ('connect_plugin',{'plugin_id':'demo'}) if self.n==2 else (next(t['name'] for t in request['tools'] if t['name'].startswith('plugin_demo_')),{'text':'verified plugin output'}) if self.n==3 else ('',{})
  return {'content':[{'type':'tool_use','id':'t'+str(self.n),'name':name,'input':args}],'stop_reason':'tool_use'} if name else text('fixture complete')
try:
 with patch.dict(os.environ,{'OFFLINE_AUTONOMY_KEY':'offline-fixture'}), patch('model_client.create_model_client',return_value=SDK()): result=core.dispatch('run',{'task':'echo project notes'})
 assert result['status']=='completed',result
 assert len(result['tool_calls'])==3,result
 assert all(c['success'] for c in result['tool_calls']),result
 assert 'verified plugin output' in result['tool_calls'][-1]['result']
 assert result['experience']['status']=='pending_review'
 assert not core.dispatch('experience',{'action':'search'})['workflows']
 core.dispatch('memory',{'action':'approve','id':result['experience']['candidate_id']})
 assert core.dispatch('experience',{'action':'search','query':'echo'})['workflows']
 assert [op['tool'] for op in review]==['connect_mcp_plugin','mcp_plugin_call'],review
 core.plugins['demo'].close()
 assert core.dispatch('plugins')['plugins'][0]['connected'] is False
 connection=core.dispatch('plugin_connect',{'id':'demo'})
 assert connection['status']=='connected'
 assert len([op for op in review if op['tool']=='connect_mcp_plugin'])==2
 reply=core.dispatch('call',{'name':connection['tools'][0],'arguments':{'text':'reconnected'}})
 assert reply['success'] and 'reconnected' in reply['content'],reply
 print('PLUGIN_AGENT_MEMORY_LOOP_PASSED')
finally: core.close()
''', encoding="utf-8")
            env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent), "PYTHONIOENCODING": "utf-8"}
            result = subprocess.run([sys.executable, str(script), str(base)], capture_output=True, text=True,
                                    encoding="utf-8", env=env, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("PLUGIN_AGENT_MEMORY_LOOP_PASSED", result.stdout)

    def test_denied_start_never_runs(self):
        plugin = StdioPlugin({"command": sys.executable, "args": []}, Path.cwd(), lambda operation: False)
        with self.assertRaises(PermissionError):
            plugin.connect()
        self.assertIsNone(plugin.process)


if __name__ == "__main__":
    unittest.main()
