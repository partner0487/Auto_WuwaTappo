"""一鍵更新：從 GitHub Release 下載新版 exe、驗證 SHA256、換掉自己並啟動新版。

執行中的 exe 不能覆寫，但可以改名，所以：
    下載到 X.exe.new → 驗證 → X.exe 改名為 X.exe.old → X.exe.new 改名為 X.exe → 啟動新版
新版啟動時會照常通知舊版結束（take_over），並在啟動後刪掉 X.exe.old。
任何一步失敗都會盡量還原成原本的檔案，舊版繼續執行。只有打包版（exe）能自我更新。
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request

import auto_tappo as core

REPO = "partner0487/Auto_WuwaTappo"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
ASSET_NAME = "AutoWuwaTappo.exe"
UA = "AutoWuwaTappo-updater"


def exe_path():
    return sys.executable


def can_self_update():
    return core.FROZEN


def _ver(tag):
    try:
        return tuple(int(p) for p in tag.lstrip("vV").split("."))
    except ValueError:
        return ()


def is_newer(tag):
    return _ver(tag) > _ver(core.VERSION)


def latest_release(api=API):
    """回傳 dict：tag、page（網頁）、asset（下載網址，可能 None）、size、sha256（可能 None）。"""
    req = urllib.request.Request(api, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.load(r)
    info = {"tag": data.get("tag_name", ""),
            "page": data.get("html_url", f"https://github.com/{REPO}/releases"),
            "asset": None, "size": None, "sha256": None}
    for a in data.get("assets", []):
        if a.get("name") == ASSET_NAME:
            info["asset"], info["size"] = a.get("browser_download_url"), a.get("size")
            digest = a.get("digest") or ""
            if digest.startswith("sha256:"):
                info["sha256"] = digest[7:].lower()
    if not info["sha256"]:  # 舊的 Release 沒有 digest：改讀說明裡的「SHA256: `...`」
        m = re.search(r"SHA256:\s*`?([0-9A-Fa-f]{64})", data.get("body") or "")
        if m:
            info["sha256"] = m.group(1).lower()
    return info


def download(info, dest, progress=None):
    """下載到 dest 並驗證大小與 SHA256；失敗丟例外（不留下半個檔案）。"""
    if not info.get("asset") or not info.get("sha256"):
        raise RuntimeError("這個版本沒有可驗證的下載檔")
    part = dest + ".part"
    h = hashlib.sha256()
    got = 0
    req = urllib.request.Request(info["asset"], headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as r, open(part, "wb") as f:
            total = info.get("size") or int(r.headers.get("Content-Length") or 0)
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                got += len(chunk)
                if progress and total:
                    progress(min(got / total, 1.0))
        if info.get("size") and got != info["size"]:
            raise RuntimeError(f"檔案大小不符（{got} / {info['size']}）")
        if h.hexdigest() != info["sha256"]:
            raise RuntimeError("SHA256 不符，檔案可能損壞")
        os.replace(part, dest)
    finally:
        if os.path.exists(part):
            try:
                os.remove(part)
            except OSError:
                pass


def install_and_launch(new_file, exe=None):
    """把 new_file 換成正式的 exe 並啟動。成功回傳新程序；失敗會還原並丟例外。"""
    exe = exe or exe_path()
    old = exe + ".old"
    if os.path.exists(old):
        os.remove(old)  # 上次更新留下的（理論上新版啟動時已刪）
    os.replace(exe, old)  # 執行中的 exe 可以改名，不能覆寫
    try:
        os.replace(new_file, exe)
    except Exception:
        os.replace(old, exe)
        raise
    # 單檔 exe 會把解壓資料夾（_MEIxxxx）記在環境變數裡；不清掉的話新版會以為自己是子程序，
    # 沿用舊版的資料夾，而舊版結束時會把它刪掉 → 新版壞掉、舊版跳「Failed to remove temporary directory」
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("_PYI_", "_MEIPASS"))}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    try:
        return subprocess.Popen([exe], cwd=os.path.dirname(exe), env=env, close_fds=True)
    except Exception:
        # 新版啟動不了（例如被防毒擋）：換回舊版
        try:
            os.replace(exe, new_file)
        finally:
            os.replace(old, exe)
        raise


def cleanup_old(exe=None, wait=600):
    """背景刪除上次更新留下的 .old（舊版可能還在結束中，所以重試一陣子）。"""
    old = (exe or exe_path()) + ".old"
    if not os.path.exists(old):
        return

    def run():
        end = time.time() + wait
        while time.time() < end:
            try:
                os.remove(old)
                core.log("已刪除舊版檔案")
                return
            except FileNotFoundError:
                return
            except OSError:
                time.sleep(2)
    threading.Thread(target=run, daemon=True).start()
