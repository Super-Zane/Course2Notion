"""GitHub Releases update checker / downloader for Course2Notion."""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx


GITHUB_REPO = "Super-Zane/Course2Notion"
GITHUB_RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases"
LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
FALLBACK_VERSION = "4.10.0"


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



# ---- Automatic installation (staging + swap helper) -----------------------

UPDATE_HELPER_SCRIPT = r"""#!/bin/sh
# Course2Notion self-update helper. Args: PID TARGET STAGING LOG
PID="$1"
TARGET="$2"
STAGING="$3"
LOG="$4"
exec >>"$LOG" 2>&1
echo "=== $(date '+%Y-%m-%d %H:%M:%S') auto update start (pid=$PID) ==="
echo "target=$TARGET staging=$STAGING"
while kill -0 "$PID" 2>/dev/null; do
  sleep 0.3
done
sleep 1
BACKUP="${TARGET}.c2n-update-backup-$$"
if [ -e "$TARGET" ]; then
  mv "$TARGET" "$BACKUP" || { echo "backup failed"; exit 1; }
fi
if ditto "$STAGING" "$TARGET"; then
  xattr -dr com.apple.quarantine "$TARGET" >/dev/null 2>&1 || true
  LSREG="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
  "$LSREG" -f "$TARGET/Contents/Resources/Python.app" >/dev/null 2>&1 || true
  "$LSREG" -f "$TARGET" >/dev/null 2>&1 || true
  open "$TARGET"
  sleep 3
  rm -rf "$BACKUP" "$STAGING"
  echo "=== $(date '+%Y-%m-%d %H:%M:%S') auto update success ==="
else
  echo "ditto failed; restoring previous app"
  rm -rf "$TARGET"
  [ -d "$BACKUP" ] && mv "$BACKUP" "$TARGET"
  open "$TARGET"
  exit 1
fi
"""


def prepare_update_staging(
    dmg_path: Path,
    target_app: Path,
    expected_version: Optional[str] = None,
) -> Dict[str, Any]:
    """Mount the DMG, verify it, and copy the new app next to target_app.

    The target app is not touched here. The returned ``staging`` path is an
    already-verified copy inside the same directory (so the helper's ditto is
    fast). On any error the temporary staging copy is removed.
    """
    target_app = Path(target_app)
    dmg_path = Path(dmg_path)
    if target_app.suffix != ".app" or not (target_app / "Contents" / "Info.plist").exists():
        return {"ok": False, "error": f"当前不是从 .app 运行，无法自动安装：{target_app}"}
    if not dmg_path.exists() or dmg_path.stat().st_size < 1024 * 1024:
        return {"ok": False, "error": f"更新安装包不存在或太小：{dmg_path}"}

    staging = target_app.parent / f".{target_app.name}.c2n-update-{os.getpid()}.app"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    mount_dir = Path(tempfile.mkdtemp(prefix="c2n-update-mount-"))
    attached = False
    try:
        attach = subprocess.run(
            ["hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", str(mount_dir), str(dmg_path)],
            capture_output=True, text=True, timeout=120,
        )
        if attach.returncode != 0:
            return {"ok": False, "error": "无法挂载更新 DMG：" + (attach.stderr.strip() or attach.stdout.strip())[-300:]}
        attached = True
        src_app = mount_dir / "Course2Notion.app"
        if not src_app.exists():
            return {"ok": False, "error": "更新 DMG 里没有找到 Course2Notion.app"}
        copied = subprocess.run(
            ["ditto", str(src_app), str(staging)],
            capture_output=True, text=True, timeout=300,
        )
        if copied.returncode != 0:
            return {"ok": False, "error": "复制新版本失败：" + (copied.stderr.strip() or copied.stdout.strip())[-300:]}
        try:
            new_info = plistlib.loads((staging / "Contents" / "Info.plist").read_bytes())
            found_version = str(new_info.get("CFBundleShortVersionString") or "")
        except Exception as exc:
            return {"ok": False, "error": f"无法读取新版本 Info.plist：{exc}"}
        if expected_version and version_tuple(found_version) != version_tuple(expected_version):
            return {"ok": False, "error": f"安装包版本不匹配：期望 {expected_version}，实际 {found_version}"}
        subprocess.run(
            ["xattr", "-dr", "com.apple.quarantine", str(staging)],
            capture_output=True, timeout=60,
        )
        return {"ok": True, "staging": str(staging), "version": found_version}
    except Exception as exc:
        shutil.rmtree(staging, ignore_errors=True)
        return {"ok": False, "error": f"准备自动更新失败：{exc}"}
    finally:
        if attached:
            try:
                subprocess.run(["hdiutil", "detach", str(mount_dir), "-quiet"], capture_output=True, timeout=60)
            except Exception:
                pass
        shutil.rmtree(mount_dir, ignore_errors=True)


def launch_swap_helper(pid: int, target_app: Path, staging: Path) -> Dict[str, Any]:
    """Write the swap-helper script and launch it detached; it waits for pid."""
    cache_dir = Path.home() / "Library" / "Caches" / "course2notion-b1"
    cache_dir.mkdir(parents=True, exist_ok=True)
    script_path = cache_dir / "update_helper.sh"
    log_path = cache_dir / "update.log"
    script_path.write_text(UPDATE_HELPER_SCRIPT, encoding="utf-8")
    os.chmod(script_path, 0o755)
    try:
        subprocess.Popen(
            ["/bin/sh", str(script_path), str(pid), str(target_app), str(staging), str(log_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        return {"ok": True, "script": str(script_path), "log": str(log_path)}
    except Exception as exc:
        return {"ok": False, "error": f"启动自动更新助手失败：{exc}"}
