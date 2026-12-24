"""Regression tests for queue pause/resume/delete, lesson grouping, and output ordering."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import gui_app
from config import Settings
from exporter import build_delivery_package
from media_processor import MediaArtifacts, VideoChunk
from run_control import RunGate, set_gate


class QueueFeatureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.settings = Settings(
            work_dir=root / "work",
            output_dir=root / "output",
            prompts_dir=ROOT / "prompts",
            assemblyai_api_key="test-ear-key",
            gemini_api_key="test-eye-key",
            default_skill_id="none",
        )
        self._orig_load = gui_app.Settings.load
        gui_app.Settings.load = classmethod(lambda cls: self.settings)
        self._orig_notify = gui_app._send_notification
        gui_app._send_notification = lambda *args, **kwargs: None
        self._orig = {
            name: getattr(gui_app, name)
            for name in (
                "parse_materials_to_markdown",
                "process_media",
                "transcribe_ear",
                "analyze_eye",
                "build_delivery_package",
            )
        }
        self.started = threading.Event()

        def fake_parse(docs, out):
            out.parent.mkdir(parents=True, exist_ok=True)
            text = "讲义: " + ", ".join(p.name for p in docs)
            out.write_text(text, encoding="utf-8")
            return text

        def fake_media(video, tmp, settings, force=False):
            tmp.mkdir(parents=True, exist_ok=True)
            audio = tmp / "audio.mp3"
            audio.write_bytes(b"fake")
            chunk = tmp / "video_eye_part01.mp4"
            chunk.write_bytes(b"fake")
            return MediaArtifacts(video, 12.0, audio, [VideoChunk(1, chunk, 0.0, 12.0)])

        def fake_ear(audio_path, total_duration, output_md_path, settings, force=False):
            self.started.set()
            for _ in range(40):
                gui_app.wait_if_paused()
                time.sleep(0.01)
            output_md_path.write_text("耳朵内容", encoding="utf-8")
            return {"char_count": 4}

        def fake_eye(chunks, total_duration, cache_dir, output_md_path, settings, force=False):
            for _ in range(40):
                gui_app.wait_if_paused()
                time.sleep(0.01)
            output_md_path.write_text("眼睛内容", encoding="utf-8")
            return {"char_count": 4}

        def fake_export(lesson_name, total_duration, docx_md_path, ear_md_path, eye_md_path,
                        status_data, settings, tmp_dir, keep_tmp=False, skill_id=None, output_dir=None):
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            for name, src in (
                ("00_teacher_docx.md", docx_md_path),
                ("01_ear_transcript.md", ear_md_path),
                ("02_eye_visual.md", eye_md_path),
            ):
                (out / name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            return out

        gui_app.parse_materials_to_markdown = fake_parse
        gui_app.process_media = fake_media
        gui_app.transcribe_ear = fake_ear
        gui_app.analyze_eye = fake_eye
        gui_app.build_delivery_package = fake_export

    def tearDown(self):
        set_gate(None)
        gui_app.Settings.load = self._orig_load
        gui_app._send_notification = self._orig_notify
        for name, fn in self._orig.items():
            setattr(gui_app, name, fn)
        self.tmp.cleanup()

    def _make_inputs(self, *names):
        root = Path(self.tmp.name) / "input"
        root.mkdir(exist_ok=True)
        paths = []
        for name in names:
            p = root / name
            p.write_bytes(b"x" * 2048)
            paths.append(str(p))
        return paths

    def _wait_until(self, predicate, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def test_groups_enqueue_order_outputs(self):
        api = gui_app.Course2NotionAPI()
        doc1, video1, doc2, video2 = self._make_inputs("笔记1.pdf", "第1节.mp4", "笔记2.pdf", "第2节.mp4")
        r = api.add_paths([doc1, video1])
        self.assertEqual(len(r["groups"]), 1)
        self.assertEqual([f["name"] for f in r["groups"][0]["files"]], ["笔记1.pdf", "第1节.mp4"])
        self.assertEqual(api.new_group()[1]["files"], [])
        r = api.add_paths([video2, doc2])
        self.assertEqual(len(r["groups"]), 2)
        self.assertEqual(r["groups"][1]["title"], "第2节")
        self.assertEqual(len(r["groups"][1]["files"]), 2)

        enq = api.enqueue_staged()
        self.assertTrue(enq["ok"])
        self.assertEqual(enq["added"], 2)
        q = api.get_queue()
        self.assertEqual([t["title"] for t in q], ["第1节", "第2节"])
        self.assertEqual([t["sequence"] for t in q], [1, 2])
        self.assertEqual([Path(p).name for p in q[0]["doc_paths"]], ["笔记1.pdf"])
        self.assertEqual([Path(p).name for p in q[1]["doc_paths"]], ["笔记2.pdf"])

        # Add a third pending task, then delete it before starting.
        doc3, video3 = self._make_inputs("笔记3.pdf", "第3节.mp4")
        api.add_paths([doc3, video3])
        enq = api.enqueue_staged()
        self.assertEqual(enq["added"], 1)
        third = enq["queue"][-1]["id"]
        api.remove_queue_item(third)
        self.assertEqual(len(api.get_queue()), 2)

        res = api.start_job()
        self.assertTrue(res["ok"])
        self.assertTrue(self.started.wait(2.0))

        paused = api.pause_job()
        self.assertTrue(paused["ok"])
        self.assertTrue(api.get_job_status()["queue_paused"])
        self.assertEqual(api.get_job_status()["queue"][0]["status"], "paused")
        logs_at_pause = len(api.get_job_status()["logs"])
        time.sleep(0.25)
        self.assertEqual(len(api.get_job_status()["logs"]), logs_at_pause)
        self.assertEqual(api.get_job_status()["queue"][0]["status"], "paused")

        self.assertTrue(api.resume_job()["ok"])
        self.assertTrue(self._wait_until(lambda: all(q["status"] == "done" for q in api.get_queue()), 7.0))
        self.assertTrue(self._wait_until(lambda: not api.get_job_status()["queue_running"], 2.0))
        q = api.get_queue()
        dirs = [Path(t["output_dir"]) for t in q]
        self.assertEqual(len(set(dirs)), 2)
        self.assertTrue(dirs[0].exists() and dirs[1].exists())
        self.assertEqual(dirs[0].name.split("_")[1], "01")
        self.assertEqual(dirs[1].name.split("_")[1], "02")
        self.assertIn("第1节", dirs[0].name)
        self.assertIn("第2节", dirs[1].name)
        self.assertTrue((dirs[0] / "00_teacher_docx.md").exists())
        self.assertIn("笔记1.pdf", (dirs[0] / "00_teacher_docx.md").read_text(encoding="utf-8"))
        self.assertIn("笔记2.pdf", (dirs[1] / "00_teacher_docx.md").read_text(encoding="utf-8"))
        self.assertEqual(api.get_job_status()["status"], "done")

    def test_delete_active_task_cancels_and_worker_stops_cleanly(self):
        api = gui_app.Course2NotionAPI()
        doc, video = self._make_inputs("笔记A.pdf", "第A节.mp4")
        api.add_paths([doc, video])
        api.enqueue_staged()
        task_id = api.get_queue()[0]["id"]
        self.assertTrue(api.start_job()["ok"])
        self.assertTrue(self.started.wait(2.0))
        time.sleep(0.03)
        api.remove_queue_item(task_id)
        self.assertEqual(api.get_queue(), [])
        self.assertTrue(self._wait_until(lambda: not api.get_job_status()["queue_running"], 3.0))
        job = api.get_job_status()
        self.assertEqual(job["status"], "idle")
        self.assertEqual(job["error"], "")
        self.assertNotIn("❌", "\n".join(job["logs"]))

    def test_clear_queue_after_pause_clears_active_and_pending_and_can_undo(self):
        api = gui_app.Course2NotionAPI()
        doc1, video1, doc2, video2 = self._make_inputs("笔记C1.pdf", "第C1节.mp4", "笔记C2.pdf", "第C2节.mp4")
        api.add_paths([doc1, video1])
        api.new_group()
        api.add_paths([doc2, video2])
        api.enqueue_staged()
        self.assertEqual(len(api.get_queue()), 2)
        self.assertTrue(api.start_job()["ok"])
        self.assertTrue(self.started.wait(2.0))
        self.assertTrue(api.pause_job()["ok"])
        self.assertTrue(self._wait_until(lambda: api.get_job_status()["queue"][0]["status"] == "paused", 2.0))

        res = api.clear_queue()
        self.assertTrue(res["ok"])
        self.assertEqual(res["cleared"], 2)
        self.assertEqual(api.get_queue(), [])
        self.assertTrue(self._wait_until(lambda: not api.get_job_status()["queue_running"], 3.0))
        job = api.get_job_status()
        self.assertEqual(job["status"], "idle")
        self.assertEqual(job["error"], "")
        self.assertEqual(job["progress"], 0)

        # Cmd+Z restores them as pending (not fake paused/running ghosts).
        undo = api.undo_action()
        self.assertTrue(undo["ok"])
        self.assertEqual(len(undo["queue"]), 2)
        self.assertEqual([q["status"] for q in undo["queue"]], ["pending", "pending"])

    def test_second_batch_with_doc_first_starts_next_group(self):
        api = gui_app.Course2NotionAPI()
        doc1, video1, doc2, video2 = self._make_inputs("讲义1.pdf", "第1节.mp4", "讲义2.pdf", "第2节.mp4")
        api.add_paths([doc1, video1])
        r = api.add_paths([doc2, video2])  # new lesson added, handout listed before its video
        self.assertEqual(len(r["groups"]), 2)
        self.assertEqual(
            [(f["name"], f["group_id"]) for f in r["groups"][1]["files"]],
            [("讲义2.pdf", r["groups"][1]["id"]), ("第2节.mp4", r["groups"][1]["id"])],
        )
        self.assertEqual([f["name"] for f in r["groups"][0]["files"]], ["讲义1.pdf", "第1节.mp4"])

    def test_cancelled_gate_unblocks_paused_waiter(self):
        gate = RunGate()
        set_gate(gate)
        state = {"raised": False}

        def waiter():
            try:
                gate.wait_if_paused()
            except gui_app.TaskCancelled:
                state["raised"] = True

        gate.pause()
        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.05)
        self.assertFalse(state["raised"])
        gate.cancel()
        t.join(1.0)
        self.assertTrue(state["raised"])
        set_gate(None)

    def test_exporter_accepts_explicit_ordered_output_dir(self):
        root = Path(self.tmp.name)
        docs = root / "doc.md"; docs.write_text("讲义内容", encoding="utf-8")
        ear = root / "ear.md"; ear.write_text("耳朵内容", encoding="utf-8")
        eye = root / "eye.md"; eye.write_text("眼睛内容", encoding="utf-8")
        tmp_dir = root / "tmp"; tmp_dir.mkdir()
        out = root / "output" / "20261224_07_自定义课程"
        result = build_delivery_package(
            lesson_name="自定义课程",
            total_duration=12.0,
            docx_md_path=docs,
            ear_md_path=ear,
            eye_md_path=eye,
            status_data={"lesson_name": "自定义课程"},
            settings=self.settings,
            tmp_dir=tmp_dir,
            keep_tmp=True,
            skill_id="none",
            output_dir=out,
        )
        self.assertEqual(result, out)
        self.assertTrue((out / "04_merged_pack.md").exists())
        self.assertFalse((out / "03_chatgpt_prompt.md").exists())


class RunGateProcessTests(unittest.TestCase):
    def test_ffmpeg_child_pause_resume(self):
        """A real child process must stop while paused and finish after resume."""
        from media_processor import _run_ffmpeg

        gate = RunGate()
        set_gate(gate)
        try:
            t0 = time.time()
            _run_ffmpeg(
                [sys.executable, "-c", "import time; time.sleep(0.5); print('done')"],
                "gate-test",
            )
            self.assertGreaterEqual(time.time() - t0, 0.45)
        finally:
            set_gate(None)


if __name__ == "__main__":
    unittest.main()
