"""All network and media inputs here are synthetic."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import httpx

from config import Settings
import coverage_check as cc
import output_names as names
import precision
from quality import vocabulary
import review_api as api
import targeted as t


class FocusTest(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root=Path(d.name)
        self.settings=Settings(precision_key="offline",work_dir=self.root/'cache',
                               output_dir=self.root/'out',review_limit=3)
        self.settings.output_dir.mkdir()

    def lesson(self, index=1):
        root=self.settings.output_dir
        doc=root/f"Test-{index}.md"
        uid=f"{index:032x}"
        doc.write_text(f"<!-- course2notion:{uid} -->\n# Test\n<!-- c2n-materials -->\nKapitel Buchstaben\n## 材料二")
        meta=names.status_path(doc)
        raw=meta.parent/'原始识别'
        raw.mkdir(parents=True)
        original=meta.parent/'原件'/'lesson.pdf'
        original.parent.mkdir()
        original.write_bytes(b"fake")
        rec=dict(name=original.name,archive="原件/lesson.pdf",sha256=t.checksum(original),pages=1,
                 page_source="PDF",review_pages=[1],detail=[dict(page=1,native_chars=0,ocr_chars=12)])
        meta.write_text(json.dumps(dict(delivery_id=uid,total_duration=65,media_kind='video',
                                        source_video=str(self.root/'missing.mp4'))))
        (raw/'核对记录.json').write_text(json.dumps(dict(files=[rec],corrections=[])))
        (raw/'语音.md').write_text('[00:00:00] 课程 Test')
        (raw/'画面.md').write_text('Test')
        return doc

    def test_silence_vs_dense_and_outage(self):
        text='[00:00:00] **【学生 (Y)】** 大家下课休息十分钟。\n[00:10:00] 继续。'
        with patch.object(cc,'activity',return_value=7):
            self.assertFalse(cc.intervals(text,620)[0]['flag'])
        with patch.object(cc,'activity',return_value=480):
            self.assertTrue(cc.intervals(text,620)[0]['flag'])
        dense='[00:00:00] 继续\n[00:00:00] '+'同学请回答'*80
        self.assertFalse(cc.intervals(dense,150)[0]['flag'])
        self.assertTrue(cc.intervals(text,620)[0]['flag'])
        self.assertTrue(cc.intervals('[00:03:15] Text',220)[0]['flag'])

    def test_guard_and_no_overrun(self):
        ids=['a','b']
        b=t.Budget(self.root,ids,.06)
        b.reserve(api.VISION,.02)
        b=t.Budget(self.root,ids[::-1],.06)
        with self.assertRaisesRegex(RuntimeError,'预算'):
            b.reserve(api.EXPERT,.02)
        b.reserve(api.ASR,.004)
        self.assertEqual(b.held,.06)
        self.assertRaises(ValueError,t.Budget,self.root,ids,float('nan'))
        with t.locked(self.root),self.assertRaises(RuntimeError),t.locked(self.root):
            pass

    def test_no_credentials_local_and_changed_input(self):
        f=self.lesson()
        offline=replace(self.settings,precision_key='')
        with patch.object(httpx.Client,'send',side_effect=AssertionError):
            out=t.run_batch(offline,[f],5)
            self.assertEqual(out['calls'],0)
            self.assertTrue(Path(t.results(f)['report']).is_file())
            self.assertRaises(ValueError,t.run_batch,offline,[f],5,True)
            self.assertRaises(ValueError,t.run_batch,self.settings,[f,f],5,True)
            f.write_text(f.read_text()+'\nnew')
            self.assertEqual(t.results(f),{})
            (names.status_path(f).parent/'原件'/'lesson.pdf').write_bytes(b'changed')
            self.assertRaises(ValueError,t.run_batch,self.settings,[f],5,True)

    def test_two_courses_one_cap_idempotent(self):
        a,b=self.lesson(),self.lesson(2)
        originals=[p.read_bytes() for p in (a,b)]
        def send(request,**kw):
            data=json.loads(request.content)
            self.assertEqual(request.url.host,"api.openai.com")
            self.assertFalse(data['store'])
            self.assertNotIn(str(self.root),str(data))
            payload=dict(items=[dict(index=0,description="教学示例",unclear=False)])
            obj=dict(status="completed",output=[dict(type="message",content=[
                dict(type="output_text",text=json.dumps(payload))])],
                     usage=dict(input_tokens=1000,output_tokens=100))
            return httpx.Response(200,json=obj,request=request)
        with patch.object(t,'raster',return_value=object()),patch.object(t,'encode',return_value=b'jpg'),\
             patch.object(httpx.Client,'send',side_effect=send) as sender:
            with self.assertRaisesRegex(RuntimeError,'预算'):
                t.run_batch(self.settings,[a,b],.07,True)
            self.assertEqual(sender.call_count,1)
            out=t.run_batch(self.settings,[b,a],.12,True)
            self.assertEqual((out['calls'],out['hits']),(1,1))
            out=t.run_batch(self.settings,[a,b],.12,True)
            self.assertEqual((out['calls'],out['hits'],out['usd']),(0,2,0))
            self.assertEqual(sender.call_count,2)
        for path,raw in zip([a,b],originals):
            self.assertEqual(raw,path.read_bytes())
            enriched=Path(t.results(path)['enriched'])
            self.assertTrue(enriched.read_bytes().startswith(raw))
            self.assertIn('教学示例',enriched.read_text())

    def test_uncertain_uses_second_model_and_no_unjustified_change(self):
        first=dict(frames=[],uncertain=True,changes=[])
        other=dict(frames=[],uncertain=False,changes=[])
        values,changes,issues=precision.consensus("Wort",[],first,other,"Wort","","[00:00:00]")
        self.assertEqual(values[-1],"Wort")
        self.assertTrue(issues)
        self.assertFalse(changes)
        self.assertEqual(vocabulary("Großartig Unterricht Lehrer","Lehrer")[0],"Lehrer")

    def test_cross_source_name_suggestion(self):
        args=("mit Hanne nach Hause","mit Hanna nach Hause","Hanna","Hanna")
        self.assertEqual(t.supported_variants(*args,[]),[("Hanne","Hanna")])
        self.assertFalse(t.supported_variants(*args[:3],"",[]))
        self.assertFalse(t.supported_variants(*args[:2],"Hanne Hanna","Hanna",[]))

    def test_clip_selection_ranges(self):
        c=t.Course.load(self.settings.output_dir,self.lesson())
        self.assertEqual(t.pick_clips(c,[]),[(0,'中德混讲抽查')])
        c.records["corrections"]=[dict(state='待核实',time='00:00:12')]
        self.assertEqual(t.pick_clips(c,[dict(flag=True,start=20)]),[(12,'原有词汇疑点')])

    def test_no_payment_on_cancel(self):
        f=self.lesson()
        with patch.object(httpx.Client,"send",side_effect=AssertionError):
            with self.assertRaisesRegex(RuntimeError,"停止"):
                t.run_batch(self.settings,[f],5,True,cancelled=lambda:True)


    def test_key_visibility_and_busy(self):
        from gui_app import Course2NotionAPI, HTML_UI
        with patch.object(Settings,'load',return_value=self.settings):
            bridge=Course2NotionAPI()
            self.assertEqual(bridge.get_settings()['precision_verified'],"")
            class Stub:
                usage={api.ASR:.01}
            precision.record_success(self.settings,Stub())
            state=bridge.get_settings()
            self.assertTrue(state['precision_saved'] and state['precision_verified'])
            self.assertNotIn("precision_key",state)
            self.assertNotIn(self.settings.precision_key,(self.settings.work_dir/'.openai-check.json').read_text())
            self.assertEqual(precision.verified_at(replace(self.settings,precision_key="other")),"")
            self.assertIn('保存后隐藏，留空不变',HTML_UI)
            bridge._review_busy=True
            self.assertFalse(bridge.save_settings({})["ok"])
            self.assertFalse(bridge.start_job()["ok"])
            self.assertFalse(bridge.review_lessons([],5,True)["ok"])
            self.assertFalse(bridge.install_update()["ok"])
            bridge.stop_review()
            self.assertTrue(bridge._review_stop.is_set())

    def test_bridge_local_results(self):
        from gui_app import Course2NotionAPI
        f=self.lesson()
        with patch.object(Settings,'load',return_value=self.settings):
            bridge=Course2NotionAPI()
            self.assertFalse(bridge.review_lessons([str(f)],-1,True)["ok"])
            r=bridge.review_lessons([str(f)],5)
            self.assertTrue(r['ok'],r)
            self.assertEqual(r['calls'],0)
            self.assertFalse(bridge._review_busy)
            entries=bridge.list_history(24000)
            self.assertTrue(entries[0]['can_review'])
            self.assertIn("本机复核",entries[0]['review']['summary'])

    def test_structure_failure_accounts_usage_and_is_not_cached(self):
        s=api.Session("offline",self.root/'session',2)
        self.addCleanup(s.client.close)
        obj=dict(status='incomplete',incomplete_details=dict(reason="max_output_tokens"),
                 usage=dict(input_tokens=1000,output_tokens=4096))
        with patch.object(s.client,'post',return_value=httpx.Response(200,json=obj)):
            with self.assertRaisesRegex(RuntimeError,"输出长度"):
                s.describe([b"test"],page=True)
        self.assertAlmostEqual(s.used,.019182)
        self.assertEqual(s.usage,{})
        self.assertFalse(list(s.cache.glob('review-*.json')))

    def test_missing_evidence_never_substitutes(self):
        change=dict(index=-1,original="Falsch",replacement="Richtig",intentional=False)
        reply=dict(frames=[],changes=[change],uncertain=False)
        other=dict(frames=[],changes=[],uncertain=False)
        values,applied,info=precision.consensus('Falsch',[],reply,other,'Richtig','Richtig','00:00')
        self.assertFalse(applied)
        self.assertTrue(info)
        self.assertEqual(values[-1],'Falsch')
        self.assertTrue(reply['changes'])

    def test_wire_cardinality_does_not_mutate_shared_schema(self):
        body={"text":{"format":{"schema":api.REVIEW_SCHEMA}}}
        wire=api.constrained(body,2)
        props=wire["text"]["format"]["schema"]["properties"]
        self.assertEqual(props["frames"]["minItems"],2)
        self.assertEqual(props["frames"]["maxItems"],2)
        self.assertEqual(props["changes"]["items"]["properties"]["index"]["enum"],[-1,0,1])
        self.assertNotIn("minItems",api.REVIEW_SCHEMA["properties"]["frames"])
