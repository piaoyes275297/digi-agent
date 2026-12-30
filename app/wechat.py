"""微信文件传输助手桥：用 Windows UI Automation（UIA）读/发消息，轮询唤醒词指令。

工作方式：
1. 后台线程每隔约 2 秒用 UIA 读一次电脑端微信「文件传输助手」里当前可见的消息；
2. 发现新消息里含唤醒词（默认 = 名字重复两遍，如「小信小信」），把唤醒词后面的内容当指令交给主程序执行；
3. 执行结果（超长自动分段）通过 UIA 写回文件传输助手的输入框并发送；本轮生成的
   Word / Excel / PPT / PDF / 压缩包等结果文件，也会走「发送文件」自动发回文件传输助手
   （模型在微信里被要求「把某文件发给我」时用 wechat_send_file 工具发文件）。

只做界面层的读与发送：不读微信数据库、不注入代码、不修改微信文件。
为打开微信 4.x 的控件树，会向运行中的 Weixin.dll 热写 1 个无障碍门控字节
（`wechat.hot_gate` 可关，见下面「控件树与无障碍门控」）。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import gc
import hashlib
import json
import logging
import os
import queue
import re
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import winapi

log = logging.getLogger("wechat")

TARGET = "文件传输助手"
WX_EXES = ("weixin.exe", "wechat.exe")
# 会当作「结果文件」发回微信的扩展名：Word / Excel / PPT / PDF / 压缩包 / CSV
WX_SEND_EXT = {".docx", ".doc", ".wps", ".xlsx", ".xls", ".et", ".pptx", ".ppt", ".dps",
               ".pdf", ".zip", ".rar", ".7z", ".tar", ".gz", ".csv"}
# 摄像头抓拍的照片（产出卡片 kind=camera）也要当作结果文件发回微信
CAMERA_SHOT_EXT = {".jpg", ".jpeg", ".png", ".bmp"}

C_TEXT = 50020
C_EDIT = 50004
C_DOC = 50030
C_BUTTON = 50000
C_LISTITEM = 50007
C_DATAITEM = 50029
C_TREEITEM = 50024

_OPS = threading.RLock()          # 所有 UIA 操作串行，避免两个线程同时抓微信界面
_MOD = None
_MOD_LOCK = threading.Lock()

# ---------------------------------------------------------------- 控件树与无障碍门控
# 微信 4.x（Qt 自绘）默认不向 UI Automation 暴露控件树：窗口里只有 1 个空壳节点
# （MMUIRenderSubWindowHW），没有输入框、会话列表和消息文本，UIA 读到的是「空壳树」。
# 实测（微信 4.2.1.57）真正决定控件树开不开的是 Weixin.dll 数据段里的 1 字节
# 「Qt 无障碍门控」（QAccessible 响应 WM_GETOBJECT 前先看它：0=空壳，1=立刻物化整棵
# mmui:: 控件树；每次微信重启都会归零）。检测到空壳树时直接对运行中的微信进程把这
# 1 个字节热写成 1（不注入代码/不挂钩子），当场生效、不用重启微信——见下面
# hot_activate_gate()。
#
# 兜底：微信只在启动那一刻看当前用户的「讲述人运行标记」
#     HKCU\Software\Microsoft\Narrator\NoRoam\RunningState  (REG_DWORD)
# 是否为 1。热激活没成功时，把这个标记写成 1（只动当前用户，不用管理员），请用户把
# 微信完全退出再重新打开一次。

_NARRATOR_KEY = r"Software\Microsoft\Narrator\NoRoam"
_NARRATOR_VAL = "RunningState"
_MARKER_LOCK = threading.RLock()


def marker_get() -> int | None:
    """读当前用户的「讲述人运行标记」；读不到返回 None。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _NARRATOR_KEY) as k:
            v, _t = winreg.QueryValueEx(k, _NARRATOR_VAL)
            return int(v)
    except Exception:
        return None


def marker_set(value: int = 1) -> bool:
    """写当前用户的「讲述人运行标记」（HKCU，无需管理员）。成功返回 True。"""
    try:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _NARRATOR_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, _NARRATOR_VAL, 0, winreg.REG_DWORD, int(value))
        return True
    except Exception:
        log.warning("写讲述人运行标记失败", exc_info=True)
        return False


def ensure_marker(cfg=None) -> bool:
    """发现空壳树时调用：标记不是 1 就写成 1。返回 True 表示这次刚写过（要重启微信才生效）。"""
    if marker_get() == 1:
        return False
    try:
        if cfg is not None and not bool(cfg.get("wechat.auto_marker", True)):
            return False
    except Exception:
        pass
    with _MARKER_LOCK:
        if marker_get() == 1:
            return False
        ok = marker_set(1)
        if ok:
            log.info("已写入讲述人运行标记 RunningState=1（需把微信完全退出再重开一次才生效）")
        return ok


# ---------------------------------------------------------------- Qt 无障碍门控字节（热激活）
# 在 Weixin.dll 里定位门控字节：找引用 qt.accessibility.core 的代码岛，匹配
# `test rcx,rcx ; jz ... ; cmp byte ptr [rip+disp32], 0 ; jz ...` 形状，目标地址 =
# CMP 指令 RVA + 7 + disp32，且必须落在可写段。特征来自 wechatauto-replica 的
# accessibility.py（同一套 Qt gate，微信 4.1.x/4.2.x 通用）。扫描一次约 1 秒，
# 结果按 DLL 身份（版本目录 + 大小 + mtime）缓存到 data/wechat_gate.json。

_GATE_LOCK = threading.RLock()
_GATE_FAILED_AT: dict[str, float] = {}      # 进程 key -> 上次热激活失败时间（冷却用）
_GATE_RETRY_SEC = 30.0
_PROCESS_VM_OPERATION = 0x0008
_PROCESS_VM_READ = 0x0010
_PROCESS_VM_WRITE = 0x0020
_PROCESS_QUERY_INFORMATION = 0x0400
_TH32CS_SNAPMODULE = 0x00000008
_TH32CS_SNAPMODULE32 = 0x00000010
_MEM_EXECUTE = 0x20000000
_MEM_WRITE = 0x80000000
_GATE_CORE_STRING = b"qt.accessibility.core"
_GATE_PATTERN = re.compile(
    rb"\x48\x85\xc9\x0f\x84....\x80\x3d(?P<disp>.{4})\x00\x0f\x84", re.DOTALL)


def _gate_cache_path():
    from pathlib import Path
    return Path(__file__).resolve().parent.parent / "data" / "wechat_gate.json"


def _gate_cache_read() -> dict:
    try:
        with open(_gate_cache_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _gate_cache_put(identity: str, **fields) -> None:
    try:
        with _GATE_LOCK:
            d = _gate_cache_read()
            ent = d.get(identity) if isinstance(d.get(identity), dict) else {}
            ent.update(fields)
            d[identity] = ent
            p = _gate_cache_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False, sort_keys=True), encoding="utf-8")
            os.replace(tmp, p)
    except Exception:  # noqa: BLE001
        log.debug("gate 缓存写盘失败（不影响功能）", exc_info=True)


def _pe_sections(data: bytes) -> list[dict]:
    try:
        pe = struct.unpack_from("<I", data, 0x3C)[0]
        if data[pe:pe + 4] != b"PE\0\0":
            return []
        n = struct.unpack_from("<H", data, pe + 6)[0]
        opt = struct.unpack_from("<H", data, pe + 20)[0]
        so = pe + 24 + opt
        out = []
        for i in range(n):
            o = so + i * 40
            name = data[o:o + 8].split(b"\0", 1)[0].decode("ascii", "ignore")
            vsize, va, rsize, rptr = struct.unpack_from("<IIII", data, o + 8)
            chars = struct.unpack_from("<I", data, o + 36)[0]
            out.append({"name": name, "rva": va, "vsize": vsize, "raw": rptr,
                        "rsize": rsize, "chars": chars})
        return out
    except Exception:  # noqa: BLE001
        return []


def _gate_rip_xrefs(data: bytes, secs: list[dict], target_rva: int) -> list[int]:
    """可执行段里以 RIP 相对寻址 LEA 引用 target_rva 的指令 RVA（有 numpy 走向量化）。"""
    try:
        import numpy as np
    except Exception:  # noqa: BLE001
        return []
    a = np.frombuffer(data, dtype=np.uint8)
    n = a.size
    if n < 16:
        return []
    p8d = np.flatnonzero(a == 0x8D)
    p8d = p8d[(p8d >= 1) & (p8d <= n - 7)]
    if p8d.size == 0:
        return []
    modrm = np.zeros(256, dtype=bool)
    modrm[[0x05, 0x0D, 0x15, 0x1D, 0x25, 0x2D, 0x35, 0x3D]] = True
    p8d = p8d[modrm[a[p8d + 1]]]
    if p8d.size == 0:
        return []
    rex = (a[p8d - 1] >= 0x40) & (a[p8d - 1] <= 0x4F)
    b = a[p8d[:, None] + np.arange(2, 6)].astype(np.int64)
    disp = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16) | (b[:, 3] << 24)
    disp -= (disp >= 0x80000000) << 32
    total = p8d + disp
    out: list[int] = []
    for s in secs:
        if not (s["chars"] & _MEM_EXECUTE):
            continue
        start, end = s["raw"], min(len(data), s["raw"] + s["rsize"])
        if end - start < 8:
            continue
        k = target_rva - s["rva"] + start - 6
        hit = total == k
        plain = hit & (p8d >= start) & (p8d <= end - 8)
        out += (s["rva"] + p8d[plain] - start).tolist()
        wrex = hit & rex & (p8d >= start + 1) & (p8d <= end - 7)
        out += (s["rva"] + p8d[wrex] - start - 1).tolist()
    return out


