"""Windows 原生能力：DPI、MCI 播放 mp3、窗口枚举/关闭、按键与文本注入、剪贴板、音量、单实例。

全部走 ctypes，不依赖任何第三方包。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import threading
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)
winmm = ctypes.WinDLL("winmm", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

# ---------------------------------------------------------------- DPI / 单实例


def enable_dpi_awareness() -> bool:
    """让 tkinter 在高分屏上不发虚。"""
    try:
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # PER_MONITOR_AWARE_V2
            return True
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
        return True
    except Exception:
        pass
    try:
        return bool(user32.SetProcessDPIAware())
    except Exception:
        return False


def set_app_user_model_id(app_id: str = "DigiAgent.Desktop") -> bool:
    """给进程一个独立的 AppUserModelID，任务栏才会用窗口自己的图标而不是 pythonw.exe 的图标。"""
    try:
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wt.LPCWSTR]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        return shell32.SetCurrentProcessExplicitAppUserModelID(app_id) == 0
    except Exception:
        return False


def dpi_scale(root=None) -> float:
    """返回 1.0 / 1.25 / 1.5 这类缩放比。"""
    try:
        if root is not None:
            dpi = user32.GetDpiForWindow(wt.HWND(root.winfo_id()))
        else:
            dpi = user32.GetDpiForSystem()
        return max(1.0, float(dpi) / 96.0)
    except Exception:
        return 1.0


def work_area() -> tuple[int, int, int, int]:
    """可用桌面区域（不含任务栏）：x, y, w, h。"""
    r = wt.RECT()
    try:
        if user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):  # SPI_GETWORKAREA
            return r.left, r.top, r.right - r.left, r.bottom - r.top
    except Exception:
        pass
    return 0, 0, 1280, 720


_MUTEX = None


def single_instance(name: str = "XiaoYeDesktopAgent") -> bool:
    """已有实例返回 False。"""
    global _MUTEX
    try:
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
        kernel32.CreateMutexW.restype = wt.HANDLE
        _MUTEX = kernel32.CreateMutexW(None, False, f"Local\\{name}")
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            return False
    except Exception:
        pass
    return True


def find_window_containing(text: str) -> int:
    found = [0]

    def cb(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 2)
            user32.GetWindowTextW(hwnd, buf, n + 2)
            if text in buf.value:
                found[0] = int(hwnd)
                return False
        except Exception:
            pass
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return found[0]


def bring_existing_to_front(title_hint: str = "桌面管家") -> bool:
    hwnd = find_window_containing(title_hint) or user32.FindWindowW(None, title_hint)
    if hwnd:
        user32.ShowWindow(wt.HWND(hwnd), 9)  # SW_RESTORE
        user32.SetForegroundWindow(wt.HWND(hwnd))
        return True
    return False


# ---------------------------------------------------------------- 音频播放（MCI）


_MCI_SEQ = 0


class MciAudio:
    """用 Windows 内建 MCI 播 mp3/wav —— 零依赖，支持打断。

    每次播放用全进程唯一的别名，避免上一次没收干净导致 MCI 289「别名已被占用」。
    """

    def __init__(self) -> None:
        self.alias = "fangfang_voice"
        self._lock = threading.RLock()
        self._open = False

    def _send(self, cmd: str) -> None:
        winmm.mciSendStringW.argtypes = [wt.LPCWSTR, wt.LPWSTR, wt.UINT, wt.HWND]
        winmm.mciSendStringW.restype = wt.UINT
        rc = winmm.mciSendStringW(cmd, None, 0, None)
        if rc:
            buf = ctypes.create_unicode_buffer(260)
            winmm.mciGetErrorStringW(rc, buf, 260)
            raise OSError(f"MCI {rc}: {buf.value} ({cmd})")

    def _close_locked(self) -> None:
        if self._open:
            try:
                self._send(f"close {self.alias}")
            except Exception:
                # 关不掉就清空本进程所有 MCI 会话，否则下次 open 会撞 289
                try:
                    self._send("close all")
                except Exception:
                    pass
            self._open = False

    def play(self, path: str) -> None:
        global _MCI_SEQ
        with self._lock:
            self._close_locked()
            _MCI_SEQ += 1
            self.alias = f"fangfang_voice_{_MCI_SEQ}"
            p = os.path.abspath(path)
            try:
                self._send(f'open "{p}" type mpegvideo alias {self.alias}')
            except OSError as e:
                if "289" not in str(e):
                    raise
                # 名字还是被占：全部清掉再来一次
                self._send("close all")
                self.alias = f"fangfang_voice_r{_MCI_SEQ}"
                self._send(f'open "{p}" type mpegvideo alias {self.alias}')
            self._open = True
            self._send(f"play {self.alias}")

    def stop(self) -> None:
        with self._lock:
            if self._open:
                try:
                    self._send(f"stop {self.alias}")
                except Exception:
                    pass
                self._close_locked()

    def is_playing(self) -> bool:
        with self._lock:
            if not self._open:
                return False
            try:
                buf = ctypes.create_unicode_buffer(64)
                winmm.mciSendStringW.argtypes = [wt.LPCWSTR, wt.LPWSTR, wt.UINT, wt.HWND]
                rc = winmm.mciSendStringW(f"status {self.alias} mode", buf, 64, None)
                return rc == 0 and buf.value.strip() == "playing"
            except Exception:
                return False


# ---------------------------------------------------------------- 窗口


WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
WM_CLOSE = 0x0010
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _proc_name(pid: int) -> str:
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        size = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(h)


def list_windows(include_hidden: bool = False) -> list[dict]:
    out: list[dict] = []

    def cb(hwnd, _lparam):
        try:
            if not include_hidden and not user32.IsWindowVisible(hwnd):
                return True
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if style & WS_EX_TOOLWINDOW:
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 2)
            user32.GetWindowTextW(hwnd, buf, n + 2)
            title = buf.value.strip()
            if not title or title in ("Program Manager", "Windows 输入法"):
                return True
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            out.append(
                {
                    "hwnd": int(hwnd),
                    "title": title,
                    "pid": int(pid.value),
                    "exe": _proc_name(int(pid.value)),
                }
            )
        except Exception:
            pass
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return out


def close_window(hwnd: int) -> bool:
    return bool(user32.PostMessageW(wt.HWND(hwnd), WM_CLOSE, 0, 0))


def minimize_window(hwnd: int) -> bool:
    return bool(user32.ShowWindow(wt.HWND(hwnd), 6))  # SW_MINIMIZE


def show_desktop() -> None:
    """最小化所有窗口（Win+D 等价效果）。"""
    hwnd = user32.FindWindowW("Shell_TrayWnd", None)
    if hwnd:
        user32.PostMessageW(hwnd, 0x0111, 419, 0)  # WM_COMMAND, 419 = 显示桌面


# ---------------------------------------------------------------- 键盘 / 文本


EV_KEYUP = 0x0002
EV_UNICODE = 0x0004
KEYEVENTF_EXTENDEDKEY = 0x0001

VK = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D, "shift": 0x10,
    "ctrl": 0x11, "control": 0x11, "alt": 0x12, "pause": 0x13, "capslock": 0x14,
    "esc": 0x1B, "escape": 0x1B, "space": 0x20, "pageup": 0x21, "pagedown": 0x22,
    "end": 0x23, "home": 0x24, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "printscreen": 0x2C, "insert": 0x2D, "delete": 0x2E, "del": 0x2E,
    "win": 0x5B, "cmd": 0x5B, "apps": 0x5D,
    "num0": 0x60, "num1": 0x61, "num2": 0x62, "num3": 0x63, "num4": 0x64,
    "num5": 0x65, "num6": 0x66, "num7": 0x67, "num8": 0x68, "num9": 0x69,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "volumemute": 0xAD, "volumedown": 0xAE, "volumeup": 0xAF,
    "nexttrack": 0xB0, "prevtrack": 0xB1, "playpause": 0xB3,
}


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


def _key(vk: int, up: bool = False, extended: bool = False) -> None:
    flags = (EV_KEYUP if up else 0) | (KEYEVENTF_EXTENDEDKEY if extended else 0)
    inp = INPUT(type=1, u=_INPUTUNION(ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)))
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def type_text(text: str, interval: float = 0.004) -> None:
    """把文字「打」进当前焦点窗口，支持中文（Unicode 注入）。"""
    for ch in text:
        if ch == "\n":
            _key(VK["enter"]); time.sleep(interval)
            continue
        if ch == "\t":
            _key(VK["tab"]); time.sleep(interval)
            continue
        units = ch.encode("utf-16-le")
        for i in range(0, len(units), 2):
            scan = units[i] | (units[i + 1] << 8)
            down = INPUT(type=1, u=_INPUTUNION(ki=KEYBDINPUT(wVk=0, wScan=scan, dwFlags=EV_UNICODE, time=0, dwExtraInfo=0)))
            up = INPUT(type=1, u=_INPUTUNION(ki=KEYBDINPUT(wVk=0, wScan=scan, dwFlags=EV_UNICODE | EV_KEYUP, time=0, dwExtraInfo=0)))
            user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(INPUT))
            user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(INPUT))
        time.sleep(interval)


def press_hotkey(combo: str) -> None:
    """例：ctrl+s / alt+tab / win+d / f5 / ctrl+shift+esc"""
    parts = [p.strip().lower() for p in combo.replace("-", "+").split("+") if p.strip()]
    if not parts:
        raise ValueError("热键为空")
    mods, key = parts[:-1], parts[-1]
    vk_key = VK.get(key)
    if vk_key is None:
        if len(key) == 1:
            vk_key = ord(key.upper())
        else:
            raise ValueError(f"不认识的按键：{key}")
    ext = vk_key in (0xAD, 0xAE, 0xAF, 0x5B, 0x5D, 0x2C)
    for m in mods:
        if m in VK:
            _key(VK[m], extended=(m == "win"))
    _key(vk_key, extended=ext)
    _key(vk_key, up=True, extended=ext)
    for m in reversed(mods):
        if m in VK:
            _key(VK[m], up=True, extended=(m == "win"))


def volume(level: int | None = None, action: str = "up", steps: int = 2) -> None:
    """level(0-100) 近似设置；每级约 2%。"""
    if action == "mute" or (level is None and action == "mute"):
        _key(VK["volumemute"], extended=True)
        _key(VK["volumemute"], up=True, extended=True)
        return
    if level is not None:
        cur = 50  # 无法读取真实值，用 50 作为起点近似
        target = max(0, min(100, int(level)))
        diff = target - cur
        key = VK["volumeup"] if diff > 0 else VK["volumedown"]
        # 把音量拉到 0 再往上，结果更接近目标值
        for _ in range(55):
            _key(VK["volumedown"], extended=True); _key(VK["volumedown"], up=True, extended=True)
        for _ in range(int(target / 2)):
            _key(VK["volumeup"], extended=True); _key(VK["volumeup"], up=True, extended=True)
        return
    key = VK["volumeup"] if action == "up" else VK["volumedown"]
    for _ in range(max(1, steps)):
        _key(key, extended=True); _key(key, up=True, extended=True)


# ---------------------------------------------------------------- 剪贴板

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

# 64 位下句柄必须显式声明为指针，否则默认 int 会被截断
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
user32.GetClipboardData.restype = ctypes.c_void_p
user32.GetClipboardData.argtypes = [wt.UINT]
user32.SetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [wt.UINT, ctypes.c_void_p]
user32.OpenClipboard.argtypes = [wt.HWND]
user32.EmptyClipboard.argtypes = []
user32.CloseClipboard.argtypes = []


def clipboard_get() -> str:
    if not user32.OpenClipboard(None):
        return ""
    try:
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return ""
        ptr = kernel32.GlobalLock(h)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(h)
    finally:
        user32.CloseClipboard()


def clipboard_set(text: str) -> bool:
    data = text + "\0"
    size = len(data.encode("utf-16-le"))
    if not user32.OpenClipboard(None):
        return False
    try:
        user32.EmptyClipboard()
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, size)
        if not h:
            return False
        ptr = kernel32.GlobalLock(h)
        ctypes.memmove(ptr, data.encode("utf-16-le"), size)
        kernel32.GlobalUnlock(h)
        return bool(user32.SetClipboardData(CF_UNICODETEXT, h))
    finally:
        user32.CloseClipboard()


def lock_screen() -> bool:
    return bool(user32.LockWorkStation())


def active_window_title() -> str:
    hwnd = user32.GetForegroundWindow()
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 2)
    user32.GetWindowTextW(hwnd, buf, n + 2)
    return buf.value


# ---------------------------------------------------------------- 进程

TH32CS_SNAPPROCESS = 0x00000002


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


def process_names() -> set[str]:
    """当前所有进程的 exe 名（小写）。"""
    out: set[str] = set()
    try:
        kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel32.Process32FirstW.restype = wt.BOOL
        kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel32.Process32NextW.restype = wt.BOOL
        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            return out
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    name = entry.szExeFile
                    if name:
                        out.add(name.lower())
                    if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                        break
        finally:
            kernel32.CloseHandle(snap)
    except Exception:
        pass
    return out

