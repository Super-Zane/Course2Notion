"""Synthetic data only. Never contact a service or read user credentials."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import httpx
from PIL import Image, ImageDraw

from config import Settings
from delivery_parts import split_for_ai
from exporter import render_request, build_delivery_package
import gui_app
from quality import audit
from review_api import Session
import visual_index as vi


class VisualTests(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root=Path(d.name)
        self.settings=Settings(output_dir=self.root/"out",work_dir=self.root,default_skill_id="none")

    def test_positions_not_resource_order_and_nested_matrix(self):
        class Obj(dict):
            def get_object(self):
                return self
        image=Obj({"/Subtype":"/Image"})
        form=Obj({"/Subtype":"/Form","/Resources":{"/XObject":{"B":image}}})
        page=Obj({"/Resources":{"/XObject":{"A":form}}})
        page.rotation=0
        page.pdf=None
        page.cropbox=SimpleNamespace(left=0,top=100,width=100,height=100)
        page.get_contents=lambda:SimpleNamespace(operations=[
            ([],b"q"),([.5,0,0,.5,10,20],b"cm"),(["A"],b"Do"),([],b"Q")])
        inner=SimpleNamespace(operations=[([20,0,0,40,0,0],b"cm"),(["B"],b"Do")])
        with patch("visual_index.ContentStream",return_value=inner):
            self.assertEqual(vi.objects(page),[(.1,.6,.2,.8)])

    def test_vector_in_gap_and_page_furniture(self):
        im=Image.new("RGB",(600,360),"white")
        draw=ImageDraw.Draw(im)
        for rect in [(60,90,180,180),(225,93,290,170),(360,90,480,180),(0,332,600,351)]:
            draw.rectangle(rect,fill="black")
        boxes=[(.6,.25,.8,.5),(.1,.25,.3,.5)]
        found=vi.regions(im,boxes)
        self.assertEqual(len(found),3)
        self.assertEqual(found[0],boxes[1])
        self.assertEqual(found[-1],boxes[0])
        self.assertAlmostEqual(found[1][0],.375,delta=.02)

    def test_anchor_only_unambiguous(self):
        rows=vi.reference("[00:01] Example\n[00:10] course Example")
        self.assertEqual(vi.anchor("Example",[("录",rows)]),"")
        self.assertEqual(vi.anchor("course",[("录",rows)]),"录 00:10")

    def test_cues_keep_real_times_without_assuming_speaker(self):
        rows,issues=vi.scenes("[01:02] phrase", "[01:03] 【图示】实验装置\n[01:03] 【图示】实验装置\n"
                              "[01:25] 【图示】方向待核实\n[05:20] 【图示】out",100)
        self.assertEqual(len(rows),2)
        self.assertIn("邻近语音 01:02",rows[0])
        self.assertNotIn("phrase",rows[1])
        self.assertEqual(len(issues),2)

    def test_missing_page_metadata_stops_publish(self):
        rec=dict(name="x",pages=2,page_source="PDF",detail=[{"page":1},{"page":1}],
                 review_pages=[],status="已解析")
        with self.assertRaisesRegex(ValueError,"页码"):
            audit([""]*3,0,[rec],{"roles":{},"corrections":[]},"doc_only",{})

    def test_handoff_and_whole_file(self):
        paths=[self.root/(k+".md") for k in ("ref","speech","board")]
        for path,body in zip(paths,["文字","[00:01] Hello world\n"*2400,"[00:03] 【图示】圆心"]):
            path.write_text(body)
        doc=build_delivery_package("demo",20,*paths,{},self.settings,self.root/"tmp")
        body=doc.read_text()
        self.assertIn("图示索引",body)
        self.assertIn("圆心",body)
        self.assertNotIn("Notion",body)
        parts=split_for_ai(body,"demo",12000)
        self.assertGreater(len(parts),1)
        self.assertTrue(all("Notion" not in p.prefix and "批次" in p.prefix for p in parts))
        self.assertNotEqual(parts[0].prefix,split_for_ai(body+"z","demo",12000)[0].prefix)
        self.assertEqual("".join(p.content for p in parts),body)
        self.assertIn("通用",render_request("builtin_general_record","通用",{}))
        with patch.object(Settings,"load",return_value=self.settings):
            api=gui_app.Course2NotionAPI()
            row=api.list_history(12000)[0]
            self.assertEqual(row["scenes"],1)
            with patch.object(api,"open_in_finder",return_value={"ok":True}) as finder:
                self.assertTrue(api.use_part(str(doc),12000,row["plan"]["key"],1,"whole")["ok"])
                finder.assert_called_once_with(str(doc))
        self.assertEqual([doc],[p for p in doc.parent.iterdir() if not p.name.startswith(".")])

    def test_image_opt_in_and_local_failure(self):
        doc=self.root/"a.pdf"
        doc.write_bytes(b"demo")
        item=dict(sha256=vi.checksum(doc),detail=[{}])
        def sample(*args):
            yield [dict(id="P1-01",image=b"jpeg",rect=[],ocr="")]
        with patch.object(vi,"pictures",sample),patch.object(vi,"classify",side_effect=RuntimeError):
            text,issues=vi.index_documents([doc],[item],[],self.root)
            self.assertIn("待核实",text[1])
            self.assertTrue(issues)
            with self.assertRaises(ValueError):
                vi.index_documents([doc],[item],[],self.root,lambda _:[])
            rows,issues=vi.index_documents([doc],[item],[],self.root,
                lambda _:[dict(index=0,description="向左移动",unclear=False)])
            self.assertIn("向左移动",rows[1])
            self.assertNotIn("jpeg","".join(rows))

    def test_budget_response_and_cache(self):
        session=Session("offline",self.root,.08)
        session.client.close()
        def send(request):
            self.assertIn(b"input_image",request.content)
            self.assertNotIn(str(self.root).encode(),request.content)
            return httpx.Response(200,json={"status":"completed","output":[{"type":"message",
                "content":[{"type":"output_text","text":'{"items":[{"index":0,"description":"实验","unclear":false}]}'}]}],
                "usage":{"input_tokens":1000,"output_tokens":100}})
        with httpx.Client(transport=httpx.MockTransport(send)) as client:
            session.client=client
            for _ in range(2):
                self.assertEqual(session.describe([b"1"])[0]["description"],"实验")
            self.assertEqual((session.calls,session.hits),(1,1))
            with self.assertRaisesRegex(RuntimeError,"结构异常"):
                session.describe([b"2",b"3"])
            session.limit=.001
            with self.assertRaisesRegex(RuntimeError,"预算"):
                session.describe([b"4"])

    def test_cannot_accidentally_send_documents_in_standard_or_document_only(self):
        with patch.object(Settings,"load",return_value=self.settings):
            api=gui_app.Course2NotionAPI()
            doc=self.root/"lesson.pdf"
            doc.touch()
            api.add_paths([str(doc)])
            self.assertTrue(api.enqueue_staged(workflow="precision",describe_handouts=True)["ok"])
            self.assertFalse(api.queue[0]["describe_handouts"])
            self.assertNotIn('id="describeHandouts" checked',gui_app.HTML_UI)
            media=self.root/"lecture.mp4"
            media.touch()
            self.settings.precision_key="offline"
            for mode,flag,expected in [("standard",True,False),("precision",False,False),("precision",True,True)]:
                api.add_paths([str(media),str(doc)])
                self.assertTrue(api.enqueue_staged(workflow=mode,describe_handouts=flag)["ok"])
                self.assertIs(api.queue[-1]["describe_handouts"],expected)