def _gate_scan(dll_path: str) -> list[int]:
    """扫描 Weixin.dll，按可信度返回无障碍门控字节的 RVA 候选（空 = 找不到）。"""
    try:
        with open(dll_path, "rb") as f:
            data = f.read()
    except OSError:
        return []
    secs = _pe_sections(data)
    if not secs:
        return []

    def off2rva(off: int):
        for s in secs:
            if s["raw"] <= off < s["raw"] + s["rsize"]:
                return s["rva"] + off - s["raw"]
        return None

    def sec_of(rva: int):
        for s in secs:
            if s["rva"] <= rva < s["rva"] + max(s["vsize"], s["rsize"]):
                return s
        return None

    core_off = data.find(_GATE_CORE_STRING)
    xrefs: list[int] = []
    if core_off >= 0:
        cr = off2rva(core_off)
        if cr is not None:
            xrefs = _gate_rip_xrefs(data, secs, cr)
    cands: list[tuple[int, int]] = []
    for m in _GATE_PATTERN.finditer(data):
        mr = off2rva(m.start())
        dr = off2rva(m.start("disp"))
        if mr is None or dr is None:
            continue
        s = sec_of(mr)
        if not s or not (s["chars"] & _MEM_EXECUTE):
            continue
        cmp_rva = dr - 2
        disp = struct.unpack("<i", m.group("disp"))[0]
        tgt = cmp_rva + 7 + disp
        ts = sec_of(tgt)
        if not ts or not (ts["chars"] & _MEM_WRITE):
            continue
        dist = min(abs(mr - x) for x in xrefs) if xrefs else 0x7FFFFFFF
        cands.append((dist, tgt))
    if not cands:
        return []
    cands.sort()
    near = [t for d, t in cands if d <= 0x20000]
    return list(dict.fromkeys(near or [t for _d, t in cands]))


class _MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_ulong), ("th32ModuleID", ctypes.c_ulong),
        ("th32ProcessID", ctypes.c_ulong), ("GlblcntUsage", ctypes.c_ulong),
        ("ProccntUsage", ctypes.c_ulong), ("modBaseAddr", ctypes.POINTER(ctypes.c_ubyte)),
        ("modBaseSize", ctypes.c_ulong), ("hModule", ctypes.c_void_p),
        ("szModule", ctypes.c_wchar * 256), ("szExePath", ctypes.c_wchar * 260),
    ]


def _k32():
    k = ctypes.windll.kernel32
    k.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k.OpenProcess.restype = wt.HANDLE
    k.CloseHandle.argtypes = [wt.HANDLE]
    k.CloseHandle.restype = wt.BOOL
    k.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                    ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    k.ReadProcessMemory.restype = wt.BOOL
    k.WriteProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                     ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    k.WriteProcessMemory.restype = wt.BOOL
    k.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    k.CreateToolhelp32Snapshot.restype = wt.HANDLE
    k.Module32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(_MODULEENTRY32W)]
    k.Module32FirstW.restype = wt.BOOL
    k.Module32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_MODULEENTRY32W)]
    k.Module32NextW.restype = wt.BOOL
    return k


def _pid_of_window(hwnd: int) -> int:
    pid = wt.DWORD(0)
    try:
        ctypes.windll.user32.GetWindowThreadProcessId(wt.HWND(int(hwnd)), ctypes.byref(pid))
        return int(pid.value or 0)
    except Exception:  # noqa: BLE001
        return 0


def _weixin_dll_module(pid: int):
    """枚举进程模块，返回 (Weixin.dll 基址, 路径)；找不到返回 None。"""
    k = _k32()
    snap = k.CreateToolhelp32Snapshot(_TH32CS_SNAPMODULE | _TH32CS_SNAPMODULE32, int(pid))
    if not snap or snap == ctypes.c_void_p(-1).value:
        return None
    try:
        ent = _MODULEENTRY32W()
        ent.dwSize = ctypes.sizeof(ent)
        if not k.Module32FirstW(snap, ctypes.byref(ent)):
            return None
        while True:
            if (ent.szModule or "").lower() == "weixin.dll":
                base = ctypes.cast(ent.modBaseAddr, ctypes.c_void_p).value or 0
                return int(base), ent.szExePath or ""
            if not k.Module32NextW(snap, ctypes.byref(ent)):
                break
    finally:
        k.CloseHandle(snap)
    return None


def _read_proc_byte(h, addr: int):
    buf = (ctypes.c_ubyte * 1)()
    n = ctypes.c_size_t(0)
    ok = _k32().ReadProcessMemory(h, ctypes.c_void_p(int(addr)), buf, 1, ctypes.byref(n))
    return int(buf[0]) if ok and n.value == 1 else None


def _write_proc_byte(h, addr: int, value: int) -> bool:
    buf = (ctypes.c_ubyte * 1)(int(value) & 0xFF)
    n = ctypes.c_size_t(0)
    ok = _k32().WriteProcessMemory(h, ctypes.c_void_p(int(addr)), buf, 1, ctypes.byref(n))
    return bool(ok and n.value == 1)


def _mmui_present(hwnd: int, timeout: float = 1.0) -> bool:
    """控件树是否已物化（出现 mmui:: 节点且不再是空壳树）。"""
    deadline = time.time() + max(0.1, float(timeout))
    while True:
        try:
            nodes = _call(_collect_all, int(hwnd))
            if any((n.cls or "").startswith("mmui::") for n in nodes) and not _is_shell_tree(nodes):
                return True
        except Exception:  # noqa: BLE001
            log.debug("检查 mmui 控件树失败", exc_info=True)
        if time.time() >= deadline:
            return False
        time.sleep(0.2)


def _gate_identity(dll_path: str) -> str:
    try:
        st = os.stat(dll_path)
        return f"{os.path.basename(os.path.dirname(dll_path))}|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        return dll_path


def hot_activate_gate(cfg=None, hwnd=None, force: bool = False) -> bool:
    """把运行中微信的 Weixin.dll 无障碍门控字节热写为 1，让控件树立刻物化。

    返回 True = 控件树已经物化（本次写入成功或字节本来就是 1）。
    只改 1 个字节的运行时标志位，不注入代码、不挂钩子；失败会把字节写回原值。
    `wechat.hot_gate=False` 时不做（`force=True` 的 --fix 除外）。
    """
    if not force:
        try:
            if cfg is not None and not bool(cfg.get("wechat.hot_gate", True)):
                return False
        except Exception:  # noqa: BLE001
            pass
    if not hwnd:
        try:
            wins = _all_wechat_windows()
        except Exception:  # noqa: BLE001
            wins = []
        pick = [w for w in wins if w.get("visible")] or wins
        if not pick:
            return False
        hwnd = int(max(pick, key=lambda w: (w["rect"][2] - w["rect"][0]) * (w["rect"][3] - w["rect"][1]))["hwnd"])
    hwnd = int(hwnd)
    pid = _pid_of_window(hwnd)
    if not pid:
        return False
    pkey = str(pid)
    if not force and time.time() - _GATE_FAILED_AT.get(pkey, 0.0) < _GATE_RETRY_SEC:
        return False
    mod = _weixin_dll_module(pid)
    if not mod:
        log.info("热激活控件树：找不到 Weixin.dll 模块（PID %s）", pid)
        _GATE_FAILED_AT[pkey] = time.time()
        return False
    base, dll_path = mod
    identity = _gate_identity(dll_path)
    with _GATE_LOCK:
        ent = _gate_cache_read().get(identity, {})
        if not isinstance(ent, dict):
            ent = {}
        cands: list[int] = []
        if isinstance(ent.get("verified"), int):
            cands.append(int(ent["verified"]))
        for c in ent.get("candidates") or []:
            if isinstance(c, int) and c not in cands:
                cands.append(int(c))
        if not cands:
            cands = _gate_scan(dll_path)
            if cands:
                _gate_cache_put(identity, candidates=cands)
    if not cands:
        log.info("热激活控件树：Weixin.dll 里找不到无障碍门控字节（%s）", os.path.basename(os.path.dirname(dll_path)))
        _GATE_FAILED_AT[pkey] = time.time()
        return False
    k = _k32()
    h = k.OpenProcess(_PROCESS_QUERY_INFORMATION | _PROCESS_VM_READ | _PROCESS_VM_WRITE | _PROCESS_VM_OPERATION,
                      False, pid)
    if not h:
        log.info("热激活控件树：OpenProcess 失败（PID %s，err=%s）", pid, ctypes.get_last_error())
        _GATE_FAILED_AT[pkey] = time.time()
        return False
    try:
        for rva in cands[:4]:
            addr = int(base) + int(rva)
            cur = _read_proc_byte(h, addr)
            if cur is None:
                continue
            if cur == 1:
                if _mmui_present(hwnd, 0.5):
                    _GATE_FAILED_AT.pop(pkey, None)
                    return True
                continue
            if not _write_proc_byte(h, addr, 1):
                continue
            log.info("热激活控件树：微信 PID=%s Weixin.dll+0x%x %s → 1", pid, rva, cur)
            if _mmui_present(hwnd, 1.0):
                _gate_cache_put(identity, verified=int(rva))
                _GATE_FAILED_AT.pop(pkey, None)
                log.info("控件树已物化（门控字节 Weixin.dll+0x%x）", rva)
                return True
            # 候选不对：写回原值，再试下一个
            _write_proc_byte(h, addr, cur)
        _GATE_FAILED_AT[pkey] = time.time()
        return False
    finally:
        k.CloseHandle(h)


def _gate_status(hwnd: int) -> str:
    """探针用：显示该窗口进程的门控字节当前值（只读）。"""
    pid = _pid_of_window(hwnd)
    if not pid:
        return "取不到微信进程号"
    mod = _weixin_dll_module(pid)
    if not mod:
        return "找不到 Weixin.dll"
    base, dll_path = mod
    ent = _gate_cache_read().get(_gate_identity(dll_path), {})
    rva = None
    if isinstance(ent, dict):
        if isinstance(ent.get("verified"), int):
            rva = int(ent["verified"])
        elif isinstance(ent.get("candidates"), list) and ent["candidates"]:
            rva = int(ent["candidates"][0])
    if rva is None:
        return "尚未扫描（检测微信 / --fix 时会自动定位并热激活）"
    h = _k32().OpenProcess(_PROCESS_VM_READ | _PROCESS_QUERY_INFORMATION, False, pid)
    if not h:
        return f"Weixin.dll+0x{rva:x}（打不开微信进程，读不到字节）"
    try:
        v = _read_proc_byte(h, base + rva)
    finally:
        _k32().CloseHandle(h)
    if v is None:
        return f"Weixin.dll+0x{rva:x}（读失败）"
    return f"Weixin.dll+0x{rva:x} = {v}（1=控件树已开，0=空壳树）"


# ================================================================ UIA 会话

class _U:
    """一次操作期间的 UIA 句柄集合。"""

    def __init__(self, mod, automation, walker):
        self.U = mod
        self.automation = automation
        self.walker = walker


def _call(fn: Callable[..., Any], *args):
    """在一个短生命周期的 COM/UIA 会话里执行 fn(u, *args)。

    fn 内部创建的 UIA 元素引用随 fn 返回全部释放，之后才 CoUninitialize，
    避免 comtypes 对象在 COM 反初始化后析构导致进程退出时崩溃。
    """
    global _MOD
    with _OPS:
        import comtypes
        import comtypes.client

        comtypes.CoInitialize()
        try:
            with _MOD_LOCK:
                if _MOD is None:
                    comtypes.client.GetModule("UIAutomationCore.dll")
                    from comtypes.gen import UIAutomationClient as mod
                    _MOD = mod
            mod = _MOD
            automation = comtypes.client.CreateObject(mod.CUIAutomation, interface=mod.IUIAutomation)
            walker = automation.ControlViewWalker
            u = _U(mod, automation, walker)
            try:
                return fn(u, *args)
            finally:
                u = None
                walker = None
                automation = None
                mod = None
                gc.collect()
        finally:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


