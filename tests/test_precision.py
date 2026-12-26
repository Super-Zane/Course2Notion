"""End-to-end offline tests. No credentials, billable services or private lessons."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import httpx

from config import Settings
from gui_app import Course2NotionAPI, HTML_UI
import precision
from quality import align_turns, verify_changes, validate_ranges
from review_api import ASR, VISION, Session, parse_review


def change(i=-1):
    return dict(index=i, original="Musterwert", replacement="Musterwort", intentional=False)


def board(text="Lesen Musterwort"):
    return dict(index=0,text=text,unclear=False)


class PrecisionTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        self.settings=Settings(work_dir=self.root/"work",output_dir=self.root/"out",
                               precision_key="offline-stub",default_skill_id="none")
        self.video=self.root/"unit.mp4"
        self.video.write_bytes(b"test video")
        self.doc=self.root/"unit.txt"
        self.doc.write_text("Kapitel Lesen. Musterwort und Beispieltext aus der Aufgabe.")
        self.patches = [
            patch.object(Settings,"load",return_value=self.settings),
            patch("gui_app._send_notification",return_value=True),
            patch.object(httpx.Client,"send",side_effect=self.reply),
        ]
        self.mocks=[]
        for p in self.patches:
            self.mocks.append(p.start())
            self.addCleanup(p.stop)
        self.api=Course2NotionAPI()
        self.requests=[]

    def reply(self,request,**kwargs):
        data=request.read()
        self.assertEqual(request.url.host,"api.openai.com")
        self.assertEqual(request.headers["authorization"],"Bearer offline-stub")
        self.assertNotIn(str(self.root).encode(),data)
        if request.url.path=="/v1/audio/transcriptions":
            for key in (ASR.encode(),b"languages[]",b"zh",b"de",b"logprobs",b"clip.wav"):
                self.assertIn(key,data)
            blind=b'prompt' not in data
            self.assertEqual(b'keywords[]' not in data,blind)
            self.requests.append("blind" if blind else "asr")
            out=dict(text="Lesen Musterwort und die Aufgabe." if blind else "Lesen Musterwert und die Aufgabe.",
                     logprobs=[dict(logprob=-0.1)])
        else:
            self.assertEqual(request.url.path,"/v1/responses")
            body=json.loads(data)
            self.assertEqual(body["model"],VISION)
            self.assertFalse(body["store"])
            self.assertTrue(body["text"]["format"]["strict"])
            content=body["input"][0]["content"]
            self.assertIn("Musterwort",content[0]["text"])
            self.assertEqual(content[1]["type"],"input_image")
            self.requests.append("review")
            result=dict(frames=[board()],changes=[change()],uncertain=False)
            block=dict(type="output_text",text=json.dumps(result))
            out=dict(status="completed",output=[dict(type="message",content=[block])],
                     usage=dict(input_tokens=1700,output_tokens=120))
        return httpx.Response(200,json=out,request=request)

    def test_queue_to_archive_and_resume(self):
        with patch("precision.probe_duration",return_value=60), \
             patch("precision.audio_window",return_value=(b"audio",60,False)), \
             patch("precision.images_for",return_value=[dict(time=2.,image=b"jpg",local="Musterwort")]), \
             patch("precision.transcribe_ear",side_effect=AssertionError("Unexpected provider")):
            self.api.add_paths([str(self.video),str(self.doc)])
            self.assertTrue(self.api.enqueue_staged(workflow="precision")["ok"])
            task=self.api.queue[0]
            self.assertNotIn("offline-stub",json.dumps(task))
            self.api._execute_single_task(task)
            self.assertEqual(task["status"],"done",task.get("error"))
            self.assertEqual(self.requests,["asr","review","blind"])
            self.assertEqual(len([p for p in self.settings.output_dir.iterdir() if not p.name.startswith(".")]),1)
            item=self.api.read_library()["entries"][0]
            self.assertIn("Lesen Musterwort und die Aufgabe",Path(item["path"]).read_text())
            self.assertIn("说话人",Path(item["audit"]).read_text())
            self.assertIn("1 处校正",item["summary"])
            self.assertIn("Musterwert",(Path(item["audit"]).parent/"原始识别"/"语音.md").read_text())
            self.assertEqual((Path(item["archive"])/self.doc.name).read_bytes(),self.doc.read_bytes())
            self.assertNotIn("offline-stub",json.dumps(self.api.get_settings()))
            self.api.add_paths([str(self.video),str(self.doc)])
            self.api.enqueue_staged(workflow="precision")
            retry=self.api.queue[-1]
            self.api._execute_single_task(retry)
            self.assertEqual(retry["status"],"done",retry.get("error"))
            self.assertEqual(len(self.requests),3)
            for f in self.root.rglob("*.json"):
                self.assertNotIn(b"offline-stub",f.read_bytes())

    def test_no_silent_provider_fallback_or_charge(self):
        self.settings.precision_key=""
        self.settings.openai_api_key="unrelated"
        self.settings.openai_base_url="https://example.invalid/v1"
        self.api.add_paths([str(self.video)])
        self.assertFalse(self.api.start_job(workflow="precision")["ok"])
        self.assertTrue(self.api.staged_files)
        self.settings.precision_key="offline-stub"
        self.assertFalse(self.api.enqueue_staged(workflow="precision",align_speakers=True)["ok"])
        self.assertFalse(self.api.enqueue_staged(workflow="other")["ok"])
        self.assertFalse(self.api.queue)
        self.assertFalse(self.requests)

    def test_limits_and_corrupt_cache(self):
        client=Session("offline-stub",self.root/"cache",.001)
        self.addCleanup(client.client.close)
        with self.assertRaisesRegex(RuntimeError,"预算"):
            client.hear(b"no",60,["Beispiel"])
        self.assertFalse(self.requests)
        client.limit=5
        client.hear(b"a",60,["Lesen"])
        next(client.cache.glob("hear-*.json")).write_text('{"value":{},"digest":"bad"}')
        with self.assertRaisesRegex(ValueError,"校验"):
            client.hear(b"a",60,["Lesen"])
        self.assertEqual(len(self.requests),1)
        client.hear(b"a",60,["Beispiel"])
        self.assertEqual(len(self.requests),2)

    def test_blank_audio_and_malformed_review(self):
        with patch("precision.probe_duration",return_value=60), \
             patch("precision.audio_window",return_value=(b"x",60,False)), \
             patch.object(Session,"hear",return_value={"text":"","weak":False,"scored":False}), \
             patch.object(Session,"compare",return_value=dict(changes=[],frames=[],uncertain=True)):
            with self.assertRaisesRegex(ValueError,"均无正文"):
                precision.run(self.video,"audio","",self.settings,self.root,"none",False,lambda *_:None)
        for bad in [dict(changes=[],frames=[],uncertain=False),
                    dict(changes=[change(1)],frames=[board()],uncertain=False),
                    dict(changes=[],frames=[board()],uncertain="false")]:
            with self.assertRaises(ValueError):
                parse_review(bad,1)

    def test_immutable_evidence_and_intentional_examples(self):
        def check(primary="Musterwert",ocr="Musterwort",ref="Musterwort",replay="Musterwort",
                  intentional=False,uncertain=False):
            c=change()
            c["intentional"]=intentional
            return verify_changes(primary,[dict(local=ocr,time=1)],
                    dict(changes=[c],frames=[board()],uncertain=uncertain),ref,replay,"[00:00:00]")
        for opts in [dict(ocr=""),dict(replay=""),dict(uncertain=True),dict(ref="Musterwort Musterwert"),
                     dict(primary="Musterwert Musterwert"),dict(primary="falsch Musterwert"),
                     dict(primary="Musterwerte"),dict(ref=""),dict(intentional=True)]:
            result,edits,_=check(**opts)
            self.assertFalse(edits)
            self.assertEqual(result[-1],opts.get("primary","Musterwert"))
        for local in ["Musterwort",""]:
            result,edits,issues=verify_changes("Musterwort",[dict(local=local,time=3)],
                    dict(frames=[board("Musterwert")],changes=[change(0)],uncertain=False),
                    "Musterwort","","[00:00:00]")
            self.assertEqual(bool(edits),bool(local))
            self.assertEqual(bool(issues),not local)
            self.assertEqual(result[0],local or "Musterwert")

    def test_ranges_and_speaker_boundaries(self):
        r=dict(start=0,end=10,frames=[1,3],text="eins",silent=False)
        for delta in [dict(start=1),dict(end=9),dict(frames=[2,1]),dict(frames=[10]),dict(text="")]:
            with self.assertRaises(ValueError):
                validate_ranges([{**r,**delta}],10)
        self.assertEqual(align_turns(0,10,"eins zwei",[(0,"B","eins"),(4,"A","zwei")])[-1][1],"A")
        self.assertFalse(align_turns(0,10,"eins zwei",[(0,"A","andere")])[0][1])

    @unittest.skipUnless(shutil.which("node"),"Node required for UI test")
    def test_buttons_for_six_or_more(self):
        js=HTML_UI[HTML_UI.index("  function choose(i, index)"):HTML_UI.index("  async function deliveryAction(")]
        subprocess.run(["node","-e","""
          const assert=require('node:assert/strict'), nodes={'segments-0':{},'send-0':{}};
          const document={getElementById:k=>nodes[k]}, nfmt=String;
          const p={index:0,copied:new Set([1])},rowProgress=()=>p;
          const courses=[{plan:{sizes:[]}}];
        """+js+"""
          for (let n of [6,7,15]){
            courses[0].plan.sizes=Array(n).fill(20000);
            choose(0,5);
            const html=nodes['segments-0'].innerHTML;
            assert.equal((html.match(/<button/g)||[]).length,n);
            assert(!html.includes('<select'));
            assert(html.includes('aria-pressed="true" aria-label="第 6 份'));
            assert.equal(nodes['send-0'].textContent,'复制第 6 份');
          }
        """],check=True)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"FFmpeg required")
    def test_synthetic_video_with_real_windows(self):
        subprocess.run(["ffmpeg","-loglevel","error","-y","-f","lavfi","-i","testsrc2=size=160x100:rate=4",
                        "-f","lavfi","-i","sine=frequency=350:sample_rate=16000","-t","65","-c:v","mpeg4",
                        "-c:a","aac",str(self.video)],check=True)
        duration=precision.probe_duration(self.video)
        rows=[]
        start=0
        with patch("precision.page_ocr.image_ocr",return_value=[]):
            while start<duration:
                with tempfile.TemporaryDirectory() as folder:
                    wave,end,silent=precision.audio_window(self.video,Path(folder),start,duration)
                    self.assertTrue(wave.startswith(b"RIFF"))
                    images=precision.images_for(self.video,Path(folder),self.root/"frames",start,end,.025)
                    self.assertTrue(1<=len(images)<=8)
                    rows.append(dict(start=start,end=end,silent=silent,text="ok",frames=[f["time"] for f in images]))
                    start=end
        validate_ranges(rows,duration)
        self.assertEqual(len(rows),2)
        self.assertGreater(max(rows[0]["frames"]),30)
        self.assertTrue(all(not r["silent"] for r in rows))
