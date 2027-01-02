import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config import Settings
from gui_app import Course2NotionAPI, HTML_UI


class LibraryStateTests(unittest.TestCase):
    def test_missing_unreadable_and_empty(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = Settings(output_dir=Path(folder)/'library')
            with patch.object(Settings, "load", return_value=settings):
                api = Course2NotionAPI()
                self.assertEqual(api.read_library(), {"ok": True, "entries": []})
                settings.output_dir.mkdir(exist_ok=True)
                self.assertEqual(api.read_library()["entries"], [])
                with patch.object(Path, 'iterdir', side_effect=PermissionError()):
                    result = api.read_library()
                    self.assertFalse(result["ok"])
                    self.assertIn('文件与文件夹', result["error"])
                with patch.object(Path, 'iterdir', side_effect=OSError()):
                    self.assertIn('磁盘', api.read_library()["error"])

    @unittest.skipUnless(shutil.which('node'), 'Node is needed to exercise the web view')
    def test_promise_pending_denied_retry_and_render(self):
        refresh = HTML_UI[HTML_UI.index('  async function refreshHistory()'):HTML_UI.index('  function renderHistory(')]
        js = """
        const assert=require('node:assert/strict');
        let reviewing=true, historyLoading=false, calls=0, timer, finish, shown;
        const nodes={historyNotice:{},partLimit:{value:''},refreshLibrary:{},noResults:{}};
        const document={getElementById:k=>nodes[k]};
        const setTimeout=fn=>{timer=fn}, clearTimeout=()=>{timer=null};
        const refreshSkills=async()=>{};
        const renderHistory=e=>{shown=e};
        const api={read_library:()=>{calls++;return new Promise(done=>finish=done)},get_llm_targets:async()=>[]};
        const window={pywebview:{api}};
        """ + refresh + """
        (async()=>{
          await refreshHistory();
          assert.equal(calls,0);
          reviewing=false;
          const pending=refreshHistory();
          await refreshHistory();
          assert.equal(calls,1);
          assert(nodes.refreshLibrary.disabled);
          timer();
          assert(nodes.historyNotice.textContent.includes('文稿'));
          finish({ok:false,error:'拒绝访问'});
          await pending;
          assert.equal(nodes.historyNotice.textContent,'拒绝访问');
          assert(!nodes.refreshLibrary.disabled && !nodes.partLimit.disabled && !timer);
          api.read_library=async()=>{throw Error('bridge')};
          await refreshHistory();
          assert(nodes.historyNotice.textContent.includes('刷新'));
          api.read_library=async()=>({ok:true,entries:[1]});
          await refreshHistory();
          assert.deepEqual(shown,[1]);
          assert(nodes.historyNotice.hidden);
        })().catch(e=>{console.error(e);process.exitCode=1});
        """
        subprocess.run(['node', '-e', js], check=True)
