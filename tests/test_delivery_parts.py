import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from config import Settings
from exporter import publish_file
from delivery_parts import prepare, split_for_ai, reveal_files
import gui_app


class DeliveryTests(unittest.TestCase):
    def test_limits_headers_and_roundtrip(self):
        for n in (0, 999, 1000, 1001, 1974, 4094, 48000, 98888):
            s = ("[01:22] Prüfung：你好。\n\n" * n)[:n]
            parts = split_for_ai(s, "语法课", 1000)
            self.assertEqual("".join(p.content for p in parts), s)
            self.assertLessEqual(max(len(p.text) for p in parts), 1000)
            if n <= 1000:
                self.assertEqual(parts[0].text, s)
            else:
                self.assertIn("第 1/", parts[0].text)
                self.assertIn("最后一份", parts[-1].text)
        self.assertEqual(len(split_for_ai("A"*37000, "name", 0)), 1)

    def test_long_lines_and_timestamp_boundaries(self):
        text = "ö"*49999
        chunks = split_for_ai(text, "Test", 24000)
        self.assertEqual(len(chunks), 3)
        self.assertEqual("".join(p.content for p in chunks), text)
        text = "[00:00] Test.\n"*2000
        self.assertTrue(all(p.content.startswith("[00:00]") for p in split_for_ai(text, "Test", 12000)))

    def test_ui_copy_preview_reveal_and_source_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            source=publish_file(root/"Topic", "abc 你好\n"*9900, {})
            before=source.read_bytes()
            settings=Settings(output_dir=root)
            with patch.object(gui_app.Settings,"load",return_value=settings):
                api=gui_app.Course2NotionAPI()
                [row]=api.list_history()
                self.assertEqual(len(row["plan"]["sizes"]), 3)
                key, chunks=prepare(source,24000)
                self.assertEqual(key,row["plan"]["key"])
                self.assertEqual(api.use_part(str(source),24000,key,1,"preview")["content"],chunks[1].text)
                with patch.object(gui_app,"_copy_to_clipboard") as copy:
                    self.assertTrue(api.use_part(str(source),24000,key,2,"copy")["ok"])
                    copy.assert_called_once_with(chunks[2].text)
                with patch.object(api,"open_in_finder",return_value={"ok":True}) as finder:
                    self.assertTrue(api.use_part(str(source),24000,key,0,"finder")["ok"])
                files=reveal_files(source,key,chunks)
                finder.assert_called_once_with(str(files[0]))
                self.assertEqual([p.read_text() for p in files],[p.text for p in chunks])
                self.assertEqual([p for p in root.iterdir() if not p.name.startswith(".")],[source])
                self.assertEqual(source.read_bytes(),before)
                self.assertEqual(len(api.list_history(0)[0]["plan"]["sizes"]),1)
                source.write_text(source.read_text()+"edited")
                self.assertFalse(api.use_part(str(source),24000,key,1,"copy")["ok"])
