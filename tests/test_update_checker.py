"""Tests for the GitHub Releases update checker (no real network calls)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import gui_app
import update_checker as uc


class _FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeClient:
    payload = {}

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, headers=None):
        return _FakeResponse(self.payload)


class UpdateCheckerTests(unittest.TestCase):
    def test_version_compare(self):
        self.assertTrue(uc.is_newer("4.7.0", "4.6.3"))
        self.assertTrue(uc.is_newer("v4.10.0", "4.9.9"))
        self.assertFalse(uc.is_newer("4.7.0", "4.7.0"))
        self.assertFalse(uc.is_newer("4.6.3", "4.7.0"))

    def test_pick_dmg_asset_prefers_arm64(self):
        assets = [
            {"name": "readme.txt"},
            {"name": "Course2Notion-v4.7.0-x64.dmg"},
            {"name": "Course2Notion-v4.7.0-arm64.dmg", "browser_download_url": "u"},
        ]
        picked = uc._pick_dmg_asset(assets)
        self.assertEqual(picked["name"], "Course2Notion-v4.7.0-arm64.dmg")

    def test_check_for_update_parses_release(self):
        _FakeClient.payload = {
            "tag_name": "v4.7.0",
            "name": "Course2Notion v4.7.0",
            "html_url": "https://github.com/Super-Zane/Course2Notion/releases/tag/v4.7.0",
            "published_at": "2026-12-24T15:00:00Z",
            "body": "更新说明",
            "assets": [
                {
                    "name": "Course2Notion-v4.7.0-arm64.dmg",
                    "size": 160000000,
                    "browser_download_url": "https://github.com/Super-Zane/Course2Notion/releases/download/v4.7.0/Course2Notion-v4.7.0-arm64.dmg",
                }
            ],
        }
        with patch.object(uc.httpx, "Client", _FakeClient):
            res = uc.check_for_update(current="4.6.3")
        self.assertTrue(res["ok"])
        self.assertTrue(res["has_update"])
        self.assertEqual(res["latest_version"], "4.7.0")
        self.assertEqual(res["dmg_name"], "Course2Notion-v4.7.0-arm64.dmg")
        self.assertEqual(res["dmg_size"], 160000000)
        self.assertEqual(res["notes"], "更新说明")

    def test_check_for_update_same_version_no_update(self):
        _FakeClient.payload = {
            "tag_name": "v4.7.0",
            "html_url": "https://github.com/Super-Zane/Course2Notion/releases/tag/v4.7.0",
            "assets": [],
        }
        with patch.object(uc.httpx, "Client", _FakeClient):
            res = uc.check_for_update(current="4.7.0")
        self.assertTrue(res["ok"])
        self.assertFalse(res["has_update"])

    def test_download_rejects_non_github_url(self):
        res = uc.download_update_asset(
            {"dmg_name": "x.dmg", "dmg_url": "https://evil.example/x.dmg", "dmg_size": 1}
        )
        self.assertFalse(res["ok"])
        self.assertIn("GitHub Release", res["error"])

    def test_download_reuses_complete_existing_file(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            f = d / "Course2Notion-v4.7.0-arm64.dmg"
            f.write_bytes(b"abc")
            res = uc.download_update_asset(
                {
                    "dmg_name": f.name,
                    "dmg_url": "https://github.com/Super-Zane/Course2Notion/releases/download/v4.7.0/" + f.name,
                    "dmg_size": 3,
                },
                dest_dir=d,
            )
        self.assertTrue(res["ok"])
        self.assertTrue(res["already_downloaded"])
        self.assertEqual(res["bytes"], 3)

    def test_swap_helper_script_syntax(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "helper.sh"
            f.write_text(uc.UPDATE_HELPER_SCRIPT, encoding="utf-8")
            subprocess.run(["/bin/sh", "-n", str(f)], check=True)

    def test_install_update_refuses_when_tasks_pending(self):
        api = gui_app.Course2NotionAPI()
        api.queue = [{"id": "x", "status": "pending"}]
        res = api.install_update()
        self.assertFalse(res["ok"])
        self.assertIn("排队", res["error"])

    def test_install_update_orchestrates_download_stage_helper_and_restart(self):
        api = gui_app.Course2NotionAPI()
        api._last_update_info = {"ok": True, "has_update": True, "latest_version": "9.9.9"}
        fake_timer = MagicMock()
        with patch.object(gui_app.updater, "download_update_asset", return_value={"ok": True, "path": "/tmp/fake.dmg"}) as dl, \
             patch.object(gui_app.updater, "prepare_update_staging", return_value={"ok": True, "staging": "/tmp/stage.app"}) as prep, \
             patch.object(gui_app.updater, "launch_swap_helper", return_value={"ok": True}) as helper, \
             patch.object(gui_app.threading, "Timer", fake_timer):
            res = api.install_update()
        self.assertTrue(res["ok"])
        self.assertEqual(res["version"], "9.9.9")
        self.assertTrue(dl.called and prep.called and helper.called)
        self.assertTrue(fake_timer.called)
        args, kwargs = fake_timer.call_args
        self.assertEqual(args[0], 1.8)
        self.assertTrue(callable(args[1]))

    def test_api_download_without_check_rechecks(self):
        api = gui_app.Course2NotionAPI()
        info = {"ok": True, "has_update": False, "current_version": "4.7.0", "latest_version": "4.7.0"}
        with patch.object(gui_app.updater, "check_for_update", return_value=info):
            res = api.download_update()
        self.assertFalse(res["ok"])
        self.assertIn("已经是最新版", res["error"])


if __name__ == "__main__":
    unittest.main()
