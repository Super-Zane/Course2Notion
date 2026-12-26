from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import httpx

import ear_transcriber as ear
from config import Settings


class FileTranscriptionTests(TestCase):
    def test_format_and_replay_markers(self):
        def cut(cmd, check):
            Path(cmd[-1]).write_bytes(b"test")
        provider = {"name": "test", "api_key": "offline"}
        with TemporaryDirectory() as tmp, patch("providers.get_provider_by_id", return_value=provider), \
             patch("subprocess.run", side_effect=cut), patch.object(ear, "_request_with_retry") as request:
            audio = Path(tmp) / "test.mp3"
            audio.write_bytes(b"test")
            request.return_value = httpx.Response(200, json={"text": "Guten Tag", "languages": [{"code": "de"}]})
            model = "prov:test:gpt-transcribe"
            text, meta = ear._transcribe_openai_compat_provider(audio, 650, model, Settings())
            self.assertEqual(request.call_count, 3)
            self.assertEqual(meta["sentence_count"], 3)
            self.assertTrue(all(c.kwargs["data"]["response_format"] == "json" for c in request.call_args_list))
            self.assertIn("[10:00] 【片段起点】Guten Tag", text)
            self.assertIn("未区分说话人", text)
            self.assertNotEqual(ear.transcript_cache(Path(tmp), model), ear.transcript_cache(Path(tmp), "assemblyai"))
            request.reset_mock()
            request.return_value = httpx.Response(200, json={"segments": [{"start": 6, "text": "Hallo"}]})
            text, _ = ear._transcribe_openai_compat_provider(audio, 80, "prov:test:other", Settings())
            self.assertEqual(request.call_args.kwargs["data"]["response_format"], "verbose_json")
            self.assertIn("[00:06] Hallo", text)
