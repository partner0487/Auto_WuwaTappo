"""連點器：讓桌寵的「累計點擊」一直增加，但不會點到桌面或任何視窗。

原理：
- 桌寵用 Raw Input 計算整台電腦的滑鼠點擊（不是點在桌寵身上的 click）。
- 用 SendInput 送出帶標記（dwExtraInfo = TAG）的左鍵點擊：Raw Input 會收到 → 桌寵計數。
- 同時裝一個低階滑鼠 hook（WH_MOUSE_LL），攔下帶標記的事件 → 不會送到游標下的視窗。
  使用者自己的滑鼠操作沒有標記，照常放行。

安全措施（hook 失效時點擊會真的點到桌面，所以每一下都先確認）：
- 每一下點擊前先送一個帶標記的「中鍵放開」探測，確認 hook 有攔到才送左鍵；
  左鍵按下也要確認被攔到才送放開。hook 失效時最多漏出一個事件，並立即停止連點。
- 只在需要時才裝 hook（連點中），暫停或關閉時移除，不影響平常的滑鼠。
- 全螢幕程式（遊戲）在前景時暫停：遊戲常直接讀 Raw Input，會收到這些點擊。
- 使用者按住左鍵（拖曳中）時跳過；領寶箱用滑鼠點擊時暫停。
- 定期用 OCR 讀桌寵的計數，發現沒有跟著增加（桌寵改用其他計數方式）就自動停止。
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import threading
import time

import cv2
import win32gui
import win32process

import auto_tappo as core

TAG = 0x7A990001          # 標記自己送出的滑鼠事件
VK_F6 = 0x75
VK_LBUTTON = 0x01
HOTKEY_ID = 0x7A99
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
WM_SET_HOOK = 0x8000 + 0x7A  # WM_APP + n：在 hook 執行緒裡裝／移除 hook
WH_MOUSE_LL = 14
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_MIDDLEUP = 0x0040

SPEEDS = (1, 2, 3, 5, 8, 10, 15, 20, 30, 50)  # 每秒幾下，視窗用 − / ＋ 切換
DEFAULT_CPS = 10
SETTINGS_FILE = os.path.join(core.ROOT, "settings.json")
VERIFY_EVERY = 30.0       # 每連點幾秒用 OCR 確認一次桌寵計數
CONFIRM_TIMEOUT = 0.2     # 等 hook 確認攔到事件的時間

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wt.POINT), ("mouseData", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("_pad", ctypes.c_byte * 32)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _U)]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
user32.SetWindowsHookExW.restype = wt.HHOOK
user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
kernel32.GetModuleHandleW.restype = wt.HMODULE


def _send(flags):
    inp = INPUT(type=0)
    inp.mi.dwFlags = flags
    inp.mi.dwExtraInfo = TAG
    return user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)) == 1


def read_counter(hwnd):
    """用 OCR 讀桌寵的累計點擊數（名牌位置的長條框裡只有數字的那個）。讀不到回 None。"""
    frame, _, _ = core.grab(hwnd)
    scale = core.window_dpi(hwnd) / 96
    mask = cv2.inRange(cv2.cvtColor(frame, cv2.COLOR_BGR2HSV),
                       core.BUBBLE_HSV_LO, core.BUBBLE_HSV_HI)
    n, _, stats, _ = cv2.connectedComponentsWithStats(mask)
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if not (10 * scale <= h <= 60 * scale and w / h >= 2.5 and area >= 0.4 * w * h):
            continue
        pad = max(3, round(3 * scale))  # 不留邊時 OCR 會把框線讀成字
        crop = frame[max(y - pad, 0):y + h + pad, max(x - pad, 0):x + w + pad]
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        for target in (60, 80):
            f = target / h
            big = cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
            big = cv2.copyMakeBorder(big, 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=255)
            text = re.sub(r"[\s,.]", "", core.ocr_text(big))
            if re.fullmatch(r"\d{1,12}", text):
                return int(text)
    return None


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(**kw):
    data = load_settings()
    data.update(kw)
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError as e:
        core.log(f"設定無法儲存：{e}")


class Clicker:
    def __init__(self):
        cps = load_settings().get("click_cps", DEFAULT_CPS)
        self.cps = cps if cps in SPEEDS else DEFAULT_CPS
        self.enabled = False
        self.status = "已關閉"
        self.sent = 0               # 本次啟動送出的點擊數
        self.counter = None         # 最近一次讀到的桌寵計數
        self.on_change = None       # 開關或狀態改變時呼叫（系統匣更新選單）
        self.hotkey_ok = False
        self._hook = None
        self._proc = HOOKPROC(self._hook_proc)  # 保留參照，避免被回收
        self._seen = 0
        self._seen_evt = threading.Event()
        self._hook_done = threading.Event()
        self._wake = threading.Event()
        self._tid = None
        ready = threading.Event()
        threading.Thread(target=self._msg_loop, args=(ready,), daemon=True).start()
        ready.wait(3)
        threading.Thread(target=self._click_loop, daemon=True).start()

    # ---- 開關與設定（任何執行緒都可呼叫） ----
    def set_enabled(self, on, reason=""):
        if on == self.enabled:
            return
        self.enabled = on
        self.status = "準備中…" if on else (f"已停止：{reason}" if reason else "已關閉")
        core.log(f"連點已開啟（每秒 {self.cps} 下）" if on
                 else f"連點已停止：{reason}" if reason else "連點已關閉")
        self._wake.set()
        self._changed()

    def toggle(self, *_):
        self.set_enabled(not self.enabled)

    def set_cps(self, cps):
        if cps in SPEEDS and cps != self.cps:
            self.cps = cps
            save_settings(click_cps=cps)
            self._wake.set()

    def step_cps(self, d):
        i = SPEEDS.index(self.cps) if self.cps in SPEEDS else SPEEDS.index(DEFAULT_CPS)
        self.set_cps(SPEEDS[max(0, min(len(SPEEDS) - 1, i + d))])

    def _changed(self):
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass

    def _set_status(self, text):
        if text != self.status:
            self.status = text
            self._changed()

    # ---- hook 執行緒：F6 快捷鍵與滑鼠 hook ----
    def _hook_proc(self, code, wparam, lparam):
        if code == 0:
            info = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
            if info.dwExtraInfo == TAG:  # 自己送的：攔下，不送到任何視窗
                self._seen += 1
                self._seen_evt.set()
                return 1
        return user32.CallNextHookEx(None, code, wparam, lparam)

    def _msg_loop(self, ready):
        self._tid = kernel32.GetCurrentThreadId()
        self.hotkey_ok = bool(user32.RegisterHotKey(None, HOTKEY_ID, MOD_NOREPEAT, VK_F6))
        if not self.hotkey_ok:
            core.log("F6 快捷鍵無法使用（可能被其他程式占用），請用視窗或系統匣開關連點")
        ready.set()
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                self.toggle()
            elif msg.message == WM_SET_HOOK:
                if msg.wParam and self._hook is None:
                    h = user32.SetWindowsHookExW(WH_MOUSE_LL, self._proc,
                                                 kernel32.GetModuleHandleW(None), 0)
                    self._hook = h or None
                elif not msg.wParam and self._hook is not None:
                    user32.UnhookWindowsHookEx(self._hook)
                    self._hook = None
                self._hook_done.set()
        if self._hook is not None:
            user32.UnhookWindowsHookEx(self._hook)
            self._hook = None
        if self.hotkey_ok:
            user32.UnregisterHotKey(None, HOTKEY_ID)

    def _want_hook(self, on):
        if (self._hook is not None) == on:
            return True
        self._hook_done.clear()
        user32.PostThreadMessageW(self._tid, WM_SET_HOOK, int(on), 0)
        self._hook_done.wait(2)
        return (self._hook is not None) == on

    # ---- 點擊 ----
    def _send_confirmed(self, flags):
        """送出帶標記的事件，並等 hook 確認攔到。"""
        before = self._seen
        self._seen_evt.clear()
        if not _send(flags):
            return False
        end = time.perf_counter() + CONFIRM_TIMEOUT
        while self._seen == before:
            left = end - time.perf_counter()
            if left <= 0:
                return False
            self._seen_evt.wait(left)
            self._seen_evt.clear()
        return True

    def _click_once(self):
        """回傳 True 成功；False 表示 hook 沒攔到（已盡量補救）。"""
        if not self._send_confirmed(MOUSEEVENTF_MIDDLEUP):  # 探測：漏出去也無害
            return False
        if not self._send_confirmed(MOUSEEVENTF_LEFTDOWN):
            _send(MOUSEEVENTF_LEFTUP)  # 按下已漏出，至少把按鍵放開
            return False
        if not self._send_confirmed(MOUSEEVENTF_LEFTUP):
            return False
        self.sent += 1
        return True

    def _pause_reason(self, hwnd):
        if not hwnd:
            return "找不到桌寵"
        busy = core.fullscreen_app(win32process.GetWindowThreadProcessId(hwnd)[1])
        if busy:
            return f"全螢幕程式使用中：{busy[:20]}"
        return None

    def _click_loop(self):
        hwnd, next_find = None, 0.0
        verify_at, base, base_sent, strikes = 0.0, None, 0, 0
        next_t = time.perf_counter()
        while not core.stop_event.is_set():
            if not self.enabled:
                self._want_hook(False)
                base, strikes = None, 0
                self._wake.wait(1)
                self._wake.clear()
                next_t = time.perf_counter()
                continue
            try:
                if not (hwnd and win32gui.IsWindow(hwnd)) and time.time() >= next_find:
                    hwnd, next_find = core.find_pet_window(), time.time() + 5
                reason = self._pause_reason(hwnd)
                if reason:
                    self._want_hook(False)
                    self._set_status(f"暫停：{reason}")
                    base = None  # 暫停期間不比對計數
                    self._wake.wait(1)
                    self._wake.clear()
                    next_t = time.perf_counter()
                    continue

                # 定期確認桌寵真的有在計數
                now = time.time()
                if now >= verify_at:
                    verify_at = now + VERIFY_EVERY
                    value = read_counter(hwnd)
                    if value is not None:
                        self.counter = value
                        if base is not None and self.sent - base_sent >= 20 and value >= base:
                            expected = self.sent - base_sent
                            strikes = strikes + 1 if value - base < expected * 0.5 else 0
                            if strikes >= 2:
                                self.set_enabled(False, "桌寵的計數沒有增加")
                                continue
                        base, base_sent = value, self.sent

                if not self._want_hook(True):
                    self.set_enabled(False, "無法安裝滑鼠攔截")
                    continue
                self._set_status("連點中")

                wait = next_t - time.perf_counter()
                if wait > 0:
                    time.sleep(wait)
                next_t = max(next_t + 1 / self.cps, time.perf_counter() - 1 / self.cps)
                if not self.enabled:
                    continue
                if user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000:
                    continue  # 使用者正按著左鍵（拖曳中）
                if not core.mouse_lock.acquire(blocking=False):
                    continue  # 正在用滑鼠點寶箱
                try:
                    ok = self._click_once()
                finally:
                    core.mouse_lock.release()
                if not ok:
                    # hook 可能被 Windows 移除（回應太慢），重裝後用探測確認，不行就停止
                    self._want_hook(False)
                    if not (self._want_hook(True)
                            and self._send_confirmed(MOUSEEVENTF_MIDDLEUP)):
                        self.set_enabled(False, "滑鼠攔截失效，為了不點到桌面已停止")
            except Exception as e:
                core.log(f"連點錯誤：{e!r}")
                hwnd = None
                time.sleep(1)
        self._want_hook(False)
        if self._tid:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
