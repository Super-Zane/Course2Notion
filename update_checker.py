"""GitHub Releases update checker / downloader for Course2Notion."""

from __future__ import annotations

import plistlib
import re
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx


GITHUB_REPO = "Super-Zane/Course2Notion"
GITHUB_RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases"
LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
FALLBACK_VERSION = "4.7.0"


def current_version() -> str:
    """Read CFBundleShortVersionString from the .app; fall back for source runs."""
    try:
        # .../Course2Notion.app/Contents/Resources/app/update_checker.py
        contents_dir = Path(__file__).resolve().parents[2]
        plist_path = contents_dir / "Info.plist"
        if plist_path.exists():
            with plist_path.open("rb") as fh:
                data = plistlib.load(fh)
            version = str(data.get("CFBundleShortVersionString") or "").strip()
            if version:
                return version
    except Exception:
        pass
    return FALLBACK_VERSION


def version_tuple(version: str) -> tuple[int, ...]:
    parts = [int(x) for x in re.findall(r"\d+", version or "")]
    return tuple(parts[:4]) if parts else (0,)


def is_newer(latest: str, current: str) -> bool:
    """Return True when latest > current (4.7.0 > 4.6.3, 4.7.0 > 4.7.0-rc1 etc.)."""
    return version_tuple(latest) > version_tuple(current)


def _pick_dmg_asset(assets: Any) -> Optional[Dict[str, Any]]:
    candidates = [
        a for a in (assets or [])
        if isinstance(a, dict) and str(a.get("name", "")).lower().endswith(".dmg")
    ]
    for asset in candidates:
        if "arm64" in str(asset.get("name", "")).lower():
            return asset
    return candidates[0] if candidates else None


def check_for_update(
    current: Optional[str] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Query GitHub Releases/latest and compare with the running app version."""
    current = (current or current_version()).lstrip("vV")
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "Course2Notion-Updater",
    }
    try:
        with httpx.Client(timeout=httpx.Timeout(timeout), follow_redirects=True) as client:
            resp = client.get(LATEST_RELEASE_API, headers=headers)
    except Exception as exc:
        return {"ok": False, "current_version": current, "error": f"检查更新失败：{exc}"}

    if resp.status_code == 404:
        return {"ok": False, "current_version": current, "error": "GitHub 上还没有已发布的 Release"}
    if resp.status_code in (403, 429):
        return {"ok": False, "current_version": current, "error": "GitHub 暂时限流（403/429），请稍后再试"}
    if resp.status_code >= 400:
        return {"ok": False, "current_version": current, "error": f"GitHub 返回 HTTP {resp.status_code}"}
    try:
        data = resp.json()
    except Exception as exc:
        return {"ok": False, "current_version": current, "error": f"GitHub 返回内容无法解析：{exc}"}

    latest = str(data.get("tag_name") or data.get("name") or "").lstrip("vV")
    if not latest:
        return {"ok": False, "current_version": current, "error": "GitHub Release 没有版本号"}
    asset = _pick_dmg_asset(data.get("assets") or [])
    has_update = is_newer(latest, current)
    result: Dict[str, Any] = {
        "ok": True,
        "current_version": current,
        "latest_version": latest,
        "has_update": has_update,
        "release_name": str(data.get("name") or ""),
        "release_url": str(data.get("html_url") or GITHUB_RELEASES_PAGE),
        "published_at": str(data.get("published_at") or ""),
        "notes": str(data.get("body") or ""),
        "dmg_name": str(asset.get("name") or "") if asset else "",
        "dmg_url": str(asset.get("browser_download_url") or "") if asset else "",
        "dmg_size": int(asset.get("size") or 0) if asset else 0,
    }
    return result


def download_update_asset(
    asset: Dict[str, Any],
    dest_dir: Optional[Path] = None,
    timeout: float = 300.0,
) -> Dict[str, Any]:
    """Download the DMG asset into ~/Downloads (or dest_dir), verifying its size."""
    url = str(asset.get("dmg_url") or "")
    filename = Path(str(asset.get("dmg_name") or "")).name
    if not url or not filename.lower().endswith(".dmg"):
        return {"ok": False, "error": "没有找到可下载的 .dmg 安装包"}
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "github.com"
        or not parsed.path.startswith(f"/{GITHUB_REPO}/releases/download/")
    ):
        return {"ok": False, "error": "更新包地址不是预期的 GitHub Release 下载地址"}

    download_dir = dest_dir or (Path.home() / "Downloads")
    download_dir.mkdir(parents=True, exist_ok=True)
    dest = download_dir / filename
    expected = int(asset.get("dmg_size") or 0)
    try:
        if dest.exists() and (not expected or dest.stat().st_size == expected):
            return {
                "ok": True,
                "path": str(dest),
                "filename": filename,
                "bytes": dest.stat().st_size,
                "already_downloaded": True,
            }
    except OSError:
        pass

    tmp = dest.with_suffix(dest.suffix + ".part")
    received = 0
    try:
        with httpx.Client(
            timeout=httpx.Timeout(timeout, connect=20.0),
            follow_redirects=True,
        ) as client:
            with client.stream(
                "GET", url, headers={"User-Agent": "Course2Notion-Updater"}
            ) as resp:
                resp.raise_for_status()
                with tmp.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=262144):
                        if chunk:
                            fh.write(chunk)
                            received += len(chunk)
        if expected and received != expected:
            raise RuntimeError(
                f"下载文件大小不匹配（期望 {expected:,} 字节，实际 {received:,} 字节）"
            )
        tmp.replace(dest)
        return {
            "ok": True,
            "path": str(dest),
            "filename": filename,
            "bytes": received,
            "already_downloaded": False,
        }
    except Exception as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        return {"ok": False, "error": f"下载更新包失败：{exc}"}