@dataclass
class Node:
    el: Any
    ctype: int
    name: str
    cls: str
    left: int
    top: int
    right: int
    bottom: int
    aid: str = ""

    @property
    def w(self) -> int:
        return max(0, self.right - self.left)

    @property
    def h(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def cx(self) -> int:
        return (self.left + self.right) // 2

    @property
    def cy(self) -> int:
        return (self.top + self.bottom) // 2

    @property
    def area(self) -> int:
        return self.w * self.h


@dataclass
class Msg:
    text: str
    sig: str
    x: int
    y: int
    w: int
    h: int


@dataclass
class View:
    opened: bool = False
    chat_left: int = 0
    header_bottom: int = 0
    input_top: int = 0
    msgs: list[Msg] = field(default_factory=list)
    sessions: list[Any] = field(default_factory=list)
    input: Any = None
    send: Any = None
    chat_title: str = ""


def _walk(u: _U, root, max_nodes: int = 4000) -> list[Node]:
    """用 FindAll(Descendants) 一次取出后代节点（TreeWalker 会在中间层断开，读不全消息）。"""
    out: list[Node] = []
    try:
        cond = u.automation.CreateTrueCondition()
        arr = root.FindAll(4, cond)  # TreeScope_Descendants
        try:
            total = int(arr.Length)
        except Exception:
            total = 0
        for i in range(min(total, max_nodes)):
            try:
                el = arr.GetElement(i)
            except Exception:
                continue
            try:
                ctype = int(el.CurrentControlType)
                name = (el.CurrentName or "").strip()
                cls = el.CurrentClassName or ""
                aid = el.CurrentAutomationId or ""
                r = el.CurrentBoundingRectangle
                out.append(Node(el, ctype, name, cls, int(r.left), int(r.top), int(r.right), int(r.bottom), aid))
            except Exception:
                continue
    except Exception as e:  # noqa: BLE001
        log.debug("FindAll 失败: %s", e)
    return out


def _collect_all(u: _U, hwnd: int) -> list[Node]:
    """取窗口的全部后代节点（FindAll 一次取完，比逐层遍历稳定，不会在中间层断掉）。

    注意：微信 4.x 启动时没读到「讲述人运行标记」的话，这里只会拿到 1 个空壳节点
    （见上面的「控件树与读屏标记」）；空壳树交给 _is_shell_tree 识别，由 diagnose 写标记并提示重启微信。
    """
    root = u.automation.ElementFromHandle(wt.HWND(hwnd))
    return _walk(u, root)


def _is_shell_tree(nodes: list[Node]) -> bool:
    """微信 4.x 主窗只暴露了空壳（Qt 无障碍门没开）：节点很少，且没有任何文本/列表/输入框/按钮。

    空壳树常见就 1 个 `MMUIRenderSubWindowHW`（Pane）节点；已物化的正常树有上百个节点
    （XTextView 文本、XListItem 会话项、chat_input_field 输入框等），登录窗也有几十个文本节点。
    """
    if len(nodes) > 4:
        return False
    return not any(n.aid or n.ctype in (C_TEXT, C_EDIT, C_DOC, C_BUTTON, C_LISTITEM, C_DATAITEM)
                   or "Text" in n.cls or "Edit" in n.cls or "ListItem" in n.cls for n in nodes)


def _cast_pattern(el, pid, iface):
    """取元素支持的 UIA 模式（Value / Invoke / SelectionItem / Legacy），拿不到返回 None。

    必须用 QueryInterface 拿接口（会 AddRef，得到独立的 COM 引用）。
    不能用 ctypes.cast：cast 出来的指针不 AddRef，和 GetCurrentPattern 返回的包装对象
    指向同一个 COM 对象，两个 Python 包装各 Release 一次 → 重复释放 → 堆损坏
    （0xc0000374）或访问冲突（0xc0000005），整个程序直接闪退。
    """
    try:
        p = el.GetCurrentPattern(pid)
        if not p:
            return None
        return p.QueryInterface(iface)
    except Exception:
        return None


# ================================================================ 窗口

def _window_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = wt.RECT()
    try:
        if winapi.user32.GetWindowRect(wt.HWND(hwnd), ctypes.byref(r)):
            return int(r.left), int(r.top), int(r.right), int(r.bottom)
    except Exception:
        pass
    return 0, 0, 0, 0


def _all_wechat_windows() -> list[dict]:
    out: list[dict] = []
    try:
        wins = winapi.list_windows(include_hidden=True)
    except Exception:
        return out
    for w in wins:
        try:
            if (w.get("exe") or "").lower() not in WX_EXES:
                continue
            hwnd = int(w["hwnd"])
            visible = bool(winapi.user32.IsWindowVisible(wt.HWND(hwnd)))
            iconic = bool(winapi.user32.IsIconic(wt.HWND(hwnd)))
            l, t, r, b = _window_rect(hwnd)
            if not iconic and (r - l < 220 or b - t < 160):
                continue
            out.append({"hwnd": hwnd, "title": w.get("title", ""), "rect": (l, t, r, b),
                        "visible": visible, "iconic": iconic})
        except Exception:
            continue
    out.sort(key=lambda x: (x["rect"][2] - x["rect"][0]) * (x["rect"][3] - x["rect"][1]), reverse=True)
    return out


# ================================================================ 识别

_LOGIN_HINTS = ("扫码登录", "进入微信", "切换账号", "当前账号于", "此客户端已退出登录",
                "已退出登录", "仅传输文件", "微信已退出")

_DATE_RE = re.compile(
    r"^(?:(?:昨天|今天|前天|星期[一二三四五六日天]|周[一二三四五六日天])\s*)?"
    r"(?:\d{4}年)?\d{1,2}月\d{1,2}日"
    r"(?:\s*(?:上午|下午|晚上|凌晨|中午|早上)?\s*\d{1,2}:\d{2})?$")
_CLOCK_RE = re.compile(
    r"^(?:(?:昨天|今天|前天|星期[一二三四五六日天]|周[一二三四五六日天])\s*)?"
    r"(?:上午|下午|晚上|凌晨|中午|早上)?\s*\d{1,2}:\d{2}$")
_SYS_RE = re.compile(
    r"^(以下为新消息.*|查看更多消息|没有更多消息|消息已发出，但被对方拒收了|对方正在输入.*|"
    r".*撤回了一条消息.*|.*拍了拍.*|.*重新编辑.*)$")
# 聊天输入区的「发送」按钮：名字就是 发送（可能带括号快捷键）；「发送表情」「发送文件」不算
_SEND_BTN_RE = re.compile(r"^发送(?:\s*[（(][^()（）]*[)）])?$")


def _looks_logged_out(nodes: list[Node]) -> bool:
    for n in nodes:
        if n.cls == "mmui::LoginWindow":
            return True
        if n.name and any(k in n.name for k in _LOGIN_HINTS):
            return True
    return False


def _noise(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return True
    if len(t) <= 28 and (_DATE_RE.match(t) or _CLOCK_RE.match(t)):
        return True
    return bool(_SYS_RE.match(t))


def _sig(text: str) -> str:
    norm = re.sub(r"\s+", " ", text or "").strip()
    return hashlib.md5(norm.encode("utf-8", "replace")).hexdigest()[:12]


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


# ================================================================ 解析对话视图

def _parse_chat(nodes: list[Node], rect: tuple[int, int, int, int], win_title: str = "") -> View:
    L, T, R, B = rect
    W = max(1, R - L)
    H = max(1, B - T)
    prov_left = int(L + W * 0.32)
    top_bar = T + max(30, int(H * 0.045))
    # 「文件传输助手」可以被拖出来变成独立聊天窗口：顶层窗口标题就是它，里面没有会话列表，
    # 输入框的 Name 是占位符「输入」而不是会话名；此时窗口本身就是目标会话。
    detached = (win_title or "").strip() == TARGET
    # 微信 4.x 的消息容器：chat_message_list（Qt RecyclerListView）。有它时按容器范围圈消息，
    # 主窗口 / 独立聊天窗口两种布局都适用。
    list_node = None
    for n in nodes:
        if n.aid == "chat_message_list" and n.w >= 40 and n.h >= 30:
            if list_node is None or n.area > list_node.area:
                list_node = n
    # 会话列表在窗口左侧、搜索框下面；聊天标题在同一高度偏右，用左侧 32% + 顶部留白区分
    sessions = [n for n in nodes
                if TARGET in n.name and n.w >= 12 and n.h >= 8
                and n.left < prov_left and n.top > top_bar and n.bottom < B - 4]
    prov_chat_left = int(L + W * 0.34)
    if sessions:
        max_right = max(n.right for n in sessions)
        prov_chat_left = int(max(L + W * 0.24, min(max_right + 2, L + W * 0.48)))
    titles = [n for n in nodes
              if n.name == TARGET and n.left >= prov_chat_left - 30 and n.top < T + H * 0.26
              and n.h <= 64 and n.w >= 16]

    # 输入框：微信 4.x 控件树物化后，聊天输入框 AutomationId 固定为 chat_input_field，
    # 它的 Name 就是当前会话名（可直接确认当前是不是「文件传输助手」）。找不到时按位置/类型兜底。
    input_node = None
    for n in nodes:
        if n.aid == "chat_input_field" and n.w >= 20 and n.h >= 8:
            if input_node is None or n.area > input_node.area:
                input_node = n
    has_field = input_node is not None and input_node.aid == "chat_input_field"
    inp_name = (input_node.name or "").strip() if input_node is not None else ""

    if titles:
        chat_left = int(max(L + W * 0.18, min(t.left for t in titles) - 12))
    elif has_field and input_node is not None:
        chat_left = int(max(L + W * 0.24, min(prov_chat_left, input_node.left - 12)))
    else:
        chat_left = prov_chat_left
    if list_node is not None:
        chat_left = min(chat_left, int(list_node.left - 4))
    if detached:
        opened = (has_field or list_node is not None or bool(titles))
    elif has_field and inp_name:
        # chat_input_field 的 Name 是当前会话名：不是「文件传输助手」就说明停在别的会话里
        opened = (inp_name == TARGET)
    else:
        opened = bool(titles)
    header_bottom = int(max(n.bottom for n in titles) + 10) if titles else int(T + min(80, H * 0.13))

    if input_node is None:
        edits = [n for n in nodes
                 if n.left >= chat_left - 6 and n.top > T + H * 0.5 and n.w >= 80 and n.h >= 18
                 and n.right <= R + 4 and n.bottom <= B + 4
                 and (n.ctype in (C_EDIT, C_DOC) or "edit" in n.cls.lower() or "input" in n.cls.lower())]
        input_node = max(edits, key=lambda n: n.area) if edits else None
    input_top = int(input_node.top - 8) if input_node is not None else int(T + H * 0.70)
    input_top = max(input_top, header_bottom + int(H * 0.25))
    # 给 _op_scan 的 detail 用：输入框 Name 可以直接看出当前停在哪个会话
    if detached:
        chat_title = TARGET
    else:
        chat_title = inp_name if has_field and inp_name else (TARGET if titles else "")

    # 消息内容：聊天区里、标题之下、输入框之上的消息气泡。
    # 微信 4.x 物化后的控件树里，文字消息是 ListItem（cls=mmui::ChatTextItemView），
    # 图片/文件卡片是 mmui::ChatBubbleItemView，气泡的 Name 就是消息文字（多行用换行拼）。
    # 时间分隔条是 mmui::ChatItemView（Name 是 00:51 / 11:29 这类），不算消息。
    # 没有气泡节点时退回按 XTextView 文本控件收集（兼容别的微信版本）。
    bubbles = [n for n in nodes
               if n.name and ("ChatTextItemView" in (n.cls or "") or "ChatBubbleItemView" in (n.cls or ""))]
    cands = bubbles or [n for n in nodes
                        if n.name and (n.ctype == C_TEXT or "XTextView" in (n.cls or ""))]
    msgs: list[Msg] = []
    seen: set[tuple[int, int, str]] = set()
    for n in cands:
        if list_node is not None:
            # 有消息容器（RecyclerListView）时按容器范围圈：气泡的中心点落在容器里才算消息
            if not (list_node.left - 12 <= n.cx <= list_node.right + 12
                    and list_node.top - 24 <= n.cy <= list_node.bottom + 8):
                continue
        elif n.left < chat_left - 16 or n.top < header_bottom - 4 or n.bottom > input_top + 6:
            continue
        if n.w < 4 or n.h < 6:
            continue
        if _noise(n.name):
            continue
        key = (n.left // 4, n.top // 4, n.name)
        if key in seen:
            continue
        seen.add(key)
        msgs.append(Msg(n.name, _sig(n.name), n.left, n.top, n.w, n.h))
    msgs.sort(key=lambda m: (m.y, m.x))

    send_node = None
    for n in nodes:
        if n.left < chat_left - 8 or n.top < input_top - 24:
            continue
        nm = (n.name or "").strip()
        # 只认「发送」按钮本身（名字就是 发送 / 发送(Alt+S) 这类）；
        # 「发送表情(Alt+E)」「发送文件」是旁边另一个按钮，点错了消息发不出去。
        if not _SEND_BTN_RE.match(nm):
            continue
        if n.ctype == C_BUTTON or "button" in n.cls.lower():
            if send_node is None or n.area < send_node.area:
                send_node = n

    sess = sorted([n for n in sessions if n.left < chat_left - 16], key=lambda n: n.area, reverse=True)[:6]
    return View(opened=opened, chat_left=chat_left, header_bottom=header_bottom, input_top=input_top,
                msgs=msgs, sessions=sess, input=input_node, send=send_node, chat_title=chat_title)


# ================================================================ 焦点 / 点击 / 按键

VK_CONTROL = 0x11
VK_MENU = 0x12
VK_RETURN = 0x0D
VK_A = 0x41
VK_V = 0x56
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004


def _force_foreground(hwnd: int) -> bool:
    u = winapi.user32
    try:
        if u.IsIconic(wt.HWND(hwnd)):
            u.ShowWindow(wt.HWND(hwnd), 9)  # SW_RESTORE
            time.sleep(0.2)
        fg = u.GetForegroundWindow()
        if fg == hwnd:
            return True
        cur_tid = winapi.kernel32.GetCurrentThreadId()
        fg_tid = u.GetWindowThreadProcessId(wt.HWND(fg), None) if fg else 0
        tgt_tid = u.GetWindowThreadProcessId(wt.HWND(hwnd), None)
        if fg_tid:
            u.AttachThreadInput(cur_tid, fg_tid, True)
        if tgt_tid:
            u.AttachThreadInput(cur_tid, tgt_tid, True)
        u.BringWindowToTop(wt.HWND(hwnd))
        u.SetForegroundWindow(wt.HWND(hwnd))
        if fg_tid:
            u.AttachThreadInput(cur_tid, fg_tid, False)
        if tgt_tid:
            u.AttachThreadInput(cur_tid, tgt_tid, False)
        time.sleep(0.12)
        return u.GetForegroundWindow() == hwnd
    except Exception:
        return False


def _mouse_click(sx: int, sy: int) -> None:
    u = winapi.user32
    try:
        pt = wt.POINT()
        u.GetCursorPos(ctypes.byref(pt))
        u.SetCursorPos(int(sx), int(sy))
        time.sleep(0.04)
        u.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(0.03)
        u.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        time.sleep(0.06)
        u.SetCursorPos(int(pt.x), int(pt.y))   # 点完把鼠标放回原处
    except Exception:
        pass


def _post_click(hwnd: int, sx: int, sy: int) -> bool:
    """后台点击（不抢焦点）：给顶层窗口投递鼠标按下/抬起消息。"""
    try:
        pt = wt.POINT(int(sx), int(sy))
        winapi.user32.ScreenToClient(wt.HWND(hwnd), ctypes.byref(pt))
        lp = ((int(pt.y) & 0xFFFF) << 16) | (int(pt.x) & 0xFFFF)
        winapi.user32.PostMessageW(wt.HWND(hwnd), 0x0201, 0x0001, lp)
        time.sleep(0.04)
        winapi.user32.PostMessageW(wt.HWND(hwnd), 0x0202, 0, lp)
        return True
    except Exception:
        return False


def _real_click_window(hwnd: int, sx: int, sy: int, delay: float = 0.4) -> bool:
    prev = winapi.user32.GetForegroundWindow()
    if not _force_foreground(hwnd):
        return False
    try:
        time.sleep(0.1)
        _mouse_click(sx, sy)
        time.sleep(delay)
        return True
    finally:
        try:
            if prev and prev != hwnd:
                winapi.user32.SetForegroundWindow(wt.HWND(prev))
        except Exception:
            pass


def _key_combo(vk_mod: int, vk_key: int) -> None:
    u = winapi.user32
    u.keybd_event(vk_mod, 0, 0, 0)
    u.keybd_event(vk_key, 0, 0, 0)
    time.sleep(0.03)
    u.keybd_event(vk_key, 0, 2, 0)
    u.keybd_event(vk_mod, 0, 2, 0)


def _press_enter() -> None:
    u = winapi.user32
    u.keybd_event(VK_RETURN, 0, 0, 0)
    time.sleep(0.03)
    u.keybd_event(VK_RETURN, 0, 2, 0)


def _press_esc() -> None:
    u = winapi.user32
    u.keybd_event(0x1B, 0, 0, 0)
    u.keybd_event(0x1B, 0, 2, 0)


# ================================================================ 唤醒词

_WAKE_SEP = r"[\s\u3000,，.。:：;；、!！?？~～\-—_·\"'“”‘’()（）\[\]【】]*"


def wake_words(cfg) -> list[str]:
    """唤醒词列表：设置 wechat.wake（多个用 | 或逗号分隔），留空 = 名字重复两遍。"""
    raw = ""
    try:
        raw = str(cfg.get("wechat.wake", "") or "").strip()
    except Exception:
        raw = ""
    if raw:
        parts = [p.strip() for p in re.split(r"[|｜,，、\n]+", raw) if p.strip()]
        if parts:
            return parts
    name = ""
    try:
        name = str(cfg.get("agent_name", "") or "").strip()
    except Exception:
        name = ""
    name = name or "小信"
    return [name + name]


def match_wake(text: str, wakes: list[str]) -> tuple[str, str] | None:
    """消息里含唤醒词 → 返回 (命中唤醒词, 唤醒词后面的指令)；只喊唤醒词时指令为空串。"""
    if not text:
        return None
    for w in wakes or []:
        chars = [c for c in w if not c.isspace()]
        if not chars:
            continue
        pat = _WAKE_SEP.join(re.escape(c) for c in chars)
        m = re.search(pat, text, re.I)
        if m:
            rest = text[m.end():]
            rest = re.sub(r"^[\s\u3000,，.。:：;；、!！?？~～\-—_]+", "", rest).strip()
            return w, rest
    return None


# ================================================================ 切会话

def _ensure_open(u: _U, hwnd: int, rect: tuple[int, int, int, int], nodes: list[Node],
                 win_title: str = "") -> bool:
    """把微信切到「文件传输助手」会话：先 UIA 模式（不抢焦点）→ 后台点击 → 真点击。"""
    view = _parse_chat(nodes, rect, win_title)
    if view.opened:
        return True
    if not view.sessions:
        if _search_open(u, hwnd, rect, win_title):
            return True

    def opened_now() -> bool:
        try:
            ns = _collect_all(u, hwnd)
            return _parse_chat(ns, rect, win_title).opened
        except Exception:
            return False

    U = u.U
    for node in view.sessions[:4]:
        for kind in ("sel", "invoke", "legacy"):
            ok = False
            try:
                if kind == "sel":
                    p = _cast_pattern(node.el, U.UIA_SelectionItemPatternId, U.IUIAutomationSelectionItemPattern)
                    if p:
                        p.Select()
                        ok = True
                elif kind == "invoke":
                    p = _cast_pattern(node.el, U.UIA_InvokePatternId, U.IUIAutomationInvokePattern)
                    if p:
                        p.Invoke()
                        ok = True
                else:
                    p = _cast_pattern(node.el, U.UIA_LegacyIAccessiblePatternId, U.IUIAutomationLegacyIAccessiblePattern)
                    if p:
                        p.DoDefaultAction()
                        ok = True
            except Exception as e:  # noqa: BLE001
                log.debug("UIA %s 失败: %s", kind, e)
            if not ok:
                continue
            time.sleep(0.3)
            if opened_now():
                return True
    for node in view.sessions[:2]:
        _post_click(hwnd, node.cx, node.cy)
        time.sleep(0.35)
        if opened_now():
            return True
    for node in view.sessions[:2]:
        if _real_click_window(hwnd, node.cx, node.cy, delay=0.4):
            if opened_now():
                return True
    return False


def _search_open(u: _U, hwnd: int, rect: tuple[int, int, int, int], win_title: str = "") -> bool:
    """会话列表里没有「文件传输助手」时，用左上角搜索框找出来并点开（会短暂前置微信）。"""
    L, T, R, B = rect
    W, H = max(1, R - L), max(1, B - T)
    try:
        nodes = _collect_all(u, hwnd)
    except Exception:
        return False
    cand = None
    for n in nodes:
        if n.w < 40 or n.top > T + H * 0.16 or n.left > L + W * 0.45:
            continue
        if n.ctype in (C_EDIT, C_DOC) or "search" in n.cls.lower() or n.name in ("搜索", "搜索(Ctrl+F)"):
            if cand is None or n.area > cand.area:
                cand = n
    if cand is None:
        return False
    prev = winapi.user32.GetForegroundWindow()
    if not _force_foreground(hwnd):
        return False
    try:
        time.sleep(0.12)
        _mouse_click(cand.cx, cand.cy)
        time.sleep(0.2)
        _key_combo(VK_CONTROL, VK_A)
        if not winapi.clipboard_set(TARGET):
            return False
        _key_combo(VK_CONTROL, VK_V)
        time.sleep(0.8)
        try:
            ns = _collect_all(u, hwnd)
        except Exception:
            return False
        hits = [n for n in ns
                if TARGET in n.name and n.top > T + H * 0.08 and n.left < L + W * 0.55
                and n.ctype not in (C_EDIT, C_DOC) and "edit" not in n.cls.lower()
                and "search" not in n.cls.lower()]
        hits.sort(key=lambda n: n.top)
        for n in hits[:4]:
            _mouse_click(n.cx, n.cy)
            time.sleep(0.5)
            try:
                ns2 = _collect_all(u, hwnd)
            except Exception:
                continue
            if _parse_chat(ns2, rect, win_title).opened:
                return True
        return False
    except Exception as e:  # noqa: BLE001
        log.debug("搜索打开会话失败: %s", e)
        return False
    finally:
        try:
            _press_esc()
        except Exception:
            pass
        try:
            if prev and prev != hwnd:
                winapi.user32.SetForegroundWindow(wt.HWND(prev))
        except Exception:
            pass


# ================================================================ 发送

def split_chunks(text: str, limit: int = 1200, max_total: int = 4000) -> list[str]:
    """把长回复切成微信能稳稳发出去的几段；超过 max_total 截断并注明。"""
    text = (text or "").strip()
    if not text:
        return []
    truncated = False
    if max_total and len(text) > max_total:
        text = text[:max_total].rstrip()
        truncated = True
    limit = max(200, int(limit or 1200))
    chunks: list[str] = []
    rest = text
    while rest:
        if len(rest) <= limit:
            chunks.append(rest)
            break
        cut = rest.rfind("\n", 0, limit + 1)
        if cut < limit * 0.5:
            cut = max(rest.rfind(c, 0, limit + 1) for c in "。！？；.!?;")
        if cut < limit * 0.5:
            cut = limit
        chunk = rest[:cut].rstrip()
        if chunk:
            chunks.append(chunk)
        rest = rest[cut:].lstrip("\n")
    if truncated and chunks:
        chunks[-1] = chunks[-1] + "\n…（内容较长，完整结果请在电脑上查看）"
    return chunks


def _verify_sent(u: _U, hwnd: int, rect: tuple[int, int, int, int], chunk: str, win_title: str = "") -> bool:
    try:
        ns = _collect_all(u, hwnd)
        view = _parse_chat(ns, rect, win_title)
        key = _norm_text(chunk)[:24]
        if not key:
            return False
        for m in view.msgs[-6:]:
            if key in _norm_text(m.text):
                return True
    except Exception:
        pass
    return False


def _clipboard_send(u: _U, hwnd: int, rect: tuple[int, int, int, int], view: View, chunk: str) -> bool:
    """兜底：前置微信 → 点输入框 → 剪贴板粘贴 → 回车。"""
    prev = winapi.user32.GetForegroundWindow()
    old_clip = winapi.clipboard_get()
    if not _force_foreground(hwnd):
        return False
    try:
        time.sleep(0.15)
        if view.input is not None:
            cx, cy = view.input.cx, view.input.cy
        else:
            L, T, R, B = rect
            cx, cy = L + int((R - L) * 0.5), B - 70
        _mouse_click(cx, cy)
        time.sleep(0.15)
        if not winapi.clipboard_set(chunk):
            return False
        _key_combo(VK_CONTROL, VK_A)
        time.sleep(0.06)
        _key_combo(VK_CONTROL, VK_V)
        time.sleep(0.45)
        _press_enter()
        time.sleep(0.35)
        return True
    finally:
        try:
            if old_clip:
                winapi.clipboard_set(old_clip)
        except Exception:
            pass
        try:
            if prev and prev != hwnd:
                winapi.user32.SetForegroundWindow(wt.HWND(prev))
        except Exception:
            pass


def _send_chunk(u: _U, hwnd: int, rect: tuple[int, int, int, int], chunk: str,
                win_title: str = "") -> tuple[bool, str]:
    try:
        nodes = _collect_all(u, hwnd)
    except Exception as e:  # noqa: BLE001
        return False, f"读不到微信窗口：{e}"
    view = _parse_chat(nodes, rect, win_title)
    if not view.opened:
        if not _ensure_open(u, hwnd, rect, nodes, win_title):
            return False, "没能切到「文件传输助手」会话"
        try:
            nodes = _collect_all(u, hwnd)
        except Exception as e:  # noqa: BLE001
            return False, f"读不到微信窗口：{e}"
        view = _parse_chat(nodes, rect, win_title)

    # 路线一：UIA 写输入框 + 后台点「发送」按钮（不抢焦点、不动剪贴板）
    # 注意：Qt 按钮的 UIA Invoke 点了没反应（实测 4.2.1.57），所以用 PostMessage 后台点击发送按钮；
    # Invoke 留作兜底。发不出去就把输入框清干净，别把没发出去的字留在框里。
    if view.input is not None and view.send is not None:
        try:
            vp = _cast_pattern(view.input.el, u.U.UIA_ValuePatternId, u.U.IUIAutomationValuePattern)
            if vp is not None:
                vp.SetValue(chunk)
                time.sleep(0.22)
                _post_click(hwnd, view.send.cx, view.send.cy)
                time.sleep(0.75)
                if _verify_sent(u, hwnd, rect, chunk, win_title):
                    return True, "uia"
                ip = _cast_pattern(view.send.el, u.U.UIA_InvokePatternId, u.U.IUIAutomationInvokePattern)
                if ip is not None:
                    ip.Invoke()
                    time.sleep(0.6)
                    if _verify_sent(u, hwnd, rect, chunk, win_title):
                        return True, "uia"
                # 还没发出去：把框里残留的这段字清掉，免得后续兜底路线重复发送
                try:
                    if vp.CurrentValue.strip() == chunk.strip():
                        vp.SetValue("")
                except Exception:
                    pass
        except Exception as e:  # noqa: BLE001
            log.debug("UIA 发送路径失败: %s", e)

    # 路线二：前置窗口 + 剪贴板粘贴 + 回车
    try:
        if _clipboard_send(u, hwnd, rect, view, chunk):
            time.sleep(0.45)
            if _verify_sent(u, hwnd, rect, chunk, win_title):
                return True, "clipboard"
    except Exception as e:  # noqa: BLE001
        log.debug("剪贴板发送失败: %s", e)

    time.sleep(0.3)
    if _verify_sent(u, hwnd, rect, chunk, win_title):
        return True, "verify-late"
    return False, "发送后没在聊天记录里看到这条消息"


def _cfg_num(cfg, key: str, default: float):
    try:
        v = cfg.get(key, default)
        return float(v) if isinstance(default, float) else int(v)
    except Exception:
        return default


def _restore_windows(saved: list[tuple[int, str]] | None) -> None:
    for hwnd, mode in saved or []:
        try:
            winapi.user32.ShowWindow(wt.HWND(hwnd), 0 if mode == "hide" else 6)
        except Exception:
            pass


def _locate_chat(u: _U, cfg=None) -> tuple[dict | None, str, list[tuple[int, str]]]:
    """找「文件传输助手」所在的微信窗口：优先独立聊天窗口（顶层标题就是它），其次主窗口里的会话。
    返回 (target, 失败原因, 需要还原的窗口列表)；target = {"hwnd", "rect", "title"}。"""
    wins = _all_wechat_windows()
    if not wins:
        return None, "没检测到电脑端微信", []
    # 稳定排序：独立聊天窗口（标题=文件传输助手）排最前，其余保持按面积从大到小
    wins = sorted(wins, key=lambda w: 0 if (w.get("title") or "").strip() == TARGET else 1)
    restored: list[tuple[int, str]] = []
    for w in wins:
        hwnd = w["hwnd"]
        if not w["visible"]:
            try:
                winapi.user32.ShowWindow(wt.HWND(hwnd), 8)   # SW_SHOWNA：显示但不激活
                time.sleep(0.35)
                restored.append((hwnd, "hide"))
            except Exception:
                pass
        elif w["iconic"]:
            try:
                winapi.user32.ShowWindow(wt.HWND(hwnd), 9)   # SW_RESTORE
                time.sleep(0.35)
                restored.append((hwnd, "min"))
            except Exception:
                pass
        rect = _window_rect(hwnd)
        if rect[2] - rect[0] < 200 or rect[3] - rect[1] < 150:
            continue
        try:
            nodes = _collect_all(u, hwnd)
        except Exception:
            continue
        if _looks_logged_out(nodes):
            continue
        title = (w.get("title") or "").strip()
        if title == TARGET or any(TARGET in n.name for n in nodes):
            return {"hwnd": hwnd, "rect": rect, "title": title}, "", restored
    return None, "微信未登录，或窗口里找不到「文件传输助手」", restored


def _op_send(u: _U, cfg, text: str) -> dict:
    text = (text or "").strip()
    if not text:
        return {"ok": False, "detail": "消息内容为空"}
    chunks = split_chunks(text, _cfg_num(cfg, "wechat.chunk", 1200), _cfg_num(cfg, "wechat.max_reply", 4000))
    if not chunks:
        return {"ok": False, "detail": "消息内容为空"}
    target, why, restored = _locate_chat(u, cfg)
    if target is None:
        return {"ok": False, "detail": why}
    hwnd, rect, title = target["hwnd"], target["rect"], target["title"]
    try:
        try:
            nodes = _collect_all(u, hwnd)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "detail": f"读不到微信窗口：{e}"}
        if not _parse_chat(nodes, rect, title).opened:
            if not _ensure_open(u, hwnd, rect, nodes, title):
                return {"ok": False, "detail": "没能切到「文件传输助手」会话"}
        sent = 0
        for i, chunk in enumerate(chunks):
            ok, info = _send_chunk(u, hwnd, rect, chunk, title)
            if not ok:
                return {"ok": False, "detail": f"第 {i + 1} 条没发出去：{info}", "sent": sent}
            sent += 1
            time.sleep(0.3)
        return {"ok": True, "detail": f"已发送 {sent} 条", "sent": sent}
    finally:
        _restore_windows(restored)


# ================================================================ 发文件
# 微信 4.x（Qt）往输入框粘贴文件（CF_HDROP + Ctrl+V）没反应，可靠路线是：
#   点输入区左下角「发送文件」按钮（Qt 的 UIA Invoke 无效，要前置窗口真实点击）→ 系统文件选择框
#   → 文件名输入框（Edit，AutomationId=1148）填绝对路径（必须反斜杠）→ 点「打开(O)」
#   → 附件卡片出现在输入区 → 点「发送」→ 聊天记录里出现文件气泡（ChatBubbleItemView）。
# 文件消息气泡的 Name 形如「文件\nxxx.docx\n37.2K\n微信电脑版」，上传中多一段「进度: 10%…上传中」，
# 出现不带「上传中/进度」的同名气泡才算发送成功。

WX_FILE_MAX = 20


def deliverable_files(outputs: list[dict] | None, already_sent=()) -> list[str]:
    """从本轮产出卡片里挑出要发回微信的结果文件：Word / Excel / PPT / PDF / 压缩包等，以及摄像头抓拍的照片（存在且没发过）。"""
    sent = {os.path.normcase(os.path.abspath(p)) for p in (already_sent or []) if p}
    out: list[str] = []
    for c in outputs or []:
        p = str((c or {}).get("path") or "").strip()
        if not p:
            continue
        ap = os.path.abspath(p)
        if not os.path.isfile(ap):
            continue
        ext = os.path.splitext(ap)[1].lower()
        kind = str((c or {}).get("kind") or "")
        if ext not in WX_SEND_EXT and not (kind == "camera" and ext in CAMERA_SHOT_EXT):
            continue
        if os.path.normcase(ap) in sent:
            continue
        if ap not in out:
            out.append(ap)
    return out


def snapshot_dir(dirpath: str, exts=None) -> dict[str, tuple[int, int]]:
    """给目录拍快照：{文件名: (mtime_ns, size)}，只看结果文件扩展名（exts 为 None 时看全部文件）。"""
    out: dict[str, tuple[int, int]] = {}
    try:
        with os.scandir(dirpath) as it:
            for e in it:
                try:
                    if not e.is_file():
                        continue
                    if exts is not None and os.path.splitext(e.name)[1].lower() not in exts:
                        continue
                    st = e.stat()
                    out[e.name] = (int(st.st_mtime_ns), int(st.st_size))
                except OSError:
                    continue
    except OSError:
        pass
    return out


def new_files_since(dirpath: str, before: dict, exts=None) -> list[str]:
    """对比 before 快照，返回目录里新增或刚改过的文件绝对路径。"""
    after = snapshot_dir(dirpath, exts)
    return [os.path.abspath(os.path.join(dirpath, name))
            for name, sig in after.items() if name not in before or before[name] != sig]


def normalize_files(paths) -> tuple[list[str], str]:
    """整理要发的文件路径（支持空前缀、引号、~、环境变量）→ (绝对路径列表, 错误说明)。"""
    if isinstance(paths, str):
        paths = [paths]
    out: list[str] = []
    missing: list[str] = []
    for raw in paths or []:
        p = str(raw or "").strip().strip('"').strip("'")
        if not p:
            continue
        p = os.path.expandvars(os.path.expanduser(p))
        ap = os.path.abspath(p)
        if not os.path.isfile(ap):
            missing.append(p)
            continue
        if ap not in out:
            out.append(ap)
    if missing:
        return [], "找不到文件：" + "、".join(missing[:3])
    if not out:
        return [], "没给要发送的文件路径"
    return out[:WX_FILE_MAX], ""


def _file_key(path: str) -> str:
    """文件气泡里用来认这个文件的关键字：文件名（去扩展名）归一化后前 10 个字。"""
    name = os.path.basename(path)
    stem = os.path.splitext(name)[0] or name
    return _norm_text(stem)[:10] or _norm_text(name)[:10]


def _file_bubbles(nodes: list[Node], path: str, list_node: Node | None = None) -> list[Node]:
    key = _file_key(path)
    if not key:
        return []
    out: list[Node] = []
    for n in nodes:
        if "ChatBubbleItemView" not in (n.cls or ""):
            continue
        nm = n.name or ""
        if "文件" not in nm or key not in _norm_text(nm):
            continue
        if list_node is not None and not (list_node.left - 12 <= n.cx <= list_node.right + 12
                                          and list_node.top - 24 <= n.cy <= list_node.bottom + 10):
            continue
        out.append(n)
    return out


def _uploading(name: str) -> bool:
    return ("上传中" in (name or "")) or ("进度" in (name or "")) or ("%" in (name or ""))


def _msg_list_node(nodes: list[Node]) -> Node | None:
    best = None
    for n in nodes:
        if n.aid == "chat_message_list" and n.w >= 40 and n.h >= 30:
            if best is None or n.area > best.area:
                best = n
    return best


def _wait_dialog(u: _U, hwnd: int, timeout: float = 4.0):
    """等「发送文件」弹出的系统文件选择框出现 → (文件名输入框, 打开按钮)。"""
    end = time.time() + timeout
    while time.time() < end:
        try:
            ns = _collect_all(u, hwnd)
        except Exception:
            ns = []
        edit = None
        for n in ns:
            if n.cls == "Edit" and (n.aid == "1148" or "文件名" in (n.name or "")) and n.w >= 60:
                if edit is None or n.area > edit.area:
                    edit = n
        btn = None
        for n in ns:
            nm = (n.name or "").strip()
            if n.cls == "Button" and (nm.startswith("打开") or nm.startswith("Open")) and n.w >= 12:
                btn = n
                break
        if edit is not None and btn is not None:
            return edit, btn
        time.sleep(0.2)
    return None, None


def _close_dialog(u: _U, hwnd: int) -> None:
    """兜底关掉文件选择框：先 Enter 关掉可能的「文件名无效」提示框，再 Esc 关选择框。"""
    for _ in range(2):
        try:
            _press_esc()
        except Exception:
            pass
        time.sleep(0.35)
        try:
            ns = _collect_all(u, hwnd)
        except Exception:
            break
        if not any(n.cls == "Edit" and n.aid == "1148" for n in ns):
            break


def _wait_file_sent(u: _U, hwnd: int, path: str, before_done: int, timeout: float = 20.0,
                    upload_timeout: float = 120.0) -> tuple[bool, str]:
    """等文件消息气泡出现在聊天记录里（出现不带「上传中」的同名气泡 → 成功）。"""
    t0 = time.time()
    last = ""
    while time.time() - t0 < upload_timeout:
        try:
            ns = _collect_all(u, hwnd)
        except Exception:
            ns = []
        lst = _msg_list_node(ns)
        bubs = _file_bubbles(ns, path, lst)
        done = [b for b in bubs if not _uploading(b.name)]
        if len(done) > before_done:
            return True, "ok"
        if any(_uploading(b.name) for b in bubs):
            last = "还在上传"
            time.sleep(0.6)
            continue
        if time.time() - t0 > timeout:
            break
        time.sleep(0.35)
    return False, last or "发送后没在聊天记录里看到这个文件"


def _send_one_file(u: _U, hwnd: int, rect: tuple[int, int, int, int], win_title: str,
                   path: str) -> tuple[bool, str]:
    try:
        nodes = _collect_all(u, hwnd)
    except Exception as e:  # noqa: BLE001
        return False, f"读不到微信窗口：{e}"
    view = _parse_chat(nodes, rect, win_title)
    if not view.opened:
        if not _ensure_open(u, hwnd, rect, nodes, win_title):
            return False, "没能切到「文件传输助手」会话"
        try:
            nodes = _collect_all(u, hwnd)
        except Exception as e:  # noqa: BLE001
            return False, f"读不到微信窗口：{e}"

    btn = None
    for n in nodes:
        if (n.name or "").strip() == "发送文件" and n.w >= 8 and n.h >= 8:
            if btn is None or n.area > btn.area:
                btn = n
    if btn is None:
        return False, "找不到「发送文件」按钮"

    # 发送前已有几个同名文件气泡（去重：以前发过同名的，只看数量有没有多出来）
    before_done = len([b for b in _file_bubbles(nodes, path, _msg_list_node(nodes)) if not _uploading(b.name)])

    edit = open_btn = None
    for attempt in range(2):
        if not _force_foreground(hwnd):
            return False, "微信窗口没能前置"
        time.sleep(0.15 + 0.25 * attempt)
        _mouse_click(btn.cx, btn.cy)
        edit, open_btn = _wait_dialog(u, hwnd, 3.0)
        if edit is not None and open_btn is not None:
            break
    if edit is None or open_btn is None:
        return False, "点了「发送文件」但没弹出文件选择框"

    U = u.U
    try:
        vp = _cast_pattern(edit.el, U.UIA_ValuePatternId, U.IUIAutomationValuePattern)
    except Exception:
        vp = None
    if vp is None:
        _close_dialog(u, hwnd)
        return False, "文件选择框里找不到文件名输入框"

    # 路径必须是反斜杠的绝对路径（正斜杠会被系统对话框判「文件名无效」）
    full = os.path.abspath(path)
    fname = os.path.basename(full)
    try:
        vp.SetValue(full)
        time.sleep(0.2)
        if fname not in (vp.CurrentValue or ""):
            # 个别系统对话框不接受 UIA 写值：退回到点输入框 + 剪贴板粘贴文件名
            old_clip = winapi.clipboard_get()
            try:
                _mouse_click(edit.cx, edit.cy)
                time.sleep(0.12)
                winapi.clipboard_set(full)
                _key_combo(VK_CONTROL, VK_A)
                time.sleep(0.05)
                _key_combo(VK_CONTROL, VK_V)
                time.sleep(0.25)
            finally:
                try:
                    if old_clip:
                        winapi.clipboard_set(old_clip)
                except Exception:
                    pass
    except Exception as e:  # noqa: BLE001
        log.debug("写文件名失败: %s", e)
        _close_dialog(u, hwnd)
        return False, "文件名填不进去"

    try:
        ip = _cast_pattern(open_btn.el, U.UIA_InvokePatternId, U.IUIAutomationInvokePattern)
        if ip is not None:
            ip.Invoke()
        else:
            _force_foreground(hwnd)
            time.sleep(0.1)
            _mouse_click(open_btn.cx, open_btn.cy)
    except Exception as e:  # noqa: BLE001
        log.debug("点「打开」失败: %s", e)

    # 等文件选择框关闭（附件挂进输入区）
    closed = False
    end = time.time() + 5.0
    while time.time() < end:
        try:
            ns = _collect_all(u, hwnd)
        except Exception:
            ns = []
        if not any(n.cls == "Edit" and n.aid == "1148" for n in ns):
            closed = True
            break
        time.sleep(0.2)
    if not closed:
        _close_dialog(u, hwnd)
        return False, "文件选择框没有关闭（可能路径无效或有提示框）"

    # 附件卡片在控件树里不暴露文字，给界面 0.6 秒挂上去，再点「发送」
    time.sleep(0.6)
    sent = False
    info = ""
    for attempt in range(2):
        try:
            ns = _collect_all(u, hwnd)
        except Exception:
            ns = []
        v = _parse_chat(ns, rect, win_title)
        snd = v.send
        if snd is None:
            continue
        if attempt == 0:
            _post_click(hwnd, snd.cx, snd.cy)       # 后台点，不抢焦点
        else:
            if not _force_foreground(hwnd):
                break
            time.sleep(0.12)
            _mouse_click(snd.cx, snd.cy)
        ok, info = _wait_file_sent(u, hwnd, full, before_done, timeout=3.5 if attempt == 0 else 20.0)
        if ok:
            sent = True
            break
    if not sent:
        return False, info or "点了发送但没看到文件消息"
    return True, "ok"


def _op_send_files(u: _U, cfg, paths) -> dict:
    files, err = normalize_files(paths)
    if err:
        return {"ok": False, "detail": err, "sent": []}
    target, why, restored = _locate_chat(u, cfg)
    if target is None:
        return {"ok": False, "detail": why, "sent": []}
    hwnd, rect, title = target["hwnd"], target["rect"], target["title"]
    sent: list[str] = []
    try:
        for i, path in enumerate(files):
            ok, info = _send_one_file(u, hwnd, rect, title, path)
            if not ok:
                return {"ok": False, "sent": sent,
                        "detail": f"第 {i + 1} 个文件（{os.path.basename(path)}）没发出去：{info}"}
            sent.append(path)
            time.sleep(0.35)
        names = "、".join(os.path.basename(p) for p in sent)
        return {"ok": True, "detail": f"已发送 {len(sent)} 个文件：{names}", "sent": sent}
    finally:
        _restore_windows(restored)



# ================================================================ 扫描

def _tree_closed_detail() -> str:
    if marker_get() == 1:
        return ("微信 4.x 的控件树还没打开：自动热激活（写门控字节）没成功；读屏标记已写好，"
                "请把微信完全退出（托盘图标右键 → 退出微信）再重新打开，之后就能监听")
    return ("微信 4.x 的控件树还没打开：会自动尝试热激活；若仍不行，再写入读屏标记并把微信完全退出重新打开一次"
            "（设置 → 微信文件传输助手点「检测微信」，或运行 python -m app.wechat --fix）")


def _op_scan(u: _U) -> dict:
    wins = _all_wechat_windows()
    if not wins:
        return {"state": "not_running", "detail": "没检测到电脑端微信进程", "msgs": []}
    vis = [w for w in wins if w["visible"] and not w["iconic"]]
    if not vis:
        if any(w["iconic"] for w in wins):
            return {"state": "minimized", "detail": "微信主窗口最小化了，还原后才会监听", "msgs": []}
        return {"state": "hidden", "detail": "微信收在托盘里，点开微信主窗口后才会监听", "msgs": []}
    saw_login = False
    saw_shell = False
    saw_shell_hwnd = 0
    main = None
    # 第一优先：「文件传输助手」被拖出来成了独立聊天窗口（顶层标题就是它）——直接监听这个窗口
    for w in vis:
        if (w.get("title") or "").strip() != TARGET:
            continue
        try:
            nodes = _collect_all(u, w["hwnd"])
        except Exception as e:  # noqa: BLE001
            log.debug("遍历独立聊天窗口失败: %s", e)
            continue
        if _looks_logged_out(nodes):
            saw_login = True
            continue
        v = _parse_chat(nodes, w["rect"], w["title"])
        if v.input is not None or v.msgs:
            main = (w, nodes)
            break
    # 其次：主窗口里的会话（当前正停在「文件传输助手」）
    if main is None:
        for w in vis:
            try:
                nodes = _collect_all(u, w["hwnd"])
            except Exception as e:  # noqa: BLE001
                log.debug("遍历微信窗口失败: %s", e)
                continue
            if _looks_logged_out(nodes):
                saw_login = True
                continue
            if any(TARGET in n.name for n in nodes):
                main = (w, nodes)
                break
            if _is_shell_tree(nodes):
                saw_shell = True
                saw_shell_hwnd = w["hwnd"]
            elif main is None and any(n.aid == "chat_input_field" for n in nodes):
                # 已登录的主窗口，只是当前不在「文件传输助手」会话：先记下，后面由 _ensure_open
                # 自动切过去（搜索框搜出来再点开）
                main = (w, nodes)
    if main is None:
        if saw_login:
            return {"state": "logged_out", "detail": "微信还没登录（或已在其他设备下线）", "msgs": []}
        if saw_shell:
            return {"state": "tree_closed", "detail": _tree_closed_detail(), "msgs": [],
                    "hwnd": saw_shell_hwnd}
        return {"state": "not_found", "detail": "微信窗口里没找到「文件传输助手」会话", "msgs": []}
    w, nodes = main
    rect = w["rect"]
    title = (w.get("title") or "").strip()
    view = _parse_chat(nodes, rect, title)
    if not view.opened:
        try:
            if _ensure_open(u, w["hwnd"], rect, nodes, title):
                nodes = _collect_all(u, w["hwnd"])
                view = _parse_chat(nodes, rect, title)
        except Exception as e:  # noqa: BLE001
            log.debug("切换会话失败: %s", e)
    if not view.opened:
        where = f"当前停在「{view.chat_title}」会话" if view.chat_title else "当前不在「文件传输助手」会话"
        return {"state": "chat_closed",
                "detail": f"微信已登录，但{where}，且没能自动切到「文件传输助手」", "msgs": []}
    return {"state": "watching",
            "detail": f"正在监听（可见消息 {len(view.msgs)} 条）",
            "msgs": [(m.sig, m.text) for m in view.msgs]}


# ================================================================ 对外接口

_STATE_LABEL = {
    "starting": "启动中", "watching": "正在监听", "disabled": "监听已关闭",
    "chat_closed": "会话未打开", "logged_out": "微信未登录", "not_running": "微信未运行",
    "hidden": "微信收在托盘", "minimized": "微信已最小化", "not_found": "没找到文件传输助手",
    "tree_closed": "微信控件树未开启", "error": "出错",
}


def state_label(state: str) -> str:
    return _STATE_LABEL.get(state or "", state or "未知")


def diagnose(cfg=None) -> dict:
    try:
        res = _call(_op_scan)
        # 空壳树（微信 4.x 的 Qt 无障碍门控字节是 0）：先把运行中微信进程的这 1 个字节
        # 热写成 1，控件树当场物化、不用重启微信；成功后立刻重扫一次。
        if res.get("state") == "tree_closed":
            try:
                if hot_activate_gate(cfg, res.get("hwnd")):
                    res = _call(_op_scan)
            except Exception:  # noqa: BLE001
                log.exception("热激活控件树失败")
            if res.get("state") == "tree_closed":
                # 热激活没成：兜底写讲述人运行标记，并告诉用户要重启微信一次
                if ensure_marker(cfg):
                    res = dict(res, detail=_tree_closed_detail())
        return res
    except Exception as e:  # noqa: BLE001
        log.exception("微信检测失败")
        return {"state": "error", "detail": f"检测出错：{e}", "msgs": []}


def status_text(cfg) -> str:
    res = diagnose(cfg)
    on = bool(cfg.get("wechat.enabled", True))
    wakes = "、".join(wake_words(cfg))
    line = f"微信文件传输助手监听：{'开' if on else '关'}；唤醒词：{wakes}；状态：{state_label(res.get('state'))}（{res.get('detail', '')}）"
    if res.get("msgs"):
        line += f"；当前可见消息 {len(res['msgs'])} 条"
    return line


def send_now(cfg, text: str) -> str:
    """同步发一条消息到文件传输助手的（给工具/命令行用）。"""
    try:
        res = _call(_op_send, cfg, text)
    except Exception as e:  # noqa: BLE001
        log.exception("微信发送失败")
        return f"发到微信没成功：{e}"
    if res.get("ok"):
        return f"已发到微信文件传输助手（{res.get('detail', '发送成功')}）。"
    return f"发到微信没成功：{res.get('detail') or '原因不明'}"


def send_files_now(cfg, paths) -> str:
    """同步把本地文件（Word/Excel/PPT/PDF/压缩包等）发到文件传输助手（给工具/命令行/主程序用）。"""
    try:
        res = _call(_op_send_files, cfg, paths)
    except Exception as e:  # noqa: BLE001
        log.exception("微信发文件失败")
        return f"发到微信没成功：{e}"
    if res.get("ok"):
        return f"已发到微信文件传输助手（{res.get('detail', '发送成功')}）。"
    extra = ""
    if res.get("sent"):
        extra = f"（已发出 {len(res['sent'])} 个）"
    return f"发到微信没成功{extra}：{res.get('detail') or '原因不明'}"


def _new_message_index(prev: list[str], cur: list[str]) -> int | None:
    """对比上次与本次的消息签名序列，返回第一条新消息下标；对不上返回 None（需要重建基线）。"""
    if not prev:
        return 0
    if not cur:
        return None
    # 1) prev 的某个后缀 == cur 的前缀：最常见（底部追加新消息，顶部旧消息滚出视口）
    for l in range(min(len(prev), len(cur)), 0, -1):
        if prev[-l:] == cur[:l]:
            return l
    # 2) prev 完整出现在 cur 中间：向上加载了更早的消息，prev 之后的都是新的
    n = len(prev)
    for j in range(0, len(cur) - n + 1):
        if cur[j:j + n] == prev:
            return j + n
    return None


class Watcher(threading.Thread):
    """后台轮询线程：扫描「文件传输助手」的新指令并回调；同时把回发的文本 / 结果文件发出去。

    出站队列 _outbox 里两种条目：("text", 文本) 与 ("files", [路径…])，由本线程顺序发，
    保证文字和文件不会抢同一个微信窗口（也避免和轮询的 UIA 操作并发）。
    """

    def __init__(self, cfg, on_command: Callable[[str], None]):
        super().__init__(name="wechat-watch", daemon=True)
        self.cfg = cfg
        self.on_command = on_command
        self._outbox: "queue.Queue[tuple]" = queue.Queue()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._prev: list[str] | None = None
        self._suppress: dict[str, int] = {}
        self._suppress_until = 0.0
        self.status: dict = {"state": "starting", "detail": "准备中", "at": 0.0}
        self.seen_commands = 0
        self.last_command = ""
        self.last_command_at = 0.0
        self.last_send: dict = {}

    # ---- 对外 ----
    def send(self, text: str) -> None:
        if text and text.strip():
            self._outbox.put(("text", text.strip()))
            self._wake.set()

    def send_files(self, paths) -> None:
        files, _err = normalize_files(paths)
        if files:
            self._outbox.put(("files", files))
            self._wake.set()

    def poke(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def status_line(self) -> str:
        st = self.status.get("state")
        s = f"{state_label(st)}：{self.status.get('detail', '')}"
        if self.last_command:
            s += f"；最近指令：{self.last_command[:30]}"
        return s

    # ---- 内部 ----
    def _set_status(self, state: str, detail: str) -> None:
        self.status = {"state": state, "detail": detail, "at": time.time()}

    def _remember_sent(self, text: str) -> None:
        """把即将由我们发出去的文本记下来，下一轮扫描时忽略（避免自己触发自己）。"""
        try:
            chunks = split_chunks(text, _cfg_num(self.cfg, "wechat.chunk", 1200),
                                  _cfg_num(self.cfg, "wechat.max_reply", 4000))
        except Exception:
            chunks = [text]
        if time.time() > self._suppress_until:
            self._suppress = {}
        self._suppress_until = time.time() + 25
        for c in chunks:
            s = _sig(c)
            self._suppress[s] = self._suppress.get(s, 0) + 1

    def _drain_outbox(self) -> None:
        while True:
            try:
                item = self._outbox.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, tuple) and item and item[0] == "files":
                files = list(item[1])
                try:
                    res = _call(_op_send_files, self.cfg, files)
                except Exception as e:  # noqa: BLE001
                    res = {"ok": False, "detail": str(e)}
                label = "文件：" + "、".join(os.path.basename(p) for p in files)
                self.last_send = {"at": time.time(), "ok": bool(res.get("ok")),
                                  "detail": res.get("detail", ""), "text": label[:40], "files": files}
                log.info("wechat send files -> %s", self.last_send)
                if not res.get("ok"):
                    self._set_status(self.status.get("state", "error"),
                                     f"发文件到微信失败：{res.get('detail')}")
                continue
            text = item[1] if isinstance(item, tuple) and len(item) > 1 else str(item)
            self._remember_sent(text)
            try:
                res = _call(_op_send, self.cfg, text)
            except Exception as e:  # noqa: BLE001
                res = {"ok": False, "detail": str(e)}
            self.last_send = {"at": time.time(), "ok": bool(res.get("ok")),
                              "detail": res.get("detail", ""), "text": text[:40]}
            log.info("wechat send -> %s", self.last_send)
            if not res.get("ok"):
                self._set_status(self.status.get("state", "error"), f"回发到微信失败：{res.get('detail')}")

    def _poll_once(self) -> None:
        res = diagnose(self.cfg)
        st = res.get("state")
        if st != "watching":
            self._set_status(st or "error", res.get("detail", ""))
            return
        msgs = res.get("msgs") or []
        cur = [sig for sig, _ in msgs]
        texts = [txt for _, txt in msgs]
        if self._prev is None:
            self._prev = cur
            self._set_status("watching", f"正在监听（{len(cur)} 条可见消息；已记住历史，只响应之后的新消息）")
            return
        idx = _new_message_index(self._prev, cur)
        if idx is None:
            self._prev = cur
            self._set_status("watching", f"正在监听（重新同步了 {len(cur)} 条可见消息）")
            return
        new_msgs = [(cur[i], texts[i]) for i in range(idx, len(cur))]
        self._prev = cur
        if self._suppress and time.time() > self._suppress_until:
            self._suppress = {}
        wakes = wake_words(self.cfg)
        cmds: list[str] = []
        for sig, text in new_msgs:
            if self._suppress.get(sig, 0) > 0:
                self._suppress[sig] -= 1
                continue
            hit = match_wake(text, wakes)
            if hit:
                cmds.append(hit[1])
        self._set_status("watching", f"正在监听（可见消息 {len(cur)} 条）")
        for cmd in cmds:
            self.seen_commands += 1
            self.last_command = cmd or "（只喊了唤醒词）"
            self.last_command_at = time.time()
            log.info("wechat command: %r", self.last_command)
            try:
                self.on_command(cmd)
            except Exception:  # noqa: BLE001
                log.exception("微信指令回调失败")

    def run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            self._drain_outbox()
            if self._stop.is_set():
                break
            interval = 1.0
            try:
                if not bool(self.cfg.get("wechat.enabled", True)):
                    self._set_status("disabled", "监听已关闭（到设置里打开，或说「开启微信监听」）")
                    self._prev = None
                else:
                    interval = max(0.8, _cfg_num(self.cfg, "wechat.interval", 2.0))
                    self._poll_once()
            except Exception as e:  # noqa: BLE001
                log.exception("微信轮询出错")
                self._set_status("error", str(e)[:120])
                interval = 4.0
            self._drain_outbox()
            self._wake.wait(interval)


# ================================================================ 诊断命令行

def _op_probe(u: _U, dump: int = 0) -> str:
    lines: list[str] = []
    mv = marker_get()
    lines.append(f"讲述人运行标记 RunningState={mv!r}（兜底用；真正门控见下方「Qt 无障碍门控字节」）")
    wins = _all_wechat_windows()
    lines.append(f"微信窗口 {len(wins)} 个：")
    for w in wins:
        lines.append(f"- hwnd={w['hwnd']:#x} title={w['title']!r} rect={w['rect']} "
                     f"visible={w['visible']} iconic={w['iconic']}")
    for w in wins:
        if not w["visible"]:
            continue
        lines.append(f"\n== 窗口 {w['title']!r} ({w['rect']}) ==")
        try:
            nodes = _collect_all(u, w["hwnd"])
        except Exception as e:  # noqa: BLE001
            lines.append(f"  遍历失败：{e}")
            continue
        inp_desc = "无"
        for n in nodes:
            if n.aid == "chat_input_field":
                inp_desc = f"{n.name!r} ({n.left},{n.top},{n.right},{n.bottom})"
                break
        lines.append(f"  控件 {len(nodes)} 个；空壳树={_is_shell_tree(nodes)}；登录窗={_looks_logged_out(nodes)}；"
                     f"含文件传输助手={any(TARGET in n.name for n in nodes)}；chat_input_field={inp_desc}")
        lines.append(f"  Qt 无障碍门控字节：{_gate_status(w['hwnd'])}")
        view = _parse_chat(nodes, w["rect"], w["title"])
        lines.append(f"  解析：opened={view.opened} 当前会话={view.chat_title!r} chat_left={view.chat_left} "
                     f"header_bottom={view.header_bottom} input_top={view.input_top} msgs={len(view.msgs)} "
                     f"sessions={len(view.sessions)} input={'有' if view.input is not None else '无'} "
                     f"send={'有' if view.send is not None else '无'}")
        for m in view.msgs[-8:]:
            lines.append(f"    消息 ({m.x},{m.y},{m.w}x{m.h}) {m.text[:50]!r}")
        if dump:
            lines.append("  --- 控件列表 ---")
            for n in nodes[:dump]:
                lines.append(f"  [{n.ctype}] {n.name[:40]!r} cls={n.cls!r} aid={n.aid!r} "
                             f"({n.left},{n.top},{n.right},{n.bottom})")
    return "\n".join(lines)


def _cli(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(prog="python -m app.wechat", description="微信文件传输助手桥（检测/发送）")
    ap.add_argument("--probe", action="store_true", help="打印微信窗口控件树摘要（排查用）")
    ap.add_argument("--dump", type=int, default=0, help="配合 --probe：列出前 N 个控件")
    ap.add_argument("--send", default="", help="发一条测试消息到文件传输助手")
    ap.add_argument("--send-file", action="append", default=[], help="把一个本地文件发到文件传输助手（可重复传多个）")
    ap.add_argument("--fix", action="store_true",
                    help="打开微信控件树：热写 Weixin.dll 无障碍门控字节（当场生效）；不行再写讲述人运行标记并提示重启微信")
    args = ap.parse_args(argv)
    from .config import Config

    cfg = Config()
    if args.fix:
        ok_gate = False
        try:
            ok_gate = hot_activate_gate(cfg, force=True)
        except Exception:  # noqa: BLE001
            log.exception("热激活控件树失败")
        if ok_gate:
            print("已热激活控件树：把 Weixin.dll 里 Qt 无障碍门控字节写为 1，当场生效、不用重启微信。")
            res = diagnose(cfg)
            print(f"当前状态：{state_label(res.get('state'))} —— {res.get('detail', '')}")
            return 0
        before = marker_get()
        ok = marker_set(1)
        after = marker_get()
        print("热激活控件树没成功（微信未运行/未登录/没开主窗口，或该版本找不到门控字节）。")
        print(f"已写入兜底的讲述人运行标记 RunningState：{before} → {after}")
        if ok and after == 1:
            print("请把微信完全退出（托盘图标右键 → 退出微信；任务管理器里确认没有 Weixin.exe 残留）"
                  "再重新打开并进入微信，之后运行 python -m app.wechat 应显示「正在监听」。")
        else:
            print('写入失败：可手动执行  reg add "HKCU\\Software\\Microsoft\\Narrator\\NoRoam" '
                  '/v RunningState /t REG_DWORD /d 1 /f  然后重启微信。')
        return 0
    if args.send:
        print(send_now(cfg, args.send))
        return 0
    if args.send_file:
        print(send_files_now(cfg, args.send_file))
        return 0
    if args.probe:
        print(_call(_op_probe, args.dump))
        return 0
    res = diagnose(cfg)
    print(f"{state_label(res.get('state'))} —— {res.get('detail')}")
    print("唤醒词：", "、".join(wake_words(cfg)))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
