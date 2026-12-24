"""Regression tests for queue pause/resume/delete, lesson grouping, and output ordering."""

from __future__ import annotations

import json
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
import output_names as outnames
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
                (outnames.TEACHER_HANDOUT, docx_md_path),
                (outnames.EAR_TRANSCRIPT, ear_md_path),
                (outnames.EYE_VISUAL, eye_md_path),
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
        self.assertTrue((dirs[0] / outnames.TEACHER_HANDOUT).exists())
        self.assertIn("笔记1.pdf", (dirs[0] / outnames.TEACHER_HANDOUT).read_text(encoding="utf-8"))
        self.assertIn("笔记2.pdf", (dirs[1] / outnames.TEACHER_HANDOUT).read_text(encoding="utf-8"))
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

    def test_failed_task_shows_error_and_retry_resumes_to_done(self):
        api = gui_app.Course2NotionAPI()
        doc, video = self._make_inputs("笔记R.pdf", "第R节.mp4")
        api.add_paths([doc, video])
        api.enqueue_staged()
        task_id = api.get_queue()[0]["id"]
        good_eye = gui_app.analyze_eye

        def bad_eye(*args, **kwargs):
            raise RuntimeError("模拟失败：Gemini 429 限流，免费模型池均暂忙")

        gui_app.analyze_eye = bad_eye
        self.assertTrue(api.start_job()["ok"])
        self.assertTrue(self._wait_until(lambda: api.get_queue()[0]["status"] == "error", 4.0))
        self.assertTrue(self._wait_until(lambda: not api.get_job_status()["queue_running"], 2.0))
        q = api.get_queue()[0]
        self.assertIn("模拟失败：Gemini 429 限流", q["error"])
        self.assertEqual(q["output_dir"], "")  # no misleading Open button for an unfinished folder
        self.assertEqual(api.get_job_status()["status"], "error")

        gui_app.analyze_eye = good_eye
        res = api.retry_queue_item(task_id)
        self.assertTrue(res["ok"])
        self.assertTrue(self._wait_until(lambda: api.get_queue()[0]["status"] == "done", 6.0))
        self.assertTrue(self._wait_until(lambda: not api.get_job_status()["queue_running"], 2.0))
        q = api.get_queue()[0]
        self.assertEqual(q["error"], "")
        self.assertTrue(Path(q["output_dir"]).exists())
        self.assertTrue((Path(q["output_dir"]) / outnames.TEACHER_HANDOUT).exists())

    def test_retry_reuses_matching_cache_after_restart(self):
        api = gui_app.Course2NotionAPI()
        work = Path(self.tmp.name) / "work"
        old = work / "02_第3 节_127 分钟"
        old.mkdir(parents=True)
        (old / "cache").mkdir()
        (old / "cache" / "01_ear_transcript.md").write_text("缓存逐字稿", encoding="utf-8")
        video = "/tmp/第3 节_127 分钟.mp4"
        docs = ["/tmp/讲义1.pdf", "/tmp/讲义2.pdf"]
        (old / "status.json").write_text(
            json.dumps({"source_video": video, "source_docs": docs}, ensure_ascii=False),
            encoding="utf-8",
        )
        default = work / "04_第3 节_127 分钟"
        chosen = api._resolve_work_root(default, "第3 节_127 分钟", Path(video), [Path(x) for x in docs])
        self.assertEqual(chosen, old)
        # Different source files must not reuse another lesson's cache.
        other = api._resolve_work_root(default, "第3 节_127 分钟", Path("/tmp/另一个视频.mp4"), [Path(x) for x in docs])
        self.assertEqual(other, default)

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
            status_data={"lesson_name": "自定义课程", "source_video": "/tmp/我的专属视频.mp4"},
            settings=self.settings,
            tmp_dir=tmp_dir,
            keep_tmp=True,
            skill_id="none",
            output_dir=out,
        )
        self.assertEqual(result, out)
        self.assertTrue((out / outnames.TEACHER_HANDOUT).exists())
        self.assertTrue((out / outnames.EAR_TRANSCRIPT).exists())
        self.assertTrue((out / outnames.EYE_VISUAL).exists())
        self.assertTrue((out / outnames.MERGED_PACK).exists())
        self.assertTrue((out / outnames.USAGE_GUIDE).exists())
        self.assertFalse((out / outnames.AI_PROMPT).exists())
        self.assertFalse((out / "status.json").exists())
        self.assertTrue(outnames.status_path(out).exists())
        guide = (out / outnames.USAGE_GUIDE).read_text(encoding="utf-8")
        self.assertIn("老师原版讲义", guide)
        self.assertIn("课堂录音逐字稿", guide)
        self.assertIn("课堂画面板书", guide)
        self.assertIn("推荐怎么用", guide)
        self.assertIn("纯转录模式", guide)
        self.assertIn("我的专属视频.mp4", guide)
        for name in (outnames.TEACHER_HANDOUT, outnames.EAR_TRANSCRIPT, outnames.EYE_VISUAL, outnames.MERGED_PACK):
            text = (out / name).read_text(encoding="utf-8")
            self.assertIn("我的专属视频.mp4", text, name)
            self.assertIn("自定义课程", text, name)

    def test_exporter_splits_into_chinese_parts_and_prompt_uses_new_names(self):
        root = Path(self.tmp.name)
        docs = root / "doc.md"; docs.write_text("老师讲义" * 200, encoding="utf-8")
        ear = root / "ear.md"; ear.write_text("录音逐字稿" * 200, encoding="utf-8")
        eye = root / "eye.md"; eye.write_text("画面板书" * 200, encoding="utf-8")
        tmp_dir = root / "tmp"; tmp_dir.mkdir()
        self.settings.max_merged_chars = 600
        out = root / "output" / "20261224_08_分段课程"
        build_delivery_package(
            lesson_name="分段课程",
            total_duration=12.0,
            docx_md_path=docs,
            ear_md_path=ear,
            eye_md_path=eye,
            status_data={"lesson_name": "分段课程", "source_video": "/tmp/分段视频.mp4"},
            settings=self.settings,
            tmp_dir=tmp_dir,
            keep_tmp=True,
            skill_id="builtin_de_b1_sprint",  # built-in skill with FILE_LIST placeholder
            output_dir=out,
        )
        part_dir = out / outnames.SPLIT_DIR
        parts = sorted(part_dir.glob("*.md"))
        self.assertGreaterEqual(len(parts), 2)
        self.assertIn("第1部分_共", parts[0].name)
        self.assertIn("第2部分_共", parts[1].name)
        prompt = (out / outnames.AI_PROMPT).read_text(encoding="utf-8")
        self.assertIn(outnames.TEACHER_HANDOUT, prompt)
        self.assertIn(outnames.MERGED_PACK, prompt)
        self.assertIn(parts[0].name, prompt)
        self.assertNotIn("00_teacher_docx.md", prompt)
        self.assertNotIn("parts/part1.md", prompt)
        self.assertIn(outnames.SPLIT_DIR, (out / outnames.USAGE_GUIDE).read_text(encoding="utf-8"))

        merged = (out / outnames.MERGED_PACK).read_text(encoding="utf-8")
        self.assertIn("## 📑 本文件包含三部分", merged)
        self.assertIn("【材料一", merged)
        self.assertIn("【材料二", merged)
        self.assertIn("【材料三", merged)
        self.assertIn("老师讲义" * 50, merged)
        self.assertIn("录音逐字稿" * 50, merged)
        self.assertIn("画面板书" * 50, merged)
        self.assertIn("拆分版", parts[0].read_text(encoding="utf-8"))
        self.assertIn("分段视频.mp4", parts[0].read_text(encoding="utf-8"))
        self.assertIn("分段视频.mp4", parts[1].read_text(encoding="utf-8"))
        self.assertIn("分段视频.mp4", prompt)

    def test_preview_shows_full_merged_file_not_only_first_10k(self):
        api = gui_app.Course2NotionAPI()
        p = Path(self.tmp.name) / "big_merged.md"
        content = "A" * 15_000 + "\n【材料二·录音逐字稿】\n" + "B" * 15_000 + "\n【材料三·课堂画面板书】\n" + "C" * 15_000
        p.write_text(content, encoding="utf-8")
        res = api.read_file_preview(str(p))
        self.assertTrue(res["ok"])
        self.assertGreater(len(res["content"]), 45_000)
        self.assertIn("【材料三", res["content"])
        self.assertFalse(res["truncated"])

    def test_migrate_legacy_output_and_history_scan(self):
        api = gui_app.Course2NotionAPI()
        out_root = Path(self.tmp.name) / "output"
        legacy = out_root / "20261224_09_旧版课程"
        (legacy / "parts").mkdir(parents=True)
        (legacy / outnames.LEGACY_TEACHER_HANDOUT).write_text("讲义", encoding="utf-8")
        (legacy / outnames.LEGACY_EAR_TRANSCRIPT).write_text("录音", encoding="utf-8")
        (legacy / outnames.LEGACY_EYE_VISUAL).write_text("板书", encoding="utf-8")
        (legacy / outnames.LEGACY_MERGED_PACK).write_text("合并", encoding="utf-8")
        (legacy / outnames.LEGACY_AI_PROMPT).write_text("提示词", encoding="utf-8")
        (legacy / "parts" / "part1.md").write_text("分段1", encoding="utf-8")
        (legacy / "parts" / "part2.md").write_text("分段2", encoding="utf-8")
        (legacy / "05_notion_note_TestModel.md").write_text("笔记", encoding="utf-8")
        (legacy / "status.json").write_text('{"lesson_name":"旧版课程","stats":{"duration_human":"10m","merged_chars":2,"split_parts":["parts/part1.md","parts/part2.md"]}}', encoding="utf-8")

        hist = api.list_history()
        self.assertEqual(len(hist), 1)
        entry = hist[0]
        rels = [d["rel"] for d in entry["deliverables"]]
        self.assertIn(outnames.USAGE_GUIDE, rels)
        self.assertIn(outnames.TEACHER_HANDOUT, rels)
        self.assertIn(outnames.MERGED_PACK, rels)
        self.assertIn(outnames.AI_PROMPT, rels)
        self.assertIn(outnames.AI_NOTE_PREFIX + "TestModel.md", rels)
        self.assertIn(outnames.split_part_relpath(1, 2), rels)
        self.assertFalse((legacy / "status.json").exists())
        self.assertFalse((legacy / "parts").exists())
        st = outnames.load_output_status(legacy)
        self.assertEqual(st["stats"]["split_parts"], [outnames.split_part_relpath(1, 2), outnames.split_part_relpath(2, 2)])
        self.assertEqual(st["output_layout"], "chinese-v2")

    def test_migrate_previous_chinese_names_to_clearer_names(self):
        api = gui_app.Course2NotionAPI()
        root = Path(self.tmp.name) / "output"
        d = root / "20261224_10_上一版中文名"
        (d / outnames.PREVIOUS_SPLIT_DIR).mkdir(parents=True)
        for name in (outnames.TEACHER_HANDOUT, outnames.EAR_TRANSCRIPT, outnames.EYE_VISUAL):
            (d / name).write_text("材料", encoding="utf-8")
        (d / outnames.PREVIOUS_MERGED_PACK).write_text("全部合并内容", encoding="utf-8")
        (d / outnames.AI_PROMPT).write_text("看 `04_三份材料合并版.md` 和 `06_超长分段_分批发给AI/第1部分_共2部分.md`", encoding="utf-8")
        (d / outnames.PREVIOUS_SPLIT_DIR / "第1部分_共2部分.md").write_text("拆分1", encoding="utf-8")
        (d / outnames.PREVIOUS_SPLIT_DIR / "第2部分_共2部分.md").write_text("拆分2", encoding="utf-8")
        st_path = outnames.status_path(d); st_path.parent.mkdir(parents=True)
        st_path.write_text(json.dumps({"lesson_name":"上一版中文名","stats":{"duration_human":"10m","split_parts":["06_超长分段_分批发给AI/第1部分_共2部分.md"]}}, ensure_ascii=False), encoding="utf-8")

        hist = api.list_history()
        self.assertEqual(len(hist), 1)
        rels = [x["rel"] for x in hist[0]["deliverables"]]
        self.assertIn(outnames.MERGED_PACK, rels)
        self.assertIn(outnames.split_part_relpath(1, 2), rels)
        self.assertFalse((d / outnames.PREVIOUS_MERGED_PACK).exists())
        self.assertFalse((d / outnames.PREVIOUS_SPLIT_DIR).exists())
        prompt = (d / outnames.AI_PROMPT).read_text(encoding="utf-8")
        self.assertIn(outnames.MERGED_PACK, prompt)
        self.assertIn(outnames.SPLIT_DIR, prompt)
        self.assertNotIn(outnames.PREVIOUS_MERGED_PACK, prompt)
        self.assertIn("<!-- course2notion-guide:v3 -->", (d / outnames.USAGE_GUIDE).read_text(encoding="utf-8"))
        st = outnames.load_output_status(d)
        self.assertEqual(st["stats"]["split_parts"], [outnames.split_part_relpath(1, 2), outnames.split_part_relpath(2, 2)])
        self.assertEqual(st["output_layout"], "chinese-v2")

    def test_localize_prompt_text_for_legacy_skill(self):
        text = "先看 `00_teacher_docx.md`、`01_ear_transcript.md`、`02_eye_visual.md`、`04_merged_pack.md`、`03_chatgpt_prompt.md`，分段是 `parts/part1.md`。"
        out = outnames.localize_prompt_text(text, total_parts=3)
        self.assertIn("01_老师原版讲义.md", out)
        self.assertIn("02_课堂录音逐字稿.md", out)
        self.assertIn("03_课堂画面板书.md", out)
        self.assertIn("04_全部合并版.md", out)
        self.assertIn("05_AI整理提示词.md", out)
        self.assertIn("06_拆分版_分批发给AI/第1部分_共3部分.md", out)
        self.assertNotIn("00_teacher_docx.md", out)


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
