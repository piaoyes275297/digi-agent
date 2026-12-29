"""微信文件传输助手桥：用 Windows UI Automation（UIA）读/发消息，轮询唤醒词指令。

工作方式：
1. 后台线程每隔约 2 秒用 UIA 读一次电脑端微信「文件传输助手」里当前可见的消息；
2. 发现新消息里含唤醒词（默认 = 名字重复两遍，如「小信小信」），把唤醒词后面的内容当指令交给主程序执行；
3. 执行结果（超长自动分段）通过 UIA 写回文件传输助手的输入框并发送。

只做界面层的读与发送：不读微信数据库、不注入进程、不修改微信文件。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import gc
import hashlib
import logging
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import winapi

log = logging.getLogger("wechat")

TARGET = "文件传输助手"
WX_EXES = ("weixin.exe", "wechat.exe")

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

# ---------------------------------------------------------------- 控件树与读屏标记
# 微信 4.x（Qt 自绘）默认不向 UI Automation 暴露控件树：窗口里只有 1 个空壳节点
# （MMUIRenderSubWindowHW），没有输入框、会话列表和消息文本，UIA 读到的是「空壳树」。
# 实测（微信 4.2.1.57）：运行中改 Windows「屏幕阅读器」标志 SPI_SETSCREENREADER 没用；
# 微信只在**启动那一刻**看当前用户的「讲述人运行标记」
#     HKCU\Software\Microsoft\Narrator\NoRoam\RunningState  (REG_DWORD)
# 是不是 1——是 1 才把控件树物化出来（mmui::MainWindow / chat_input_field / 会话项 / 消息）。
# 所以做法是：发现空壳树就把这个标记写成 1（只动当前用户，不用管理员），然后请用户把
# 微信完全退出再重新打开一次；微信重启后控件树就完整了，之后不用再动它。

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
    try:
        p = el.GetCurrentPattern(pid)
        if not p:
            return None
        return ctypes.cast(p, ctypes.POINTER(iface))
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

def _parse_chat(nodes: list[Node], rect: tuple[int, int, int, int]) -> View:
    L, T, R, B = rect
    W = max(1, R - L)
    H = max(1, B - T)
    prov_left = int(L + W * 0.32)
    top_bar = T + max(30, int(H * 0.045))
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
    if has_field and inp_name:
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
    chat_title = inp_name if has_field and inp_name else (TARGET if titles else "")

    # 消息文本：聊天区里、标题之下、输入框之上的文本控件
    msgs: list[Msg] = []
    seen: set[tuple[int, int, str]] = set()
    for n in nodes:
        if not n.name:
            continue
        if n.ctype != C_TEXT and "XTextView" not in n.cls:
            continue
        if n.left < chat_left - 2 or n.top < header_bottom - 2 or n.bottom > input_top + 4:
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
        if not nm.startswith("发送"):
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

def _ensure_open(u: _U, hwnd: int, rect: tuple[int, int, int, int], nodes: list[Node]) -> bool:
    """把微信切到「文件传输助手」会话：先 UIA 模式（不抢焦点）→ 后台点击 → 真点击。"""
    view = _parse_chat(nodes, rect)
    if view.opened:
        return True
    if not view.sessions:
        if _search_open(u, hwnd, rect):
            return True

    def opened_now() -> bool:
        try:
            ns = _collect_all(u, hwnd)
            return _parse_chat(ns, rect).opened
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


def _search_open(u: _U, hwnd: int, rect: tuple[int, int, int, int]) -> bool:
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
            if _parse_chat(ns2, rect).opened:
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


def _verify_sent(u: _U, hwnd: int, rect: tuple[int, int, int, int], chunk: str) -> bool:
    try:
        ns = _collect_all(u, hwnd)
        view = _parse_chat(ns, rect)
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
        time.sleep(0.25)
        _press_enter()
        time.sleep(0.3)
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


def _send_chunk(u: _U, hwnd: int, rect: tuple[int, int, int, int], chunk: str) -> tuple[bool, str]:
    try:
        nodes = _collect_all(u, hwnd)
    except Exception as e:  # noqa: BLE001
        return False, f"读不到微信窗口：{e}"
    view = _parse_chat(nodes, rect)
    if not view.opened:
        if not _ensure_open(u, hwnd, rect, nodes):
            return False, "没能切到「文件传输助手」会话"
        try:
            nodes = _collect_all(u, hwnd)
        except Exception as e:  # noqa: BLE001
            return False, f"读不到微信窗口：{e}"
        view = _parse_chat(nodes, rect)

    # 路线一：UIA 直接写输入框 + Invoke 发送按钮（不抢焦点、不动剪贴板）
    if view.input is not None and view.send is not None:
        try:
            vp = _cast_pattern(view.input.el, u.U.UIA_ValuePatternId, u.U.IUIAutomationValuePattern)
            if vp is not None:
                vp.SetValue(chunk)
                time.sleep(0.18)
                ip = _cast_pattern(view.send.el, u.U.UIA_InvokePatternId, u.U.IUIAutomationInvokePattern)
                if ip is not None:
                    ip.Invoke()
                    time.sleep(0.45)
                    if _verify_sent(u, hwnd, rect, chunk):
                        return True, "uia"
        except Exception as e:  # noqa: BLE001
            log.debug("UIA 发送路径失败: %s", e)

    # 路线二：前置窗口 + 剪贴板粘贴 + 回车
    try:
        if _clipboard_send(u, hwnd, rect, view, chunk):
            time.sleep(0.45)
            if _verify_sent(u, hwnd, rect, chunk):
                return True, "clipboard"
    except Exception as e:  # noqa: BLE001
        log.debug("剪贴板发送失败: %s", e)

    time.sleep(0.3)
    if _verify_sent(u, hwnd, rect, chunk):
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


def _op_send(u: _U, cfg, text: str) -> dict:
    text = (text or "").strip()
    if not text:
        return {"ok": False, "detail": "消息内容为空"}
    chunks = split_chunks(text, _cfg_num(cfg, "wechat.chunk", 1200), _cfg_num(cfg, "wechat.max_reply", 4000))
    if not chunks:
        return {"ok": False, "detail": "消息内容为空"}
    wins = _all_wechat_windows()
    if not wins:
        return {"ok": False, "detail": "没检测到电脑端微信"}
    target = None
    nodes: list[Node] = []
    restored: list[tuple[int, str]] | None = None
    for w in wins:
        hwnd = w["hwnd"]
        if not w["visible"]:
            try:
                winapi.user32.ShowWindow(wt.HWND(hwnd), 8)   # SW_SHOWNA：显示但不激活
                time.sleep(0.35)
                restored = (restored or []) + [(hwnd, "hide")]
            except Exception:
                pass
        elif w["iconic"]:
            try:
                winapi.user32.ShowWindow(wt.HWND(hwnd), 9)   # SW_RESTORE
                time.sleep(0.35)
                restored = (restored or []) + [(hwnd, "min")]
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
        if any(TARGET in n.name for n in nodes):
            target = {"hwnd": hwnd, "rect": rect}
            break
    if target is None:
        _restore_windows(restored)
        return {"ok": False, "detail": "微信未登录，或窗口里找不到「文件传输助手」"}
    hwnd, rect = target["hwnd"], target["rect"]
    try:
        if not _parse_chat(nodes, rect).opened:
            if not _ensure_open(u, hwnd, rect, nodes):
                return {"ok": False, "detail": "没能切到「文件传输助手」会话"}
        sent = 0
        for i, chunk in enumerate(chunks):
            ok, info = _send_chunk(u, hwnd, rect, chunk)
            if not ok:
                return {"ok": False, "detail": f"第 {i + 1} 条没发出去：{info}", "sent": sent}
            sent += 1
            time.sleep(0.3)
        return {"ok": True, "detail": f"已发送 {sent} 条", "sent": sent}
    finally:
        _restore_windows(restored)


# ================================================================ 扫描

def _tree_closed_detail() -> str:
    if marker_get() == 1:
        return ("微信 4.x 的控件树还没打开：读屏标记已写好，请把微信完全退出（托盘图标右键 → 退出微信）"
                "再重新打开，之后就能监听")
    return ("微信 4.x 默认不向系统暴露控件树：需要写入读屏标记，再把微信完全退出重新打开一次"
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
    main = None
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
    if main is None:
        if saw_login:
            return {"state": "logged_out", "detail": "微信还没登录（或已在其他设备下线）", "msgs": []}
        if saw_shell:
            return {"state": "tree_closed", "detail": _tree_closed_detail(), "msgs": []}
        return {"state": "not_found", "detail": "微信窗口里没找到「文件传输助手」会话", "msgs": []}
    w, nodes = main
    rect = w["rect"]
    view = _parse_chat(nodes, rect)
    if not view.opened:
        try:
            if _ensure_open(u, w["hwnd"], rect, nodes):
                nodes = _collect_all(u, w["hwnd"])
                view = _parse_chat(nodes, rect)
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
        # 空壳树（微信 4.x 没读到讲述人运行标记）：顺手把标记写好，并告诉用户要重启微信一次
        if res.get("state") == "tree_closed":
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
    """后台轮询线程：扫描「文件传输助手」的新指令并回调；同时把回发的文本发出去。"""

    def __init__(self, cfg, on_command: Callable[[str], None]):
        super().__init__(name="wechat-watch", daemon=True)
        self.cfg = cfg
        self.on_command = on_command
        self._outbox: "queue.Queue[str]" = queue.Queue()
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
            self._outbox.put(text.strip())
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
                text = self._outbox.get_nowait()
            except queue.Empty:
                break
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
    lines.append(f"讲述人运行标记 RunningState={mv!r}（1 = 微信启动时会暴露控件树；改完要重启微信才生效）")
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
        view = _parse_chat(nodes, w["rect"])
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
    ap.add_argument("--fix", action="store_true",
                    help="写入讲述人运行标记（微信 4.x 需完全退出再打开一次，控件树才会暴露）")
    args = ap.parse_args(argv)
    from .config import Config

    cfg = Config()
    if args.fix:
        before = marker_get()
        ok = marker_set(1)
        after = marker_get()
        print(f"讲述人运行标记 RunningState：{before} → {after}")
        if ok and after == 1:
            print("已写好。请把微信完全退出（托盘图标右键 → 退出微信；任务管理器里确认没有 Weixin.exe 残留）"
                  "再重新打开并进入微信，之后运行 python -m app.wechat 应显示「正在监听」。")
        else:
            print('写入失败：可手动执行  reg add "HKCU\\Software\\Microsoft\\Narrator\\NoRoam" '
                  '/v RunningState /t REG_DWORD /d 1 /f  然后重启微信。')
        return 0
    if args.send:
        print(send_now(cfg, args.send))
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
