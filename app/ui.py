"""界面：通用办公桌面 AI 数字员工 DIGI Agent —— 科幻 HUD / 沉浸剧本双风格。

中央一颗动态脑图（BrainOrb）兼作状态灯；左侧是资料库/待办/台账实时读数；
对话区支持文本、工具日志与「产出文件卡片」（点击直接打开 docx）。
"""
from __future__ import annotations

import logging
import os
import queue
import re
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import font as tkfont
from tkinter import filedialog, messagebox, ttk

from . import persona, scheduler as scheduler_mod, skills as skills_mod, updater as updater_mod, wechat as wechat_mod, winapi
from .config import DEFAULT_AGENT_NAME, DEFAULT_KB_ROOT, DEFAULT_ORG
from .orb import BrainOrb
from .tts import EDGE_VOICES, ENGINES, VOLC_VOICES

log = logging.getLogger("ui")

BG = "#04070f"
PANEL = "#070d15"
PANEL2 = "#0a121c"
LINE = "#17394b"
LINE_SOFT = "#0e2432"
TEXT = "#d6eef8"
MUTED = "#5c7d92"
DIM = "#33505f"
CYAN = "#4fe3ff"
CYAN_DEEP = "#1f6f8a"
VIOLET = "#7b61ff"
PINK = "#ff4f8b"
GREEN = "#39f5c0"
GOLD = "#ffd166"
WARN = "#ff8a6b"

BUBBLE_AI = "#081320"
BUBBLE_AI_LINE = "#153547"
BUBBLE_USER = "#0d2b3d"
BUBBLE_USER_LINE = "#2a7f9e"
CARD_BG = "#0a1d2a"
CARD_LINE = "#2a7f9e"

FONT_CANDIDATES = ["Microsoft YaHei UI", "Microsoft YaHei", "DengXian", "Segoe UI"]
MONO_CANDIDATES = ["Consolas", "Cascadia Mono", "Courier New"]


def _pick_font(root, size, weight="normal", mono=False):
    fams = set(tkfont.families(root))
    for f in (MONO_CANDIDATES if mono else FONT_CANDIDATES):
        if f in fams:
            return tkfont.Font(root=root, family=f, size=size, weight=weight)
    return tkfont.Font(root=root, family="TkDefaultFont", size=size, weight=weight)


def _mix(c1: str, c2: str, t: float) -> str:
    a = tuple(int(c1[i:i + 2], 16) for i in (1, 3, 5))
    b = tuple(int(c2[i:i + 2], 16) for i in (1, 3, 5))
    return "#%02x%02x%02x" % tuple(int(a[k] + (b[k] - a[k]) * t) for k in range(3))


def _sp(text: str, gap: str = " ") -> str:
    return gap.join(text)


def round_rect(cv: tk.Canvas, x1, y1, x2, y2, r, **kw):
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    pts = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]
    return cv.create_polygon(pts, smooth=True, **kw)


def draw_skill_icon(cv: tk.Canvas, x: float, y: float, color: str, size: float = 14, tags=()):
    """在 Canvas 上画一个技能小图标（魔法棒 + 两颗星光），(x, y) 为 14×14 的左上角。"""
    s = size / 14.0
    cv.create_line(x + 1.5 * s, y + 12.5 * s, x + 9.2 * s, y + 4.8 * s, fill=color,
                   width=max(1.6, 1.9 * s), capstyle="round", tags=tags)
    cv.create_polygon(
        x + 10.8 * s, y + 0.8 * s, x + 11.8 * s, y + 3.1 * s, x + 14.1 * s, y + 4.1 * s,
        x + 11.8 * s, y + 5.1 * s, x + 10.8 * s, y + 7.4 * s, x + 9.8 * s, y + 5.1 * s,
        x + 7.5 * s, y + 4.1 * s, x + 9.8 * s, y + 3.1 * s,
        fill=color, outline="", tags=tags)
    cv.create_polygon(
        x + 12.4 * s, y + 9.4 * s, x + 12.9 * s, y + 10.4 * s, x + 13.9 * s, y + 10.9 * s,
        x + 12.9 * s, y + 11.4 * s, x + 12.4 * s, y + 12.4 * s, x + 11.9 * s, y + 11.4 * s,
        x + 10.9 * s, y + 10.9 * s, x + 11.9 * s, y + 10.4 * s,
        fill=color, outline="", tags=tags)


def fit_skill_name(name: str, font, max_w: int) -> str:
    name = " ".join(str(name or "").split())
    if font.measure(name) <= max_w:
        return name
    out = name
    while out and font.measure(out + "…") > max_w:
        out = out[:-1]
    return (out + "…") if out else "…"


class ChatView(tk.Frame):
    """对话区：hud = 气泡 + 卡片；script = 剧本式居中。"""

    def __init__(self, master, app, style: str = "hud"):
        super().__init__(master, bg=BG)
        self.app = app
        self.style = style
        self.font = app.font_body
        self.font_small = app.font_small
        self.canvas = tk.Canvas(self, bg=BG, highlightthickness=0, bd=0)
        self.vbar = tk.Scrollbar(
            self, orient="vertical", command=self.canvas.yview, width=6,
            bg="#12293a", troughcolor=BG, activebackground="#1c4560",
            relief="flat", borderwidth=0, elementborderwidth=0, highlightthickness=0,
        )
        self.canvas.configure(yscrollcommand=self.vbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.vbar.pack(side="right", fill="y")
        self.messages: list[tuple[str, object]] = []
        self._typing = False
        self._last_w = 0
        self._relayout_job = None
        self._card_seq = 0
        self.canvas.bind("<Configure>", self._on_resize)
        self.canvas.bind("<Enter>", lambda e: self.canvas.bind_all("<MouseWheel>", self._wheel))
        self.canvas.bind("<Leave>", lambda e: self.canvas.unbind_all("<MouseWheel>"))
        self._rows: list[dict] = []
        self._texts: dict[int, str] = {}
        self._sel = None
        self._sel_anchor = None
        self._dragging = False
        self.canvas.bind("<Button-1>", self._sel_start)
        self.canvas.bind("<B1-Motion>", self._sel_drag)
        self.canvas.bind("<ButtonRelease-1>", self._sel_end)
        self.canvas.bind("<Button-3>", self._chat_menu)

    def add(self, role: str, text: str) -> None:
        if role == "assistant":
            text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
            text = re.sub(r"(?m)^#{1,6}\s*", "", text)
            text = text.replace("`", "")
        self.messages.append((role, text))
        self._render()
        self._follow()

    def add_line(self, text: str) -> None:
        self.messages.append(("awake", text))
        self._render()
        self._follow()

    def add_note(self, text: str) -> None:
        self.messages.append(("note", text))
        self._render()
        self._follow()

    def add_card(self, title: str, sub: str, path: str) -> None:
        self.messages.append(("card", {"title": title, "sub": sub, "path": path}))
        self._render()
        self._follow()

    def add_skill(self, name: str, sid: str = "") -> None:
        """插入一条「使用技能」胶囊标识（图标 + 技能名）。"""
        name = str(name or "").strip()
        if not name:
            return
        self.messages.append(("skill", {"name": name, "id": str(sid or "")}))
        self._render()
        self._follow()

    def _skill_pill_w(self, name: str, max_w: int) -> int:
        nm = fit_skill_name(name, self.font_small, max_w)
        return 9 + 15 + 6 + self.font_small.measure(nm) + 13

    def _skill_pill(self, cv, x: float, y: float, name: str, max_w: int) -> int:
        nm = fit_skill_name(name, self.font_small, max_w)
        pw = 9 + 15 + 6 + self.font_small.measure(nm) + 13
        round_rect(cv, x, y, x + pw, y + 26, 13, fill="#0b2a3a", outline="#2a7f9e")
        draw_skill_icon(cv, x + 9, y + 6, CYAN, 14)
        cv.create_text(x + 30, y + 13, text=nm, anchor="w", fill="#c9f1ff", font=self.font_small)
        return pw

    def _follow(self) -> None:
        """新消息进来后滚到底（延后一拍，等 Tk 重算 scrollregion）。"""
        try:
            self.after(40, lambda: self.canvas.yview_moveto(1.0))
        except Exception:
            pass

    def clear(self) -> None:
        self.messages.clear()
        self._render()

    def set_typing(self, on: bool) -> None:
        self._typing = on
        self._render()

    def _wheel(self, event):
        self.canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _on_resize(self, event):
        if abs(event.width - self._last_w) > 8:
            self._last_w = event.width
            if self._relayout_job:
                self.after_cancel(self._relayout_job)
            self._relayout_job = self.after(90, self._render)

    def _wrap_spans(self, text: str, font: tkfont.Font, maxw: int) -> list[tuple[str, int, int]]:
        """折行并记下每行对应原文的 [start, end) 下标，供选中 / 复制还原原文。"""
        out: list[tuple[str, int, int]] = []
        pos = 0
        for para in text.split("\n"):
            if not para:
                out.append(("", pos, pos))
                pos += 1
                continue
            cur = ""
            start = pos
            i = 0
            n = len(para)
            while i < n:
                ch = para[i]
                if font.measure(cur + ch) <= maxw:
                    cur += ch
                    i += 1
                    continue
                if ch.isascii() and (ch.isalnum() or ch in ".,!?"):
                    idx = cur.rfind(" ")
                    if idx > len(cur) * 0.4:
                        out.append((cur[:idx], start, start + idx))
                        start = start + idx + 1
                        cur = cur[idx + 1:] + ch
                        i += 1
                        continue
                out.append((cur, start, start + len(cur)))
                start += len(cur)
                cur = ch
                i += 1
            out.append((cur, start, start + len(cur)))
            pos += n + 1
        return out

    def _wrap(self, text: str, font: tkfont.Font, maxw: int) -> list[str]:
        return [ln for ln, _s, _e in self._wrap_spans(text, font, maxw)]

    def _open_card(self, path: str) -> None:
        try:
            if path and os.path.exists(path):
                os.startfile(path)
            else:
                messagebox.showinfo("文件不存在", f"找不到产出文件：\n{path}", parent=self)
        except Exception as e:  # noqa: BLE001
            messagebox.showinfo("打不开", f"{e}\n{path}", parent=self)

    # ------------------------------------------------------------ 选择与复制

    def selection_text(self) -> str:
        """当前拖选的文字（还原成消息原文，跨折行 / 跨消息）。"""
        if not self._sel or not self._rows:
            return ""
        (a, ac), (b, bc) = self._sel
        if (a, ac) > (b, bc):
            a, ac, b, bc = b, bc, a, ac
        out: list[str] = []
        cur_msg = None
        buf = ""
        for i in range(a, min(b, len(self._rows) - 1) + 1):
            r = self._rows[i]
            src = self._texts.get(r["msg"], "")
            s = r["start"] + (ac if i == a else 0)
            e = r["start"] + (bc if i == b else len(r["text"]))
            s = max(r["start"], min(s, r["end"]))
            e = max(r["start"], min(e, r["end"]))
            piece = src[s:e]
            if r["msg"] != cur_msg:
                if cur_msg is not None:
                    out.append(buf)
                cur_msg = r["msg"]
                buf = piece
            else:
                buf += piece
        if cur_msg is not None:
            out.append(buf)
        return "\n".join(out)

    def _to_clipboard(self, text: str) -> str:
        if text:
            try:
                self.app.root.clipboard_clear()
                self.app.root.clipboard_append(text)
            except Exception:
                pass
        return text

    def copy_selection(self) -> str:
        return self._to_clipboard(self.selection_text())

    def copy_message(self, idx: int) -> str:
        return self._to_clipboard(str(self._texts.get(idx, "")))

    def copy_all(self) -> str:
        parts = [str(self._texts[k]) for k in sorted(self._texts) if self._texts.get(k)]
        return self._to_clipboard("\n\n".join(parts))

    def select_all(self) -> None:
        if not self._rows:
            return
        last = self._rows[-1]
        self._sel = ((0, 0), (len(self._rows) - 1, len(last["text"])))
        self._paint_sel()

    def _hit(self, cx: float, cy: float):
        """画布坐标 -> (行下标, 列号)；点在行外时取纵向最近的一行。"""
        if not self._rows:
            return None
        idx = 0
        best = None
        for i, r in enumerate(self._rows):
            if r["y"] <= cy < r["y"] + r["h"]:
                idx = i
                best = 0
                break
            d = min(abs(cy - r["y"]), abs(cy - (r["y"] + r["h"])))
            if best is None or d < best:
                best = d
                idx = i
        r = self._rows[idx]
        target = cx - r["x"]
        acc = 0.0
        col = 0
        for ch in r["text"]:
            w = r["font"].measure(ch)
            if target < acc + w / 2:
                break
            acc += w
            col += 1
        return idx, col

    def _sel_start(self, event):
        try:
            self.canvas.focus_set()
        except Exception:
            pass
        hit = self._hit(event.x, event.y)
        self._sel_anchor = hit
        self._dragging = bool(hit)
        self._sel = None
        self.canvas.delete("selhl")

    def _sel_drag(self, event):
        if not self._dragging or not self._sel_anchor or not self._rows:
            return
        hit = self._hit(event.x, event.y)
        if hit is None:
            return
        a, b = self._sel_anchor, hit
        if a > b:
            a, b = b, a
        self._sel = (a, b)
        self._paint_sel()

    def _sel_end(self, event):
        self._dragging = False

    def _paint_sel(self) -> None:
        cv = self.canvas
        cv.delete("selhl")
        if not self._sel or not self._rows:
            return
        (a, ac), (b, bc) = self._sel
        if (a, ac) > (b, bc):
            a, ac, b, bc = b, bc, a, ac
        for i in range(a, min(b, len(self._rows) - 1) + 1):
            r = self._rows[i]
            ln = r["text"]
            c1 = ac if i == a else 0
            c2 = bc if i == b else len(ln)
            c1 = max(0, min(c1, len(ln)))
            c2 = max(0, min(c2, len(ln)))
            if i == a == b and c2 <= c1:
                continue
            x1 = r["x"] + r["font"].measure(ln[:c1])
            x2 = r["x"] + r["font"].measure(ln[:c2])
            if x2 - x1 < 4:
                x2 = x1 + 4
            cv.create_rectangle(x1, r["y"], x2, r["y"] + r["h"], fill="#2aa8d8", outline="",
                                stipple="gray50", tags="selhl")

    def _chat_menu(self, event):
        m = tk.Menu(self, tearoff=0, bg=PANEL2, fg=TEXT,
                    activebackground=CYAN_DEEP, activeforeground="#eafcff", bd=0)
        sel = self.selection_text()
        hit = self._hit(event.x, event.y)
        if sel:
            m.add_command(label="复制选中内容", command=self.copy_selection)
        if hit:
            msg_idx = self._rows[hit[0]]["msg"]
            m.add_command(label="复制这条消息", command=lambda i=msg_idx: self.copy_message(i))
        m.add_command(label="复制全部对话", command=self.copy_all)
        m.add_command(label="全选对话", command=self.select_all)
        m.add_separator()
        m.add_command(label="清空对话", command=lambda: self.app.clear_chat())
        m.add_command(label="设置", command=lambda: self.app.open_settings())
        m.add_command(label="退出", command=lambda: self.app.quit())
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()
        return "break"

    # ------------------------------------------------------------ 剧本式

    def _render_script(self) -> None:
        cv = self.canvas
        try:
            at_bottom = cv.yview()[1] > 0.97
        except Exception:
            at_bottom = True
        cv.delete("all")
        self._rows = []
        self._texts = {}
        self._sel = None
        w = max(cv.winfo_width(), 200)
        col = min(int(w * 0.76), int(660 * self.app.scale))
        y = 24
        for idx, (role, payload) in enumerate(self.messages):
            if role == "note":
                for ln in self._wrap(str(payload), self.font_small, col):
                    cv.create_text(w / 2, y, text=ln, anchor="n", fill="#2f4b5b", font=self.font_small)
                    y += self.font_small.metrics("linespace") + 3
                y += 8
                continue
            if role == "card":
                cw = min(col, int(380 * self.app.scale))
                x1, x2 = w / 2 - cw / 2, w / 2 + cw / 2
                ch = int(64 * self.app.scale)
                tag = f"card{idx}"
                round_rect(cv, x1, y, x2, y + ch, 12, fill=CARD_BG, outline=CARD_LINE, tags=(tag,))
                cv.create_text(x1 + 16, y + 16, text="▤", anchor="nw", fill=CYAN, font=self.app.font_title, tags=(tag,))
                title = str(payload.get("title", "产出文件"))
                if self.app.font_body.measure(title) > cw - 60:
                    title = title[:20] + "…"
                cv.create_text(x1 + 42, y + 12, text=title, anchor="nw", fill=TEXT, font=self.app.font_body, tags=(tag,))
                sub = str(payload.get("sub", ""))
                cv.create_text(x1 + 42, y + 36, text=sub + "  ·  点击打开 ↗", anchor="nw", fill=CYAN_DEEP,
                               font=self.font_small, tags=(tag,))
                cv.tag_bind(tag, "<Button-1>", lambda e, p=payload.get("path", ""): self._open_card(p))
                y += ch + 20
                continue
            if role == "skill":
                nm = str((payload or {}).get("name", "")) if isinstance(payload, dict) else str(payload)
                pw = self._skill_pill_w(nm, int(col * 0.7))
                self._skill_pill(cv, w / 2 - pw / 2, y, nm, int(col * 0.7))
                y += 26 + 16
                continue
            is_user = role == "user"
            font = self.app.font_user if is_user else self.app.font_ai
            fill = "#7d94a6" if is_user else "#e9f7fe"
            self._texts[idx] = str(payload)
            for ln, st, en in self._wrap_spans(str(payload), font, col):
                cv.create_text(w / 2, y, text=ln, anchor="n", fill=fill, font=font)
                self._rows.append({"msg": idx, "text": ln, "start": st, "end": en,
                                   "x": w / 2 - font.measure(ln) / 2, "y": y,
                                   "h": font.metrics("linespace"), "font": font})
                y += font.metrics("linespace") + 7
            if role == "assistant":
                y += 4
                cv.create_text(w / 2, y, text=f"{self.app.agent_name} · 刚刚", anchor="n",
                               fill="#2b4553", font=self.font_small)
                y += 18
            y += 26 if role != "awake" else 14
        if self._typing:
            cv.create_text(w / 2, y, text="· · ·", anchor="n", fill="#3d5f72", font=self.app.font_ai)
            y += 34
        cv.configure(scrollregion=(0, 0, w, y + 24))
        if at_bottom:
            cv.yview_moveto(1.0)

    # ------------------------------------------------------------ 气泡式 HUD

    def _render(self) -> None:
        if self.style == "script":
            self._render_script()
            return
        cv = self.canvas
        try:
            at_bottom = cv.yview()[1] > 0.97
        except Exception:
            at_bottom = True
        cv.delete("all")
        self._rows = []
        self._texts = {}
        self._sel = None
        w = max(cv.winfo_width(), 120)
        if w <= 120:
            w = 420
        maxw = max(200, int(w * 0.80))
        pad = 13
        gap = 10
        y = 14
        line = self.font.metrics("linespace")
        cv.create_line(20, 6, 20, 4000, fill="#0b1b26", width=1)

        for idx, (role, payload) in enumerate(self.messages):
            if role == "note":
                lines = self._wrap(str(payload), self.font_small, int(w * 0.86))
                cv.create_text(34, y + 1, text="▸", anchor="nw", fill=CYAN_DEEP, font=self.font_small)
                for ln in lines:
                    cv.create_text(46, y, text=ln, anchor="nw", fill=MUTED, font=self.font_small)
                    y += self.font_small.metrics("linespace") + 1
                y += gap - 2
                continue
            if role == "card":
                cw = min(maxw, int(390 * self.app.scale))
                x1 = 50
                ch = 62
                tag = f"card{idx}"
                round_rect(cv, x1, y, x1 + cw, y + ch, 10, fill=CARD_BG, outline=CARD_LINE, tags=(tag,))
                cv.create_line(x1, y + 10, x1, y + ch - 10, fill=CYAN, width=2, tags=(tag,))
                cv.create_text(x1 + 16, y + 14, text="▤", anchor="nw", fill=CYAN, font=self.app.font_title, tags=(tag,))
                title = str(payload.get("title", "产出文件"))
                if self.app.font_body.measure(title) > cw - 70:
                    title = title[:20] + "…"
                cv.create_text(x1 + 42, y + 11, text=title, anchor="nw", fill=TEXT, font=self.app.font_body, tags=(tag,))
                cv.create_text(x1 + 42, y + 35, text=str(payload.get("sub", "")) + "  ·  点击打开 ↗",
                               anchor="nw", fill=CYAN_DEEP, font=self.font_small, tags=(tag,))
                cv.tag_bind(tag, "<Button-1>", lambda e, p=payload.get("path", ""): self._open_card(p))
                y += ch + gap
                continue
            if role == "skill":
                nm = str((payload or {}).get("name", "")) if isinstance(payload, dict) else str(payload)
                self._skill_pill(cv, 48, y, nm, int(maxw * 0.62))
                y += 26 + gap - 2
                continue
            is_user = role == "user"
            text = str(payload)
            self._texts[idx] = text
            avail = maxw - 2 * pad
            spans = self._wrap_spans(text, self.font, avail)
            lines = [s[0] for s in spans]
            tw = max((self.font.measure(l) for l in lines), default=10)
            th = len(lines) * line
            bw, bh = tw + 2 * pad, th + 2 * pad - 4
            if is_user:
                x2 = w - 16
                x1 = x2 - bw
                round_rect(cv, x1, y, x2, y + bh, 15, fill=BUBBLE_USER, outline=BUBBLE_USER_LINE)
                cv.create_text(x1 + pad, y + pad - 2, text="\n".join(lines), anchor="nw", fill="#eafcff", font=self.font)
            else:
                cx, cy = 20 + 12, y + 12
                cv.create_oval(cx - 12, cy - 12, cx + 12, cy + 12, outline=CYAN_DEEP, fill="#0a1c2a")
                cv.create_text(cx, cy, text=self.app.agent_name[:1], fill=CYAN, font=self.app.font_avatar)
                x1 = 20 + 28
                x2 = x1 + bw
                round_rect(cv, x1, y, x2, y + bh, 15, fill=BUBBLE_AI, outline=BUBBLE_AI_LINE)
                cv.create_text(x1 + pad, y + pad - 2, text="\n".join(lines), anchor="nw", fill=TEXT, font=self.font)
            for i, (ln, st, en) in enumerate(spans):
                self._rows.append({"msg": idx, "text": ln, "start": st, "end": en,
                                   "x": x1 + pad, "y": y + pad - 2 + i * line, "h": line, "font": self.font})
            y += bh + gap
        if self._typing:
            x1 = 20 + 28
            round_rect(cv, x1, y, x1 + 76, y + 32, 15, fill=BUBBLE_AI, outline=BUBBLE_AI_LINE)
            cv.create_text(x1 + 38, y + 16, text="▍▍▍", fill=CYAN_DEEP, font=self.font_small)
            y += 32 + gap
        cv.configure(scrollregion=(0, 0, w, y + 12))
        if at_bottom:
            cv.yview_moveto(1.0)


class AgentApp:
    def __init__(self, root: tk.Tk, config, speaker, listener, brain, kb=None, desk=None, pkb=None):
        self.root = root
        self.cfg = config
        self.speaker = speaker
        self.listener = listener
        self.brain = brain
        self.kb = kb
        self.pkb = pkb if pkb is not None else getattr(brain, "pkb", None)
        self.desk = desk or getattr(brain, "desk", None)
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self.listening = False
        self.wx = None
        self._wx_reply_pending = False
        self._wx_pending: list[str] = []
        self._input_skill: dict | None = None   # 输入框里已选中的技能（@ 选出来的）
        self._round_skill: str = ""             # 本轮已显示过徽章的技能 id（避免重复）
        self._wx_reply_prefix = ""
        self._sched_pending: list[dict] = []
        self._settings_wx_cb = None
        self.awake_stop = threading.Event()
        self._awake_var = tk.IntVar(value=1 if config.get("awakening.every_time", False) else 0)
        self.agent_name = config.get("agent_name", DEFAULT_AGENT_NAME) or DEFAULT_AGENT_NAME
        self.mode = (config.get("ui.mode", "hud") or "hud").lower()
        if self.mode not in ("hud", "script"):
            self.mode = "hud"
        self.scale = winapi.dpi_scale(root)
        try:
            root.tk.call("tk", "scaling", self.scale * 96.0 / 72.0)
        except Exception:
            pass

        self.font_title = _pick_font(root, 13, "bold")
        self.font_body = _pick_font(root, 10)
        self.font_small = _pick_font(root, 8)
        self.font_tiny = _pick_font(root, 7, mono=True)
        self.font_avatar = _pick_font(root, 9, "bold")
        self.font_btn = _pick_font(root, 10)
        self.font_mono = _pick_font(root, 8, mono=True)
        self.font_ai = _pick_font(root, 11)
        self.font_user = _pick_font(root, 10)
        fams = set(tkfont.families(root))
        self.icon_font = (tkfont.Font(root=root, family="Segoe MDL2 Assets", size=11)
                          if "Segoe MDL2 Assets" in fams else None)
        self._style_combo()

        root.title(f"{self.agent_name} · DIGI Agent")
        self._set_icon()
        self._place_window()
        root.configure(bg=BG)
        if config.get("ui.always_on_top", False):
            root.attributes("-topmost", True)

        self._hud_state = "idle"
        if self.mode == "script":
            self._build_script_orb()
            self._build_input(script=True)
            self._build_chips()
            self._build_chat()
        else:
            self._build_header()
            self._build_input()
            self._build_chips()
            self._build_chat()
        self._bind_keys()
        self._apply_tts_state()
        self.set_status("待命中")
        self.refresh_stats()

        self.speaker.on_state = lambda s: self.q.put(("speaking", s == "speaking"))
        self.speaker.on_error = lambda msg: self.q.put(("error", f"🔈 {msg}"))
        self.brain.on_tool = lambda n, a: self.q.put(("tool", n, a))
        self._poll()
        self._update_checking = False
        self._restart_pending = False
        self._start_wechat_watch()
        self.root.after(6000, self._tick_schedule)
        if self.cfg.get("update.enabled", True):
            self.root.after(3000, lambda: self._start_update_check(auto=True))

    # ------------------------------------------------------------ 窗口

    def _place_window(self) -> None:
        root = self.root
        wx, wy, ww, wh = winapi.work_area()
        if ww < 400:
            ww, wh = root.winfo_screenwidth(), root.winfo_screenheight()
        w = int(min(500 * self.scale, ww * 0.48))
        h = int(min(820 * self.scale, wh - 40))
        x, y = wx + ww - w - 30, wy + wh - h - 16
        geo = self.cfg.get("ui.geometry", "") or ""
        if "+" in geo:
            try:
                size, gx, gy = geo.split("+")[:3]
                gw, gh = (int(v) for v in size.split("x"))
                if 360 <= gw <= ww and 500 <= gh <= wh - 16:
                    w, h, x, y = gw, gh, int(gx), int(gy)
            except Exception:
                pass
        x, y = max(wx, min(x, wx + ww - w)), max(wy, min(y, wy + wh - h))
        root.geometry(f"{w}x{h}+{x}+{y}")
        root.minsize(int(w * 0.82), int(h * 0.62))
        self.win_w, self.win_h = w, h

    def _save_geometry(self) -> None:
        try:
            self.cfg.set("ui.geometry", self.root.winfo_geometry())
        except Exception:
            pass

    def _set_icon(self) -> None:
        base = Path(__file__).resolve().parent.parent / "assets"
        ico = base / "icon.ico"
        png = base / "icon.png"
        # Windows 优先用多尺寸 .ico（任务栏/标题栏小图标更清晰）；不行再退回 PNG
        if ico.exists():
            try:
                self.root.iconbitmap(str(ico))
                return
            except Exception:
                pass
        if not png.exists():
            return
        try:
            self._icon_img = tk.PhotoImage(file=str(png))
            self.root.iconphoto(True, self._icon_img)
        except Exception:
            pass

    def _style_combo(self) -> None:
        try:
            st = ttk.Style(self.root)
            st.theme_use("clam")
            st.configure(
                "TCombobox", fieldbackground="#0a1622", background="#0e1e2b",
                foreground=TEXT, arrowcolor=CYAN, bordercolor=LINE,
                lightcolor=LINE, darkcolor=LINE, insertcolor=CYAN,
                selectbackground="#12303f", selectforeground=TEXT, padding=3,
            )
            st.map("TCombobox", fieldbackground=[("readonly", "#0a1622")],
                   foreground=[("readonly", TEXT)], background=[("active", "#12303f")])
            for opt, val in (
                ("*TCombobox*Listbox.background", "#0a1622"),
                ("*TCombobox*Listbox.foreground", TEXT),
                ("*TCombobox*Listbox.selectBackground", CYAN_DEEP),
                ("*TCombobox*Listbox.selectForeground", "#eafcff"),
            ):
                self.root.option_add(opt, val)
        except Exception:
            pass

    # ------------------------------------------------------------ 沉浸式

    def _build_script_orb(self) -> None:
        top = tk.Frame(self.root, bg=BG, height=int(258 * self.scale))
        top.pack(fill="x")
        top.pack_propagate(False)
        self.orb_size = int(min(208 * self.scale, 240))
        self.orb = BrainOrb(top, size=self.orb_size, bg=BG, count=900,
                            interval=140 if self.cfg.get("ui.orb_low_power", False) else 70)
        self.orb.place(relx=0.5, y=int(12 * self.scale), anchor="n")
        self.orb.start()
        self.status = tk.Label(top, text="待命中", bg=BG, fg="#2b4553", font=self.font_tiny)
        self.status.place(relx=0.5, y=int(12 * self.scale) + self.orb_size + 2, anchor="n")
        self.sub_status = tk.Label(top, text="", bg=BG, fg="#1d3b4a", font=self.font_tiny)
        self.sub_status.place(relx=0.5, y=int(12 * self.scale) + self.orb_size + 20, anchor="n")

        box = tk.Frame(top, bg=BG)
        box.place(relx=1.0, x=-10, y=8, anchor="ne")
        self.btn_speak = self._icon_button(box, "\uE767", "声音", self.toggle_mute, bg=BG)
        self.btn_speak.pack(side="right", padx=2)
        self.btn_pin = self._icon_button(box, "\uE718", "置顶", self.toggle_top, bg=BG)
        self.btn_pin.pack(side="right", padx=2)
        self.btn_gear = self._icon_button(box, "\uE713", "设置", self.open_settings, bg=BG)
        self.btn_gear.pack(side="right", padx=2)

    def _build_chips(self) -> None:
        bar = tk.Frame(self.root, bg=BG)
        bar.pack(side="bottom", fill="x", padx=(22, 18), pady=(0, 2))
        items = [
            ("今日简报", lambda: self.send("今日工作简报")),
            ("查资料", lambda: self._prefill("查一下 ")),
            ("写材料", lambda: self._prefill("写一份关于开展")),
            ("记台账", lambda: self._prefill("记台账：")),
            ("待办", lambda: self.send("我的待办")),
        ]
        self._chips = []
        for label, cmd in items:
            b = tk.Label(bar, text=f" {label} ", bg="#081724", fg="#6fb9d4", font=self.font_small,
                         cursor="hand2", padx=6, pady=2, highlightthickness=1,
                         highlightbackground="#123142", highlightcolor=CYAN)
            b.pack(side="left", padx=(0, 6))
            b.bind("<Button-1>", lambda e, c=cmd: c())
            b.bind("<Enter>", lambda e, w=b: w.configure(bg="#0e2a3d", fg=CYAN))
            b.bind("<Leave>", lambda e, w=b: w.configure(bg="#081724", fg="#6fb9d4"))
            self._chips.append(b)

    def _build_script_input(self) -> None:
        pass

    # ------------------------------------------------------------ HUD 头部

    def _build_header(self) -> None:
        hud_h = int(292 * self.scale)
        self.header = tk.Frame(self.root, bg=BG, height=hud_h)
        self.header.pack(fill="x")
        self.header.pack_propagate(False)
        self.hud = tk.Canvas(self.header, bg=BG, highlightthickness=0, bd=0)
        self.hud.pack(fill="both", expand=True)

        self.orb_size = int(min(hud_h * 0.66, 232 * self.scale))
        self.orb = BrainOrb(self.hud, size=self.orb_size, bg=BG, count=900,
                            interval=140 if self.cfg.get("ui.orb_low_power", False) else 70)
        self.hud.create_window(0, 0, window=self.orb, anchor="nw", tags=("orb",))
        self.orb.start()

        self.hud.create_text(22, 20, text=self.agent_name, anchor="nw", fill=TEXT,
                             font=self.font_title, tags=("name",))
        self.hud.create_text(24, 46, text=_sp("DIGI Agent · 数字员工"), anchor="nw",
                             fill=CYAN_DEEP, font=self.font_tiny, tags=("sys",))
        # 左侧实时读数
        self.hud.create_text(24, 78, text=_sp("ARCHIVE 资料库"), anchor="nw", fill=DIM, font=self.font_tiny, tags=("l1",))
        self.hud.create_text(24, 94, text="—", anchor="nw", fill=CYAN, font=self.font_title, tags=("stat_files",))
        self.hud.create_text(24, 118, text="", anchor="nw", fill=MUTED, font=self.font_small, tags=("stat_docs",))
        self.hud.create_text(24, 148, text=_sp("TODOS 待办"), anchor="nw", fill=DIM, font=self.font_tiny, tags=("l2",))
        self.hud.create_text(24, 164, text="—", anchor="nw", fill=GOLD, font=self.font_title, tags=("stat_todos",))
        self.hud.create_text(24, 190, text=_sp("LEDGER 台账"), anchor="nw", fill=DIM, font=self.font_tiny, tags=("l3",))
        self.hud.create_text(24, 206, text="—", anchor="nw", fill=GREEN, font=self.font_title, tags=("stat_ledger",))

        self.hud.create_text(24, hud_h - 54, text=_sp("STATUS"), anchor="nw", fill=DIM, font=self.font_tiny,
                             tags=("st_label",))
        self.status_dot = self.hud.create_oval(24, hud_h - 34, 30, hud_h - 28, fill=GREEN, outline="",
                                               tags=("dot",))
        self.status = self.hud.create_text(36, hud_h - 37, text="待命中", anchor="nw", fill=CYAN,
                                           font=self.font_small, tags=("st",))
        self.engine_label = self.hud.create_text(0, 0, text="", anchor="nw", fill=DIM, font=self.font_tiny,
                                                 tags=("eng",))
        self.kb_label = self.hud.create_text(0, 0, text="", anchor="nw", fill=GREEN, font=self.font_tiny,
                                             tags=("kbl",))
        self.hud.bind("<Configure>", self._layout_hud)
        engine = {"edge": "EDGE", "volc": "DOUBAO", "sapi": "SAPI"}.get(
            self.cfg.get("voice.engine", "edge"), "EDGE")
        self._engine_text = _sp(f"VOICE {engine}")

        self.btns = tk.Frame(self.header, bg=PANEL)
        self.btns.place(relx=1.0, x=-16, y=16, anchor="ne")
        self.btn_speak = self._icon_button(self.btns, "\uE767", "声音", self.toggle_mute)
        self.btn_speak.pack(side="right", padx=3)
        self.btn_pin = self._icon_button(self.btns, "\uE718", "置顶", self.toggle_top)
        self.btn_pin.pack(side="right", padx=3)
        self.btn_gear = self._icon_button(self.btns, "\uE713", "设置", self.open_settings)
        self.btn_gear.pack(side="right", padx=3)

    def _layout_hud(self, event=None) -> None:
        w = self.hud.winfo_width() or self.win_w
        h = self.hud.winfo_height() or int(292 * self.scale)
        if w < 50:
            return
        self.hud.delete("bg")
        m, ln = 12, 16
        for (x, y, dx, dy) in ((m, m, 1, 1), (w - m, m, -1, 1), (m, h - m, 1, -1), (w - m, h - m, -1, -1)):
            self.hud.create_line(x, y, x + ln * dx, y, fill=LINE, tags="bg")
            self.hud.create_line(x, y, x, y + ln * dy, fill=LINE, tags="bg")
        for i in range(0, int(w) - 40, 14):
            self.hud.create_line(24 + i, h - 14, 24 + i, h - 10, fill="#10222e", tags="bg")
        self.hud.create_line(0, h - 1, w, h - 1, fill="#0c1f2b", tags="bg")
        self.hud.tag_lower("bg")
        ox = (w - self.orb_size) // 2 + int(w * 0.05)
        oy = max(44, int(h * 0.5 - self.orb_size * 0.52))
        self.hud.coords("orb", ox, oy)
        self.hud.coords("st_label", 24, h - 62)
        self.hud.coords("dot", 24, h - 40, 30, h - 34)
        self.hud.coords("st", 36, h - 43)
        self.hud.coords("eng", w - 22, h - 43)
        self.hud.itemconfigure("eng", text=self._engine_text, anchor="ne")
        self.hud.coords("kbl", w - 22, h - 60)
        self.hud.itemconfigure("kbl", anchor="ne")

    def _icon_button(self, master, symbol, fallback, cmd, bg=None):
        base = bg or PANEL2
        if self.icon_font:
            b = tk.Label(master, text=symbol, bg=base, fg=MUTED, font=self.icon_font,
                         width=2, height=1, cursor="hand2")
        else:
            b = tk.Label(master, text=fallback, bg=base, fg=MUTED, font=self.font_small,
                         width=3, height=1, cursor="hand2")
        b.bind("<Button-1>", lambda e: cmd())
        b.bind("<Enter>", lambda e: b.configure(bg=("#12303f" if bg is None else base), fg=CYAN))
        b.bind("<Leave>", lambda e: b.configure(bg=base, fg=MUTED))
        return b

    # ------------------------------------------------------------ 聊天/输入

    def _build_chat(self) -> None:
        wrap = tk.Frame(self.root, bg=BG)
        if self.mode == "script":
            wrap.pack(fill="both", expand=True, padx=(10, 4), pady=(0, 0))
        else:
            wrap.pack(fill="both", expand=True, padx=(4, 2), pady=(2, 0))
        self.chat = ChatView(wrap, self, style=self.mode)
        self.chat.pack(fill="both", expand=True)

    def _build_input(self, script: bool = False) -> None:
        self._mic_bg = PANEL2
        if script:
            bar = tk.Frame(self.root, bg=BG)
            bar.pack(side="bottom", fill="x", padx=int(30 * self.scale), pady=(0, 14))
            tk.Frame(bar, bg="#0d2230", height=1).pack(fill="x")
            row = tk.Frame(bar, bg=BG)
            row.pack(fill="x", pady=(6, 0))
            self.mic = tk.Label(row, text="\uE720" if self.icon_font else "说", bg=BG, fg=CYAN_DEEP,
                                font=self.icon_font or self.font_small, cursor="hand2")
            self.mic.pack(side="right", padx=(10, 6))
            self.mic.bind("<Button-1>", lambda e: self.toggle_mic())
            self.send_btn = tk.Label(row, text="↑", bg=BG, fg=CYAN_DEEP, font=self.font_title, cursor="hand2")
            self.send_btn.pack(side="right", padx=(0, 2))
            self.send_btn.bind("<Button-1>", lambda e: self.send())
            self.script_chip = tk.Label(row, text="", bg="#0b2a3a", fg="#c9f1ff", font=self.font_small,
                                        padx=10, pady=2)
            self.entry = tk.Entry(row, bg=BG, fg=TEXT, insertbackground=CYAN, relief="flat",
                                  font=self.font_ai, bd=0, highlightthickness=0, disabledbackground=BG)
            self.entry.pack(side="left", fill="x", expand=True, ipady=3)
            self.entry.bind("<Return>", lambda e: self.send())
            self.entry.bind("<Key>", self._entry_key)
            self.entry.bind("<FocusIn>", self._entry_focus_in)
            self.entry.bind("<FocusOut>", self._entry_focus_out)
            self.entry.bind("<Button-3>", self._entry_menu)
            self.entry.bind("<<Paste>>", self._entry_paste)
            self._ph_text = f"吩咐{self.agent_name}干活…（Enter 发送）"
            self._placeholder_on = False
            self._show_placeholder()
            return

        bar = tk.Frame(self.root, bg=BG)
        bar.pack(side="bottom", fill="x", padx=14, pady=(2, 12))
        self.input_cv = tk.Canvas(bar, height=int(46 * self.scale), bg=BG, highlightthickness=0, bd=0)
        self.input_cv.pack(fill="x")
        self._input_h = int(46 * self.scale)
        self.input_cv.bind("<Configure>", self._paint_input)
        self.mic = tk.Label(self.input_cv, text="\uE720" if self.icon_font else "说", bg=PANEL2, fg=CYAN_DEEP,
                            font=self.icon_font or self.font_small, cursor="hand2")
        self.mic.bind("<Button-1>", lambda e: self.toggle_mic())
        self.input_cv.create_window(20, self._input_h // 2, window=self.mic, anchor="w", width=30, height=28)
        self.entry = tk.Entry(self.input_cv, bg=PANEL2, fg=TEXT, insertbackground=CYAN, relief="flat",
                              font=self.font_body, bd=0, highlightthickness=0, disabledbackground=PANEL2)
        self.entry.bind("<Return>", lambda e: self.send())
        self.entry.bind("<Key>", self._entry_key)
        self.entry.bind("<FocusIn>", self._entry_focus_in)
        self.entry.bind("<FocusOut>", self._entry_focus_out)
        self.entry.bind("<Button-3>", self._entry_menu)
        self.entry.bind("<<Paste>>", self._entry_paste)
        self.entry_window = self.input_cv.create_window(58, self._input_h // 2, window=self.entry, anchor="w", height=26)
        self._placeholder_on = False
        self._ph_text = f"吩咐{self.agent_name}干活…  (Enter 发送)"
        self._show_placeholder()
        self.send_btn = tk.Label(self.input_cv, text="执行", bg="#0f3346", fg=CYAN, font=self.font_small, cursor="hand2")
        self.send_btn.bind("<Button-1>", lambda e: self.send())
        self.send_window = self.input_cv.create_window(0, self._input_h // 2, window=self.send_btn, anchor="e",
                                                       width=56, height=30)

    def _paint_input(self, _e=None) -> None:
        cv = self.input_cv
        w = cv.winfo_width()
        h = self._input_h
        if w < 60:
            return
        cv.delete("deco")
        cv.delete("skillchip")
        round_rect(cv, 1, 1, w - 1, h - 1, 12, fill=PANEL2, outline=LINE, tags="deco")
        cv.create_line(16, h - 1, 92, h - 1, fill=CYAN_DEEP, tags="deco")
        cv.coords(self.send_window, w - 12, h // 2)
        x0 = 58
        sk = getattr(self, "_input_skill", None)
        if sk:
            nm = fit_skill_name(str(sk.get("name", "")), self.font_small, max(48, int(w * 0.42)))
            pill_w = 9 + 15 + 6 + self.font_small.measure(nm) + 13
            py = (h - 26) // 2
            round_rect(cv, 54, py, 54 + pill_w, py + 26, 13, fill="#0b2a3a", outline="#2a7f9e",
                       tags="skillchip")
            draw_skill_icon(cv, 63, py + 6, CYAN, 14, tags="skillchip")
            cv.create_text(84, py + 13, text=nm, anchor="w", fill="#c9f1ff", font=self.font_small,
                           tags="skillchip")
            x0 = 54 + pill_w + 8
        self.entry_window_w = max(80, w - x0 - 76)
        cv.coords(self.entry_window, x0, h // 2)
        cv.itemconfigure(self.entry_window, width=self.entry_window_w)
        cv.tag_lower("deco")

    # ------------------------------------------------------------ 交互

    def _show_placeholder(self) -> None:
        if not self.entry.get():
            self._placeholder_on = True
            self.entry.insert(0, self._ph_text)
            self.entry.configure(fg=DIM)

    def _entry_focus_in(self, _e=None) -> None:
        if self._placeholder_on:
            self.entry.delete(0, "end")
            self.entry.configure(fg=TEXT)
            self._placeholder_on = False

    def _entry_focus_out(self, _e=None) -> None:
        self._show_placeholder()

    def _entry_key(self, e) -> None:
        if self._placeholder_on and getattr(e, "char", "") and e.char.isprintable():
            self.entry.delete(0, "end")
            self.entry.configure(fg=TEXT)
            self._placeholder_on = False
        ch = getattr(e, "char", "") or ""
        if ch == "@" and not (getattr(e, "state", 0) & 0x4):
            before = self.entry.get()
            if not before.strip() or before.endswith((" ", "\u3000")):
                self._popup_skill_menu()
                return "break"
        if ch == "\x08" and getattr(self, "_input_skill", None) and not self._placeholder_on:
            if not self.entry.get():
                self._clear_input_skill()
                return "break"
        return None

    def _on_ctrl_c(self, event):
        w = event.widget
        if isinstance(w, (tk.Entry, ttk.Entry)):
            return None
        txt = self.chat.selection_text()
        if txt:
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(txt)
            except Exception:
                pass
            return "break"
        return None

    def _clear_placeholder(self) -> None:
        if getattr(self, "_placeholder_on", False):
            self.entry.delete(0, "end")
            self.entry.configure(fg=TEXT)
            self._placeholder_on = False

    def _entry_paste(self, _e=None):
        self._clear_placeholder()

    def _entry_menu(self, event):
        w = event.widget
        m = tk.Menu(self.root, tearoff=0, bg=PANEL2, fg=TEXT,
                    activebackground=CYAN_DEEP, activeforeground="#eafcff", bd=0)

        def do_copy():
            if getattr(self, "_placeholder_on", False):
                return
            try:
                w.event_generate("<<Copy>>")
            except Exception:
                pass

        def do_paste():
            self._clear_placeholder()
            try:
                w.event_generate("<<Paste>>")
            except Exception:
                pass

        def do_select():
            self._clear_placeholder()
            w.select_range(0, "end")
            w.icursor("end")

        def do_cut():
            if getattr(self, "_placeholder_on", False):
                return
            try:
                w.event_generate("<<Cut>>")
            except Exception:
                pass

        m.add_command(label="剪切", command=do_cut)
        m.add_command(label="复制", command=do_copy)
        m.add_command(label="粘贴", command=do_paste)
        m.add_command(label="全选", command=do_select)
        m.add_separator()
        m.add_command(label="清空输入框", command=lambda: (self._clear_placeholder(), self._show_placeholder()))
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()
        return "break"

    def _refresh_skill_chip(self) -> None:
        """输入框里的技能胶囊跟随 self._input_skill 重绘。"""
        if getattr(self, "input_cv", None) is not None:
            try:
                self._paint_input()
            except Exception:
                pass
        chip = getattr(self, "script_chip", None)
        if chip is not None:
            try:
                if self._input_skill:
                    chip.configure(text="✎ " + self._input_skill["name"])
                    chip.pack(side="left", padx=(0, 6), before=self.entry)
                else:
                    chip.pack_forget()
            except Exception:
                pass

    def _popup_skill_menu(self) -> None:
        try:
            items = [s for s in skills_mod.scan() if s.get("enabled") and not s.get("error")]
        except Exception:
            items = []
        m = tk.Menu(self.root, tearoff=0, bg=PANEL2, fg=TEXT,
                    activebackground=CYAN_DEEP, activeforeground="#eafcff", bd=0)
        if items:
            m.add_command(label="选择要用的技能（发送时生效）", state="disabled")
            m.add_separator()
            cur = (self._input_skill or {}).get("id")
            for s in items:
                mark = "✓ " if cur == s.get("id") else "   "
                m.add_command(label=f"{mark}{s['name']}", command=lambda s=s: self._set_input_skill(s))
        else:
            m.add_command(label="还没有启用的技能（设置 → 技能 可安装）", state="disabled")
        if self._input_skill:
            m.add_separator()
            m.add_command(label="取消使用技能", command=self._clear_input_skill)
        try:
            x = self.entry.winfo_rootx()
            y = self.entry.winfo_rooty() + self.entry.winfo_height()
        except Exception:
            x = y = 0
        try:
            m.tk_popup(x, y)
        finally:
            m.grab_release()

    def _set_input_skill(self, s: dict) -> None:
        name = str((s or {}).get("name", "")).strip()
        if not name:
            return
        self._input_skill = {"id": str((s or {}).get("id", "")), "name": name}
        self._clear_placeholder()
        try:
            self.entry.focus_set()
            self.entry.icursor("end")
        except Exception:
            pass
        self._refresh_skill_chip()
        self.set_status(f"已选技能 · {name}（发送时生效）", CYAN)

    def _clear_input_skill(self) -> None:
        if not getattr(self, "_input_skill", None):
            return
        self._input_skill = None
        self._refresh_skill_chip()
        self.set_status("已取消技能", MUTED)

    def _prefill(self, text: str) -> None:
        self.entry.focus_set()
        self._placeholder_on = False
        self.entry.delete(0, "end")
        self.entry.configure(fg=TEXT)
        self.entry.insert(0, text)
        self.entry.icursor("end")

    def _bind_keys(self) -> None:
        self.root.bind("<Control-space>", lambda e: self.toggle_mic())
        self.root.bind("<Escape>", lambda e: (self.awake_stop.set(), self.speaker.stop()))
        self.root.bind("<Control-comma>", lambda e: self.open_settings())
        self.root.bind("<Control-c>", self._on_ctrl_c)
        self.root.bind("<Button-3>", self._context_menu)
        self.root.bind("<Unmap>", self._on_unmap)
        self.root.bind("<Map>", self._on_map)

    def _on_unmap(self, event) -> None:
        if event.widget is self.root:
            try:
                self.orb.stop()
            except Exception:
                pass

    def _on_map(self, event) -> None:
        if event.widget is self.root:
            try:
                self.orb.start()
            except Exception:
                pass

    def _context_menu(self, event) -> None:
        m = tk.Menu(self.root, tearoff=0, bg=PANEL2, fg=TEXT,
                    activebackground=CYAN_DEEP, activeforeground="#eafcff", bd=0)
        m.add_command(label="清空对话", command=self.clear_chat)
        m.add_command(label=f"让{self.agent_name}重新觉醒", command=self.reawaken)
        m.add_checkbutton(label="每次启动都完整觉醒", variable=self._awake_var, command=self._toggle_awake_always)
        m.add_command(label="刷新程序目录", command=self.refresh_catalog)
        m.add_separator()
        m.add_command(label="重建资料索引（工作 + 个人）", command=self.rebuild_kb)
        m.add_command(label="打开工作资料库文件夹", command=lambda: self._open_dir(self.cfg.get("kb.root", DEFAULT_KB_ROOT)))
        m.add_command(label="打开个人资料库文件夹", command=self._open_personal_kb)
        m.add_command(label="打开产出文件夹", command=lambda: self._open_dir(
            str(Path(__file__).resolve().parent.parent / "data" / "outputs")))
        m.add_separator()
        m.add_command(label="设置", command=self.open_settings)
        m.add_command(label="退出", command=self.quit)
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def _open_dir(self, path: str) -> None:
        try:
            Path(path).mkdir(parents=True, exist_ok=True)
            os.startfile(path)
        except Exception as e:  # noqa: BLE001
            self.chat.add_note(f"打不开文件夹：{e}")

    def _open_personal_kb(self) -> None:
        root = (self.cfg.get("kb.personal_root", "") or "").strip()
        if not root:
            self.chat.add_note("个人资料库还没配置：请到 设置 → 资料库 → 个人资料文件夹 填写（放个人简历、个人总结、个人荣誉、职称材料等）。")
            return
        if not Path(root).exists():
            self.chat.add_note(f"个人资料库文件夹不存在：{root}（请到设置里改路径）")
            return
        self._open_dir(root)

    # ------------------------------------------------------------ 状态/读数

    def refresh_stats(self) -> None:
        try:
            st = self.kb.stats() if self.kb is not None else {}
            files = st.get("files", 0)
            docs = st.get("docs_indexed", 0)
            todos = len([e for e in self.desk.todos() if not e.get("done")]) if self.desk else 0
            year = str(datetime.now().year)
            ledger = len([e for e in self.desk.ledger() if (e.get("date") or "").startswith(year)]) if self.desk else 0
            if self.mode == "hud":
                self.hud.itemconfigure("stat_files", text=f"{files}")
                self.hud.itemconfigure("stat_docs", text=f"篇已解析 {docs} / 待办 {todos}")
                self.hud.itemconfigure("stat_todos", text=f"{todos}")
                self.hud.itemconfigure("stat_ledger", text=f"{ledger} 条")
                kb_state = "KB ONLINE" if files else "KB OFFLINE"
                self.hud.itemconfigure("kbl", text=_sp(kb_state), fill=GREEN if files else WARN)
            else:
                self.sub_status.configure(text=f"资料库 {files} 份 · 待办 {todos} 项 · 台账 {ledger} 条")
        except Exception:
            pass

    def set_status(self, text: str, color: str = CYAN) -> None:
        if self.mode == "script":
            try:
                self.status.configure(text=text)
            except Exception:
                pass
            return
        try:
            self.hud.itemconfigure("st", text=text, fill=color)
        except Exception:
            pass

    def set_state(self, state: str) -> None:
        self._hud_state = state
        try:
            self.orb.set_state(state)
        except Exception:
            pass
        if self.mode == "script":
            return
        colors = {"idle": GREEN, "thinking": VIOLET, "speaking": CYAN, "listening": GREEN}
        try:
            self.hud.itemconfigure("dot", fill=colors.get(state, GREEN))
        except Exception:
            pass

    def _apply_tts_state(self) -> None:
        muted = self.speaker.muted
        if self.icon_font:
            self.btn_speak.configure(text="\uE74F" if muted else "\uE767")
        else:
            self.btn_speak.configure(text="静音" if muted else "声音")

    def _test_voice_text(self) -> str:
        org = (self.cfg.get("work.org", "") or DEFAULT_ORG).strip() or DEFAULT_ORG
        return f"你好，我是{self.agent_name}，{org}数字员工，听得到吗？"

    def toggle_mute(self) -> None:
        self.speaker.set_muted(not self.speaker.muted)
        self._apply_tts_state()
        if not self.speaker.muted:
            self.speaker.say(f"声音开了，{self.agent_name}在线。")

    def toggle_top(self) -> None:
        cur = bool(self.root.attributes("-topmost"))
        self.root.attributes("-topmost", not cur)
        self.cfg.set("ui.always_on_top", not cur)
        self.btn_pin.configure(fg=CYAN if not cur else MUTED)

    # ------------------------------------------------------------ 觉醒

    def start_awakening(self, facts: dict, first_time: bool = True) -> None:
        from . import awakening
        lines = awakening.compose(facts, self.cfg, first_time)
        if not lines:
            return
        self.set_state("thinking")
        self.set_status("正在醒来…")
        try:
            self.orb.boot(1500)
        except Exception:
            pass

        def work() -> None:
            try:
                awakening.run(lines, lambda t: self.q.put(("awake_line", t)),
                              lambda t: self._safe_say(t), self.awake_stop)
            finally:
                self.q.put(("awake_done",))

        threading.Thread(target=work, name="awake", daemon=True).start()

    def _safe_say(self, text: str, interrupt: bool = False) -> None:
        try:
            self.speaker.say(text, interrupt=interrupt)
        except Exception:
            pass

    def send(self, text: str | None = None) -> None:
        from_entry = text is None
        raw = text if text is not None else self.entry.get()
        text = (raw or "").strip()
        if self._placeholder_on and text == self._ph_text:
            text = ""
        if not text or self.busy:
            return
        skill = getattr(self, "_input_skill", None) if from_entry else None
        self.awake_stop.set()
        self.entry.delete(0, "end")
        self._placeholder_on = False
        self.entry.configure(fg=TEXT)
        if skill:
            self._input_skill = None
            self._refresh_skill_chip()
        self._show_placeholder()
        self.chat.add("user", text)
        self._round_skill = str((skill or {}).get("id", "") or "")
        if skill:
            self.chat.add_skill(skill.get("name", ""), skill.get("id", ""))
        self.busy = True
        self.set_state("thinking")
        self.set_status("分析中…", VIOLET)
        self.chat.set_typing(True)

        def work():
            try:
                out = self.brain.reply(text, skill=skill)
                offline = self.brain.last_offline and self.cfg.has_llm
            except Exception as e:  # noqa: BLE001
                out, offline = f"出了点状况：{e}", False
            self.q.put(("reply", out, offline))

        threading.Thread(target=work, name="brain", daemon=True).start()

    def toggle_mic(self) -> None:
        if self.listening:
            return
        if not self.cfg.get("stt.enabled", True):
            self.set_status("语音识别已关闭", DIM)
            return
        self.listening = True
        self.set_state("listening")
        self.set_status("聆听中… 说完会自动停", GREEN)
        self.mic.configure(fg=GREEN)
        if self.mode != "script":
            self.mic.configure(bg="#0f3346")

        def work():
            try:
                text = self.listener.listen()
            except Exception as e:  # noqa: BLE001
                self.q.put(("heard_error", str(e)))
                return
            self.q.put(("heard", text))

        threading.Thread(target=work, name="stt", daemon=True).start()

    def _after_listen(self, text: str | None, err: str | None = None) -> None:
        self.listening = False
        self.mic.configure(bg=self._mic_bg, fg=CYAN_DEEP)
        self.set_state("idle")
        if err:
            self.set_status("麦克风出错", WARN)
            self.chat.add_note(f"识别不可用：{err}")
            return
        if not text:
            self.set_status("没听到声音", MUTED)
            return
        self.set_status("听到指令", GREEN)
        self.chat.add_note(f"你刚说：{text}")
        self.send(text)

    def clear_chat(self) -> None:
        self.chat.clear()
        self.brain.reset()

    def reawaken(self) -> None:
        from . import awakening
        self.chat.clear()
        self.awake_stop.clear()
        facts = awakening.scan(self.kb, self.desk, has_llm=self.cfg.has_llm)
        self.start_awakening(facts, first_time=True)

    def _toggle_awake_always(self) -> None:
        val = bool(self._awake_var.get())
        self.cfg.set("awakening.every_time", val)
        try:
            self.cfg.save()
        except Exception:
            pass
        self.set_status("以后每次都完整觉醒" if val else "改回短版觉醒", GREEN)

    def refresh_catalog(self) -> None:
        self.set_status("重新扫描程序…", VIOLET)

        def work():
            from . import appscan
            cat = appscan.load_catalog(force=True)
            self.q.put(("catalog", cat))

        threading.Thread(target=work, name="catalog", daemon=True).start()

    def rebuild_kb(self) -> None:
        self.awake_stop.set()
        self.set_status("重建资料索引…", VIOLET)
        self.chat.add_note("开始重建资料索引（工作资料库 + 个人资料库；增量：只重新解析有变化的文件）…")
        self.busy = True
        self.chat.set_typing(True)

        def work():
            try:
                last = [0.0]

                def prog(msg: str):
                    import time
                    now = time.time()
                    if now - last[0] > 2.5:
                        last[0] = now
                        self.q.put(("note", msg))

                log.info("重建资料索引开始：工作=%s | 个人=%s",
                         getattr(self.kb, "root", None),
                         getattr(self.pkb, "root", None) if self.pkb is not None else "（未配置）")
                st = self.kb.build(progress=prog)
                log.info("工作资料库重建结果：root=%s files=%s docs=%s chunks=%s",
                         st.get("root"), st.get("files"), st.get("docs_indexed"), st.get("chunks"))
                self.q.put(("kb_done", st))
                if self.pkb is not None and self.pkb.available:
                    st2 = self.pkb.build(progress=prog)
                    log.info("个人资料库重建结果：root=%s files=%s docs=%s chunks=%s",
                             st2.get("root"), st2.get("files"), st2.get("docs_indexed"), st2.get("chunks"))
                    self.q.put(("kb_done", st2))
            except Exception as e:  # noqa: BLE001
                log.exception("重建资料索引失败")
                self.q.put(("kb_err", str(e)))

        threading.Thread(target=work, name="kb", daemon=True).start()

    # ------------------------------------------------------------ 更新

    def _start_update_check(self, auto: bool = False) -> None:
        if self._update_checking:
            return
        self._update_checking = True
        if auto:
            self.set_status("检查更新…", VIOLET)

        def work() -> None:
            try:
                res = updater_mod.check_and_prepare(self.cfg, auto=auto)
            except Exception as e:  # noqa: BLE001
                res = {"ok": False, "error": str(e)}
            self.q.put(("update", res, auto))

        threading.Thread(target=work, name="update", daemon=True).start()

    def _on_update_result(self, res: dict, auto: bool = False) -> None:
        cur = res.get("current") or updater_mod.VERSION
        if not res.get("ok"):
            if auto:
                self.set_status("待命中")
                return
            err = str(res.get("error") or "网络不通")[:120]
            self.set_status("检查更新失败", WARN)
            self.chat.add_note(f"检查更新没成功：{err}（当前版本 v{cur}）")
            return
        latest = str(res.get("latest") or "")
        if not res.get("has_update"):
            if auto:
                self.set_status("待命中")
            else:
                self.set_status("已是最新版本", GREEN)
                self.chat.add_note(f"当前已是最新版本 v{cur}，公开仓库里没有更新的版本。")
            return
        if res.get("prepared"):
            self.set_status("新版本已就绪", GREEN)
            self.chat.add_note(f"发现新版本 v{latest}（当前 v{cur}），已下载并安装好。")
            if auto and self.cfg.get("update.auto", True):
                self._schedule_restart(f"新版本 v{latest} 就绪，空闲时自动重启更新…", delay=2.5)
            else:
                self.chat.add_note("说「立即更新」或者关掉重开，就会用上新版本。")
        else:
            self.set_status("发现新版本", GREEN)
            self.chat.add_note(f"发现新版本 v{latest}（当前 v{cur}）。到「设置 → 更新」点「检查更新」，"
                               "或对我说「立即更新」，我就下载安装并重启。")

    def _schedule_restart(self, msg: str = "", delay: float = 2.0) -> None:
        if self._restart_pending:
            return
        self._restart_pending = True
        if msg:
            self.chat.add_note(msg)
        self.set_status("准备重启更新…", GREEN)
        self.root.after(int(max(0.2, delay) * 1000), self._maybe_restart_update)

    def _maybe_restart_update(self) -> None:
        if self.busy or self.listening or self._hud_state == "speaking":
            self.root.after(1800, self._maybe_restart_update)
            return
        self._do_restart_update()

    def _do_restart_update(self) -> None:
        try:
            self._save_geometry()
            self.cfg.save()
        except Exception:
            pass
        try:
            self.orb.stop()
        except Exception:
            pass
        try:
            from . import music
            music.shutdown()
        except Exception:
            pass
        try:
            self.speaker.shutdown()
        except Exception:
            pass
        try:
            if self.wx is not None:
                self.wx.stop()
        except Exception:
            pass
        ok = False
        try:
            ok = updater_mod.restart_now()
        except Exception:
            ok = False
        if ok:
            try:
                self.root.destroy()
            except Exception:
                pass
            os._exit(0)
        self._restart_pending = False
        self.chat.add_note("自动重启没成功：请手动关掉程序再打开，更新会在下次启动时生效。")
        self.set_status("下次启动生效", WARN)

    # ------------------------------------------------------------ 微信文件传输助手

    def _start_wechat_watch(self) -> None:
        try:
            self.wx = wechat_mod.Watcher(self.cfg, on_command=self._on_wechat_command)
            self.wx.start()
            try:
                self.brain.tools.wechat_watcher = self.wx
            except Exception:
                pass
        except Exception as e:  # noqa: BLE001
            self.wx = None
            self.q.put(("note", f"微信监听启动失败：{e}"))

    def _on_wechat_command(self, cmd: str) -> None:
        """监听线程回调：只往 UI 队列里放，界面线程再处理。"""
        self.q.put(("wechat_cmd", cmd or ""))

    def _wx_send_async(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        w = getattr(self, "wx", None)
        if w is not None and w.is_alive():
            w.send(text)
            return

        def work() -> None:
            try:
                wechat_mod.send_now(self.cfg, text)
            except Exception:
                pass

        threading.Thread(target=work, name="wx-send", daemon=True).start()

    def _wx_send_files_async(self, paths: list[str]) -> None:
        files = [p for p in (paths or []) if p and os.path.isfile(p)]
        if not files:
            return
        w = getattr(self, "wx", None)
        if w is not None and w.is_alive():
            w.send_files(files)
            return

        def work() -> None:
            try:
                wechat_mod.send_files_now(self.cfg, files)
            except Exception:
                pass

        threading.Thread(target=work, name="wx-send-file", daemon=True).start()

    def _wx_output_files(self, outs: list[dict]) -> list[str]:
        """本轮产出里要回发微信的结果文件（Word/Excel/PPT/PDF/压缩包等；模型本轮已发过的跳过）。"""
        try:
            sent = getattr(self.brain.tools, "wechat_sent_files", []) or []
        except Exception:
            sent = []
        return wechat_mod.deliverable_files(outs, sent)

    def _handle_wechat_command(self, cmd: str) -> None:
        cmd = (cmd or "").strip()
        if not cmd:
            reply = persona.pick(persona.GREETINGS, name=self.agent_name)
            self.chat.add_note("微信文件传输助手来了一条唤醒词（只喊了唤醒词）。")
            self._wx_send_async(reply)
            self.set_status("已回复微信", GREEN)
            return
        if self.busy:
            if len(self._wx_pending) < 5:
                self._wx_pending.append(cmd)
            self.chat.add_note(f"微信来了一条指令，手头忙完就办：{cmd[:40]}")
            self.set_status("微信指令排队中", VIOLET)
            return
        self._run_wechat_command(cmd)

    def _run_wechat_command(self, cmd: str) -> None:
        if not cmd:
            self._handle_wechat_command("")
            return
        self.awake_stop.set()
        self._round_skill = ""
        self.chat.add("user", f"【微信】{cmd}")
        self.busy = True
        self._wx_reply_pending = True
        self._wx_reply_prefix = ""
        self.set_state("thinking")
        self.set_status("处理微信指令…", VIOLET)
        self.chat.set_typing(True)
        try:
            self.brain.tools.wechat_sent_files = []   # 新一轮指令：重新记录本轮已通过工具发过微信的文件
        except Exception:
            pass
        # 给 outputs 目录拍个快照：除了登记成产出卡片的文件，直接写进 outputs 的 zip 等新文件也要回发
        try:
            from .logs import data_dir
            out_dir = str(data_dir() / "outputs")
        except Exception:
            out_dir = ""
        out_before = wechat_mod.snapshot_dir(out_dir, wechat_mod.WX_SEND_EXT) if out_dir else {}
        if self.cfg.get("wechat.ack", True):
            short = cmd if len(cmd) <= 40 else cmd[:40] + "…"
            self._wx_send_async(f"收到，正在处理：{short}")

        def work() -> None:
            try:
                out = self.brain.reply(cmd)
                offline = self.brain.last_offline and self.cfg.has_llm
            except Exception as e:  # noqa: BLE001
                out, offline = f"出了点状况：{e}", False
            try:
                outs = self.brain.tools.pop_outputs()
            except Exception:
                outs = []
            if out_dir:
                seen = {os.path.normcase(os.path.abspath(str(c.get("path") or ""))) for c in outs}
                for p in wechat_mod.new_files_since(out_dir, out_before, wechat_mod.WX_SEND_EXT):
                    if os.path.normcase(p) not in seen:
                        seen.add(os.path.normcase(p))
                        outs.append({"kind": "file", "title": os.path.basename(p), "path": p,
                                     "sub": "生成文件"})
            self.q.put(("reply", out, offline, outs))

        threading.Thread(target=work, name="brain-wx", daemon=True).start()

    # ------------------------------------------------------------ 定时任务

    def _tick_schedule(self) -> None:
        """每 10 秒扫一遍 data/schedules.json：到点的任务写回 last_run 后投给界面线程执行。"""
        try:
            due = scheduler_mod.claim_due()
        except Exception:  # noqa: BLE001
            due = []
        for task in due:
            self.q.put(("schedule_due", task))
        try:
            self.root.after(10000, self._tick_schedule)
        except Exception:
            pass

    def _run_next_pending(self) -> None:
        if self.busy:
            return
        if self._wx_pending:
            nxt = self._wx_pending.pop(0)
            self.root.after(300, lambda c=nxt: None if self.busy else self._run_wechat_command(c))
        elif self._sched_pending:
            nxt = self._sched_pending.pop(0)
            self.root.after(300, lambda t=nxt: None if self.busy else self._handle_schedule_task(t))

    def _handle_schedule_task(self, task: dict) -> None:
        task = dict(task or {})
        name = task.get("name") or "定时任务"
        if self.busy:
            if len(self._sched_pending) < 10:
                self._sched_pending.append(task)
            self.chat.add_note(f"定时任务「{name}」到点了，手头忙完就办。")
            self.set_status("定时任务排队中", VIOLET)
            return
        self._run_scheduled_task(task)

    def _run_scheduled_task(self, task: dict) -> None:
        prompt = (task.get("prompt") or "").strip()
        if not prompt:
            return
        name = task.get("name") or "定时任务"
        deliver = "wechat" if str(task.get("deliver") or "wechat").lower() in ("wechat", "微信", "wx") else "local"
        self.awake_stop.set()
        self._round_skill = ""
        self.chat.add("user", f"【定时·{name}】{prompt}")
        self.busy = True
        self._wx_reply_pending = deliver == "wechat"
        self._wx_reply_prefix = f"【定时·{name}】" if deliver == "wechat" else ""
        self.set_state("thinking")
        self.set_status(f"定时任务：{name[:14]}", VIOLET)
        self.chat.set_typing(True)
        try:
            self.brain.tools.wechat_sent_files = []   # 新一轮：重新记录本轮已通过工具发过微信的文件
        except Exception:
            pass
        try:
            from .logs import data_dir
            out_dir = str(data_dir() / "outputs")
        except Exception:
            out_dir = ""
        out_before = wechat_mod.snapshot_dir(out_dir, wechat_mod.WX_SEND_EXT) if out_dir else {}

        def work() -> None:
            m_rem = re.match(r"^提醒我?[：:，,\s]*(.+)$", prompt)
            if m_rem and m_rem.group(1).strip():
                # 提醒类任务：不绕大脑，到点直接提醒（简洁、不被大模型改写）
                out, offline = f"到点了，提醒你：{m_rem.group(1).strip()}", False
            else:
                try:
                    out = self.brain.reply(prompt)
                    offline = self.brain.last_offline and self.cfg.has_llm
                except Exception as e:  # noqa: BLE001
                    out, offline = f"出了点状况：{e}", False
            try:
                outs = self.brain.tools.pop_outputs()
            except Exception:
                outs = []
            if out_dir:
                seen = {os.path.normcase(os.path.abspath(str(c.get("path") or ""))) for c in outs}
                for p in wechat_mod.new_files_since(out_dir, out_before, wechat_mod.WX_SEND_EXT):
                    if os.path.normcase(p) not in seen:
                        seen.add(os.path.normcase(p))
                        outs.append({"kind": "file", "title": os.path.basename(p), "path": p,
                                     "sub": "生成文件"})
            self.q.put(("reply", out, offline, outs, {"schedule": task}))

        threading.Thread(target=work, name="brain-sched", daemon=True).start()

    def _after_scheduled_task(self, task: dict, text: str) -> None:
        name = task.get("name") or "定时任务"
        tid = task.get("id")
        try:
            scheduler_mod.mark_result(tid, "已执行：" + " ".join(str(text or "").split())[:40])
        except Exception:
            pass
        cur = None
        try:
            for t in scheduler_mod.load():
                if t.get("id") == tid:
                    cur = t
                    break
        except Exception:
            cur = None
        try:
            if cur is not None and not cur.get("enabled", True):
                self.chat.add_note(f"定时任务「{name}」已完成（一次性任务已自动关闭）。")
            else:
                nr = scheduler_mod.next_run(cur or task)
                tip = f"，下次 {nr:%Y-%m-%d %H:%M}" if nr else ""
                self.chat.add_note(f"定时任务「{name}」已执行{tip}。")
        except Exception:
            pass

    def quit(self) -> None:
        try:
            if self.wx is not None:
                self.wx.stop()
        except Exception:
            pass
        try:
            self._save_geometry()
            self.cfg.save()
        except Exception:
            pass
        try:
            self.orb.stop()
        except Exception:
            pass
        try:
            from . import music
            music.shutdown()
        except Exception:
            pass
        self.speaker.shutdown()
        self.root.destroy()

    def confirm(self, title: str, detail: str) -> bool:
        box: dict = {}
        ev = threading.Event()
        self.q.put(("confirm", title, detail, ev, box))
        ev.wait(180)
        return bool(box.get("ok", False))

    # ------------------------------------------------------------ 主循环

    def _poll(self) -> None:
        try:
            while True:
                self._handle(self.q.get_nowait())
        except queue.Empty:
            pass
        self.root.after(60, self._poll)

    def _handle(self, item: tuple) -> None:
        kind = item[0]
        if kind == "reply":
            text, offline = item[1], (item[2] if len(item) > 2 else False)
            self.chat.set_typing(False)
            self.busy = False
            if offline:
                self.chat.add_note("（大模型这轮没连上，已用本地模式回答）")
            self.chat.add("assistant", text)
            if len(item) > 3:
                outs = item[3] or []          # 微信指令线程已经取走产出（含 outputs 里新出现的结果文件）
            else:
                try:
                    outs = self.brain.tools.pop_outputs()
                except Exception:
                    outs = []
            try:
                for card in outs:
                    self.chat.add_card(card.get("title", "产出文件"), card.get("sub", ""), card.get("path", ""))
            except Exception:
                pass
            self.refresh_stats()
            self.set_status("待命中")
            self.set_state("speaking")
            self._safe_say(text)
            if self._wx_reply_pending:
                self._wx_reply_pending = False
                prefix = self._wx_reply_prefix or ""
                self._wx_reply_prefix = ""
                self._wx_send_async(prefix + text)
                # 微信指令 / 定时任务办完：本轮生成的 Word / Excel / PPT / PDF / 压缩包等结果文件也发回文件传输助手
                files = self._wx_output_files(outs)
                if files:
                    try:
                        self.chat.add_note("把结果文件发到微信文件传输助手：" + "、".join(os.path.basename(p) for p in files))
                    except Exception:
                        pass
                    self._wx_send_files_async(files)
            else:
                self._wx_reply_prefix = ""
            meta = item[4] if len(item) > 4 and isinstance(item[4], dict) else {}
            if meta.get("schedule"):
                self._after_scheduled_task(meta["schedule"], text)
            if getattr(getattr(self.brain, "tools", None), "restart_requested", False):
                try:
                    self.brain.tools.restart_requested = False
                except Exception:
                    pass
                self._schedule_restart("新版本已就绪，马上重启更新，稍等几秒…", delay=2.5)
            elif self._wx_pending or self._sched_pending:
                self._run_next_pending()
        elif kind == "tool":
            name, args = item[1], item[2]
            if name == "read_skill":
                want = str((args or {}).get("name", "") or "").strip()
                hit = skills_mod.find(want) if want else None
                sname = str((hit or {}).get("name") or want).strip()
                sid = str((hit or {}).get("id") or "")
                if sname:
                    if not (sid and sid == getattr(self, "_round_skill", "")):
                        self.chat.add_skill(sname, sid)
                        self._round_skill = sid
                    self.set_status(f"使用技能 · {sname}", CYAN)
                    return
            label = self._tool_label(name, args)
            if label:
                self.set_status(label, VIOLET)
                self.chat.add_note(label)
        elif kind == "note":
            self.chat.add_note(item[1])
        elif kind == "speaking":
            if self.busy:
                return
            if item[1]:
                self.set_state("speaking")
                self.set_status("发声…", CYAN)
            else:
                self.set_state("idle")
                self.set_status("待命中")
        elif kind == "heard":
            self._after_listen(item[1] or "")
        elif kind == "heard_error":
            self._after_listen(None, item[1])
        elif kind == "update_manual":
            cb = getattr(self, "_settings_update_cb", None)
            self._settings_update_cb = None
            if cb is not None:
                try:
                    cb(item[1] if len(item) > 1 else {})
                except Exception:
                    pass
        elif kind == "wechat_cmd":
            self._handle_wechat_command(item[1] if len(item) > 1 else "")
        elif kind == "schedule_due":
            self._handle_schedule_task(item[1] if len(item) > 1 and isinstance(item[1], dict) else {})
        elif kind == "wechat_test":
            cb = getattr(self, "_settings_wx_cb", None)
            self._settings_wx_cb = None
            if cb is not None:
                try:
                    cb(item[1] if len(item) > 1 else {})
                except Exception:
                    pass
        elif kind == "update":
            self._update_checking = False
            self._on_update_result(item[1] if len(item) > 1 else {},
                                   bool(item[2]) if len(item) > 2 else False)
        elif kind == "catalog":
            self.brain.set_catalog(item[1])
            self.set_status(f"程序目录已更新 · {len(item[1])}", GREEN)
        elif kind == "kb_done":
            st = item[1]
            self.busy = False
            self.chat.set_typing(False)
            self.refresh_stats()
            self.set_status("索引已更新", GREEN)
            label = st.get('label') or '资料索引'
            self.chat.add_note(f"{label}重建完成：{st.get('files')} 份文件，{st.get('docs_indexed')} 篇正文，"
                               f"{st.get('chunks')} 个段落，用时 {st.get('seconds')} 秒。")
            self.brain.set_memory()
        elif kind == "kb_err":
            self.busy = False
            self.chat.set_typing(False)
            self.chat.add_note(f"重建索引失败：{item[1]}")
            self.set_status("索引重建失败", WARN)
        elif kind == "confirm":
            _, title, detail, ev, box = item
            self.root.lift()
            box["ok"] = messagebox.askyesno(title, detail, parent=self.root)
            ev.set()
        elif kind == "awake_line":
            self.chat.add_line(item[1])
            self.set_state("speaking")
        elif kind == "awake_done":
            self.busy = False
            self.set_state("idle")
            self.set_status("待命中")
            try:
                if not self.cfg.get("awakening.done", False):
                    self.cfg.set("awakening.done", True)
                    self.cfg.save()
            except Exception:
                pass
        elif kind == "error":
            self.chat.add_note(item[1])

    @staticmethod
    def _tool_label(name: str, args: dict) -> str:
        m = {
            "search_archive": lambda a: f"检索资料库 · {str(a.get('query', ''))[:22]}",
            "ask_archive": lambda a: "资料库问答",
            "read_document": lambda a: f"查阅 · {str(a.get('path', ''))[-28:]}",
            "list_archive_files": lambda a: f"查找文件 · {str(a.get('keyword', ''))[:18]}",
            "archive_stats": lambda a: "读取资料库概况",
            "write_material": lambda a: f"起草{a.get('kind', '材料')} · {str(a.get('topic', ''))[:20]}",
            "export_document": lambda a: f"导出 Word · {str(a.get('title', ''))[:20]}",
            "add_ledger": lambda a: "记入工作台账",
            "list_ledger": lambda a: "查询工作台账",
            "export_ledger": lambda a: "导出工作流水账",
            "add_todo": lambda a: f"记待办 · {str(a.get('text', ''))[:18]}",
            "list_todos": lambda a: "查看待办清单",
            "complete_todo": lambda a: f"完成待办 · {a.get('ident', '')}",
            "work_brief": lambda a: "生成今日工作简报",
            "add_schedule": lambda a: f"设置定时任务 · {str(a.get('name') or a.get('prompt', ''))[:16]}",
            "list_schedules": lambda a: "查看定时任务",
            "remove_schedule": lambda a: f"删除定时任务 · {str(a.get('ident', ''))[:12]}",
            "set_schedule_enabled": lambda a: f"{'启用' if a.get('enabled', True) else '停用'}定时任务 · {str(a.get('ident', ''))[:12]}",
            "list_skills": lambda a: "查看技能清单",
            "read_skill": lambda a: f"读取技能 · {str(a.get('name', ''))[:18]}",
            "read_skill_file": lambda a: f"读取技能文件 · {str(a.get('path', ''))[-22:]}",
            "install_skill": lambda a: f"安装技能 · {str(a.get('source', ''))[-24:]}",
            "uninstall_skill": lambda a: f"卸载技能 · {str(a.get('name', ''))[:18]}",
            "set_skill_enabled": lambda a: f"{'启用' if a.get('enabled', True) else '停用'}技能 · {str(a.get('name', ''))[:16]}",
            "check_update": lambda a: "检查新版本",
            "apply_update": lambda a: "安装更新并重启",
            "summarize_table": lambda a: "分析表格",
            "edit_table": lambda a: f"填写表格 · {len(a.get('cells') or {})} 个单元格",
            "list_emails": lambda a: f"查看邮件 · {str(a.get('folder', '收件箱'))[:10]}",
            "read_email": lambda a: f"读取邮件 · UID {a.get('uid', '')}",
            "send_email": lambda a: f"发送邮件 · {str(a.get('to', ''))[:22]}",
            "search_music": lambda a: f"搜歌 · {str(a.get('keyword', ''))[:16]}",
            "play_music": lambda a: f"放歌 · {str(a.get('query', ''))[:16] or '随便来点'}",
            "music_control": lambda a: f"音乐控制 · {a.get('action', '')}",
            "open_app": lambda a: f"正在打开 {a.get('name', '')}",
            "close_app": lambda a: f"正在关闭 {a.get('name', '')}",
            "list_installed_apps": lambda a: "扫描程序清单",
            "list_windows": lambda a: "读取窗口列表",
            "open_url": lambda a: f"打开 {str(a.get('target', ''))[:24]}",
            "search_files": lambda a: f"搜索 {a.get('query', '')}",
            "screenshot": lambda a: "屏幕截取",
            "type_text": lambda a: "键入选字",
            "press_hotkey": lambda a: f"按键 {a.get('keys', '')}",
            "set_volume": lambda a: "调整音量",
            "run_command": lambda a: "执行命令",
            "read_file": lambda a: f"读取 {str(a.get('path', ''))[-30:]}",
            "write_file": lambda a: f"写入 {str(a.get('path', ''))[-30:]}",
            "list_dir": lambda a: "浏览目录",
            "clipboard": lambda a: "读写剪贴板",
            "remember": lambda a: "写入记忆",
            "open_path": lambda a: f"打开 {str(a.get('path', ''))[-26:]}",
            "lock_screen": lambda a: "锁屏",
            "show_desktop": lambda a: "返回桌面",
        }
        fn = m.get(name)
        try:
            return fn(args or {}) if fn else ""
        except Exception:
            return ""

    # ------------------------------------------------------------ 设置

    def open_settings(self) -> None:
        win = tk.Toplevel(self.root)
        win.title("设置")
        win.configure(bg=BG)
        win.transient(self.root)
        win.grab_set()
        self._style_combo()

        tk.Label(win, text="设置", bg=BG, fg=TEXT, font=self.font_title).pack(anchor="w", padx=18, pady=(16, 6))
        btns = tk.Frame(win, bg=BG)
        btns.pack(side="bottom", fill="x", padx=18, pady=14)
        holder = tk.Frame(win, bg=BG)
        holder.pack(fill="both", expand=True)
        body_cv = tk.Canvas(holder, bg=BG, highlightthickness=0, bd=0)
        body_bar = tk.Scrollbar(holder, orient="vertical", command=body_cv.yview, width=6, bg="#12293a",
                                troughcolor=BG, activebackground="#1c4560", relief="flat", borderwidth=0,
                                elementborderwidth=0, highlightthickness=0)
        body_cv.configure(yscrollcommand=body_bar.set)
        body_bar.pack(side="right", fill="y")
        body_cv.pack(side="left", fill="both", expand=True)
        body = tk.Frame(body_cv, bg=BG)
        body_cv.create_window((0, 0), window=body, anchor="nw", tags="body")

        def _body_fit(_e=None):
            body_cv.configure(scrollregion=body_cv.bbox("all"))

        body.bind("<Configure>", _body_fit)
        body_cv.bind("<Configure>", lambda e: body_cv.itemconfigure("body", width=e.width))
        body_cv.bind("<Enter>", lambda e: body_cv.bind_all(
            "<MouseWheel>", lambda ev: body_cv.yview_scroll(int(-ev.delta / 120), "units")))
        body_cv.bind("<Leave>", lambda e: body_cv.unbind_all("<MouseWheel>"))

        def section(title):
            tk.Label(body, text=_sp(title.upper()), bg=BG, fg=CYAN_DEEP, font=self.font_tiny).pack(
                anchor="w", padx=18, pady=(10, 3))

        def field(label, value, show=None):
            tk.Label(body, text=label, bg=BG, fg=MUTED, font=self.font_small).pack(anchor="w", padx=18)
            e = tk.Entry(body, bg="#0a1622", fg=TEXT, relief="flat", insertbackground=CYAN, font=self.font_body,
                         show=show or "", highlightthickness=1, highlightbackground=LINE, highlightcolor=CYAN_DEEP)
            e.insert(0, value or "")
            e.pack(fill="x", padx=18, ipady=4, pady=(0, 3))
            return e

        section("身份")
        name_e = field("她的名字", self.cfg.get("agent_name", DEFAULT_AGENT_NAME))
        user_e = field("怎么称呼你（主任/老板/某老师随意）", self.cfg.get("user_name", ""))

        section("工作信息")
        org_e = field("工作单位（全称）", self.cfg.get("work.org", DEFAULT_ORG))
        email_e = field("工作邮箱", self.cfg.get("work.email", ""))
        auth_e = field("邮箱授权码（只存本机）", self.cfg.get("work.email_auth_code", ""), show="•")
        show_auth = tk.BooleanVar(value=False)
        tk.Checkbutton(body, text="显示授权码", variable=show_auth, command=lambda: auth_e.configure(
            show="" if show_auth.get() else "•"), bg=BG, fg=MUTED, selectcolor=PANEL2,
            activebackground=BG, activeforeground=TEXT, font=self.font_small).pack(anchor="w", padx=16)

        section("资料库（工作 / 个人）")

        def path_row(label, init_value, title):
            tk.Label(body, text=label, bg=BG, fg=MUTED, font=self.font_small).pack(anchor="w", padx=18)
            row = tk.Frame(body, bg=BG)
            row.pack(fill="x", padx=18, pady=(0, 3))
            e = tk.Entry(row, bg="#0a1622", fg=TEXT, relief="flat", insertbackground=CYAN,
                         font=self.font_body, highlightthickness=1, highlightbackground=LINE,
                         highlightcolor=CYAN_DEEP)
            e.insert(0, init_value or "")
            e.pack(side="left", fill="x", expand=True, ipady=4)

            def browse():
                init = e.get().strip()
                cur = Path(init) if init else Path.home()
                if not cur.exists():
                    cur = Path(cur.anchor) if cur.anchor else Path.home()
                picked = filedialog.askdirectory(parent=win, initialdir=str(cur), title=title)
                if picked:
                    e.delete(0, "end")
                    e.insert(0, str(Path(picked)))

            tk.Button(row, text="浏览…", command=browse, bg="#0f3346", fg=CYAN, relief="flat",
                      font=self.font_small, cursor="hand2", padx=8).pack(side="left", padx=(6, 0))
            return e

        kb_e = path_row("工作资料文件夹（单位 / 集体资料）", self.cfg.get("kb.root", DEFAULT_KB_ROOT), "选择工作资料文件夹")
        pkb_e = path_row("个人资料文件夹（个人简历、个人总结、个人荣誉、职称材料等；留空 = 暂不启用）",
                         self.cfg.get("kb.personal_root", ""), "选择个人资料文件夹")
        tk.Label(body, text="工作资料库只放单位 / 集体资料，写单位总结、汇报、通知等公共材料只用它；个人资料库只放本人材料，写个人简介、个人总结、述职报告等个人材料才用。两库严格分开、不能相同；原件只读；改完路径保存后会自动在后台重建索引。",
                 bg=BG, fg=MUTED, font=self.font_small, wraplength=520, justify="left").pack(anchor="w", padx=18)

        section("大脑（OpenAI 兼容接口）")
        base_e = field("API 地址", self.cfg.get("llm.base_url", ""))
        model_e = field("模型", self.cfg.get("llm.model", "deepseek-chat"))
        key_e = field("API Key（sk-...）", self.cfg.get("llm.api_key", ""), show="•")

        section("看图识图（视觉模型）")
        vis_base_e = field("接口地址（留空 = 沿用上面「大脑」的 API 地址）", self.cfg.get("vision.base_url", ""))
        vis_model_e = field("模型（留空 = 沿用上面「大脑」的模型）", self.cfg.get("vision.model", ""))
        vis_key_e = field("API Key（留空 = 沿用上面「大脑」的 Key）", self.cfg.get("vision.api_key", ""), show="•")
        tk.Label(body, text="拍照后识别画面内容（「你看到什么」「这张图里是什么」）需要一个能看图的模型。常用选择：通义千问 VL（接口 https://dashscope.aliyuncs.com/compatible-mode/v1，模型 qwen-vl-max 或 qwen-vl-plus）；智谱 GLM-4V（https://open.bigmodel.cn/api/paas/v4，模型 glm-4v-flash 免费或 glm-4v-plus）；火山方舟豆包视觉（https://ark.cn-beijing.volces.com/api/v3，模型填视觉模型名或接入点 ID）；硅基流动（https://api.siliconflow.cn/v1）；本地 Ollama（http://localhost:11434/v1，模型如 qwen2.5vl）。三项都留空时会拿上面的「大脑」模型试，只有它本身支持看图才行。",
                 bg=BG, fg=MUTED, font=self.font_small, wraplength=520, justify="left").pack(anchor="w", padx=18, pady=(0, 3))

        section("声音")
        eng_row = tk.Frame(body, bg=BG)
        eng_row.pack(fill="x", padx=18, pady=(2, 4))
        tk.Label(eng_row, text="引擎", bg=BG, fg=MUTED, font=self.font_small).pack(side="left")
        eng_labels = [label for _, label in ENGINES]
        eng_keys = [k for k, _ in ENGINES]
        ebox = ttk.Combobox(eng_row, values=eng_labels, state="readonly")
        try:
            ebox.current(eng_keys.index(self.cfg.get("voice.engine", "edge")))
        except ValueError:
            ebox.current(0)
        ebox.pack(side="left", fill="x", expand=True, padx=(8, 0))

        # 火山引擎（豆包）凭据：只在选「火山引擎豆包」引擎时显示
        volc_box = tk.Frame(body, bg=BG)

        def _volc_row(label: str, value: str, show: str = "") -> tk.Entry:
            row = tk.Frame(volc_box, bg=BG)
            row.pack(fill="x", padx=18, pady=(0, 4))
            tk.Label(row, text=label, bg=BG, fg=MUTED, font=self.font_small, width=7, anchor="w").pack(side="left")
            ent = tk.Entry(row, bg="#0a1622", fg=TEXT, relief="flat", insertbackground=CYAN, font=self.font_body,
                           show=show, highlightthickness=1, highlightbackground=LINE, highlightcolor=CYAN_DEEP)
            ent.insert(0, value or "")
            ent.pack(side="left", fill="x", expand=True, ipady=3)
            return ent

        volc_key_e = _volc_row("API Key", self.cfg.get("voice.volc.api_key", ""), show="•")
        show_key = tk.BooleanVar(value=False)
        tk.Checkbutton(volc_box, text="显示 API Key", variable=show_key, command=lambda: volc_key_e.configure(
            show="" if show_key.get() else "•"), bg=BG, fg=MUTED, selectcolor=PANEL2,
            activebackground=BG, activeforeground=TEXT, font=self.font_small).pack(anchor="w", padx=14)
        tk.Label(volc_box, text="新版豆包语音只用 API Key（不再用 AppID / Access Token）：控制台「API Key 管理」复制一个填上"
                                "（console.volcengine.com/speech/new/setting/apikeys），并先在「开通管理」开通对应的语音合成模型。\n"
                                "填好选音色点「试听」验证。",
                 bg=BG, fg=MUTED, font=self.font_small, wraplength=int(400 * self.scale),
                 justify="left").pack(anchor="w", padx=18, pady=(0, 2))

        voice_row = tk.Frame(body, bg=BG)
        voice_row.pack(fill="x", padx=18, pady=(0, 4))
        tk.Label(voice_row, text="音色", bg=BG, fg=MUTED, font=self.font_small).pack(side="left")
        vbox = ttk.Combobox(voice_row)
        vbox.pack(side="left", fill="x", expand=True, padx=(8, 0))

        def refresh_voices(_e=None):
            eng = _engine_key(ebox.get())
            if eng == "volc":
                items = VOLC_VOICES
                cur = self.cfg.get("voice.volc.voice", VOLC_VOICES[0][0])
                volc_box.pack(fill="x", padx=0, pady=(0, 2), before=voice_row)
                body.after_idle(_body_fit)
            elif eng == "sapi":
                volc_box.pack_forget()
                body.after_idle(_body_fit)
                items = [("", "系统默认中文女声（离线）")]
                cur = ""
            else:
                volc_box.pack_forget()
                body.after_idle(_body_fit)
                items = EDGE_VOICES
                cur = self.cfg.get("voice.voice", EDGE_VOICES[0][0])
            ids = [v for v, _ in items]
            vbox.configure(values=[f"{label}  ({v})" if v else label for v, label in items])
            if cur in ids:
                vbox.current(ids.index(cur))
            else:
                vbox.set(cur)
            vbox.configure(state="normal" if eng == "volc" else "readonly")

        refresh_voices()
        ebox.bind("<<ComboboxSelected>>", refresh_voices)

        rate_row = tk.Frame(body, bg=BG)
        rate_row.pack(fill="x", padx=18, pady=4)
        tk.Label(rate_row, text="语速", bg=BG, fg=MUTED, font=self.font_small).pack(side="left")
        rbox = ttk.Combobox(rate_row, values=["-20%", "-10%", "+0%", "+5%", "+10%", "+20%"], state="readonly", width=8)
        rbox.set(self.cfg.get("voice.rate", "+5%"))
        rbox.pack(side="left", padx=8)
        tk.Label(rate_row, text="音调", bg=BG, fg=MUTED, font=self.font_small).pack(side="left", padx=(12, 0))
        pbox = ttk.Combobox(rate_row, values=["-10Hz", "+0Hz", "+8Hz", "+15Hz"], state="readonly", width=8)
        pbox.set(self.cfg.get("voice.pitch", "+0Hz"))
        pbox.pack(side="left", padx=8)

        note = tk.Label(body, text="", bg=BG, fg=MUTED, font=self.font_small,
                        wraplength=int(400 * self.scale), justify="left")
        note.pack(anchor="w", padx=18)

        def apply_voice_fields() -> str:
            eng = _engine_key(ebox.get())
            self.cfg.set("voice.engine", eng)
            self.cfg.set("voice.rate", rbox.get())
            self.cfg.set("voice.pitch", pbox.get())
            self.cfg.set("voice.volc.api_key", volc_key_e.get().strip())
            vid = _voice_id(vbox.get())
            if eng == "volc":
                self.cfg.set("voice.volc.voice", vid)
            elif eng == "edge":
                self.cfg.set("voice.voice", vid)
            return eng

        def preview():
            apply_voice_fields()
            note.configure(text="合成中…", fg=MUTED)

            def done(path, err: str, eng_used: str) -> None:
                if path and not err:
                    note.configure(text="可以了，正在播。", fg=GREEN)
                    self.speaker.say(self._test_voice_text(), interrupt=True)
                elif path:
                    name = {"edge": "Edge 语音", "sapi": "系统语音"}.get(eng_used, eng_used)
                    note.configure(text=f"主引擎不行：{err}\n已用「{name}」顶着，正在播。", fg=WARN)
                    self.speaker.say(self._test_voice_text(), interrupt=True)
                else:
                    note.configure(text=f"全部失败：{err}", fg=WARN)

            def work():
                try:
                    path = self.speaker.synthesize(self._test_voice_text())
                    res = (path, self.speaker.last_error, self.speaker.last_engine)
                except Exception as e:  # noqa: BLE001
                    res = (None, str(e), "")
                win.after(0, lambda: done(*res))

            threading.Thread(target=work, daemon=True).start()

        btn_row = tk.Frame(body, bg=BG)
        btn_row.pack(anchor="w", padx=18, pady=(2, 6))
        tk.Button(btn_row, text="试听", command=preview, bg="#0f3346", fg=CYAN, relief="flat",
                  font=self.font_small, cursor="hand2").pack(side="left")

        section("语音识别")
        stt_row = tk.Frame(body, bg=BG)
        stt_row.pack(fill="x", padx=18, pady=2)
        tk.Label(stt_row, text="识别语言", bg=BG, fg=MUTED, font=self.font_small).pack(side="left")
        sbox = ttk.Combobox(stt_row, values=["zh-CN", "zh-TW", "en-US"], state="readonly", width=8)
        sbox.set(self.cfg.get("stt.culture", "zh-CN"))
        sbox.pack(side="left", padx=8)

        section("界面")
        mode_row = tk.Frame(body, bg=BG)
        mode_row.pack(fill="x", padx=18, pady=(2, 4))
        tk.Label(mode_row, text="风格", bg=BG, fg=MUTED, font=self.font_small).pack(side="left")
        mode_vals = ["HUD（科幻面板）", "沉浸式（剧本对白）"]
        mbox = ttk.Combobox(mode_row, values=mode_vals, state="readonly")
        mbox.current(0 if self.mode == "hud" else 1)
        mbox.pack(side="left", fill="x", expand=True, padx=(8, 0))

        top_var = tk.BooleanVar(value=bool(self.cfg.get("ui.always_on_top", False)))
        tk.Checkbutton(body, text="总在最前", variable=top_var, bg=BG, fg=TEXT, selectcolor=PANEL2,
                       activebackground=BG, activeforeground=TEXT, font=self.font_small).pack(anchor="w", padx=16, pady=(6, 0))
        orb_var = tk.BooleanVar(value=bool(self.cfg.get("ui.orb_low_power", False)))
        tk.Checkbutton(body, text="低功耗模式（脑图减速，省电）", variable=orb_var, bg=BG, fg=TEXT, selectcolor=PANEL2,
                       activebackground=BG, activeforeground=TEXT, font=self.font_small).pack(anchor="w", padx=16)
        awake_var = tk.BooleanVar(value=bool(self.cfg.get("awakening.every_time", False)))
        tk.Checkbutton(body, text="每次启动都完整觉醒", variable=awake_var, bg=BG, fg=TEXT, selectcolor=PANEL2,
                       activebackground=BG, activeforeground=TEXT, font=self.font_small).pack(anchor="w", padx=16, pady=(0, 6))

        section("技能（Skills）")
        tk.Label(body, text="装一个技能包，我就多会一门手艺：遇到对口任务先读它的步骤再照做。"
                            "支持 .zip 或含 SKILL.md 的文件夹，安装后点保存生效。",
                 bg=BG, fg=MUTED, font=self.font_small, wraplength=int(400 * self.scale),
                 justify="left").pack(anchor="w", padx=18)
        skills_box = tk.Frame(body, bg=BG)
        skills_box.pack(fill="x", padx=18, pady=(4, 2))
        skill_vars: dict[str, tk.BooleanVar] = {}

        def _skills_changed() -> None:
            try:
                self.brain.set_memory()
            except Exception:
                pass
            body.after_idle(_body_fit)

        def _do_install(src: str) -> None:
            try:
                info = skills_mod.install(src)
            except skills_mod.SkillError as e:
                messagebox.showwarning("安装失败", str(e), parent=win)
                return
            except Exception as e:  # noqa: BLE001
                messagebox.showwarning("安装失败", f"安装时出错了：{e}", parent=win)
                return
            render_skills()
            _skills_changed()
            verb = "已更新" if info.get("replaced") else "已安装"
            messagebox.showinfo("技能已装好", f"{verb}技能「{info['name']}」。\n{info['description'][:120]}", parent=win)

        def install_skill_zip() -> None:
            p = filedialog.askopenfilename(parent=win, title="选择技能包（.zip）",
                                           filetypes=[("技能包", "*.zip"), ("所有文件", "*.*")])
            if p:
                _do_install(p)

        def install_skill_dir() -> None:
            p = filedialog.askdirectory(parent=win, title="选择技能文件夹（里面要有 SKILL.md）")
            if p:
                _do_install(p)

        def open_skill_dir() -> None:
            try:
                skills_mod.ensure_dir()
                os.startfile(str(skills_mod.SKILLS_DIR))
            except Exception as e:  # noqa: BLE001
                messagebox.showwarning("打不开目录", str(e), parent=win)

        def remove_skill(sid: str, sname: str) -> None:
            if not messagebox.askyesno("卸载技能", f"确定删除技能「{sname}」吗？\n"
                                                   "只删除已安装的副本，原始技能包不受影响。", parent=win):
                return
            try:
                skills_mod.uninstall(sid)
            except Exception as e:  # noqa: BLE001
                messagebox.showwarning("卸载失败", str(e), parent=win)
                return
            render_skills()
            _skills_changed()

        def render_skills() -> None:
            for w in skills_box.winfo_children():
                w.destroy()
            skill_vars.clear()
            items = skills_mod.scan()
            if not items:
                tk.Label(skills_box, text="（还没有安装技能）", bg=BG, fg=DIM,
                         font=self.font_small).pack(anchor="w")
                return
            for s in items:
                row = tk.Frame(skills_box, bg=BG)
                row.pack(fill="x", pady=1)
                var = tk.BooleanVar(value=bool(s["enabled"]))
                skill_vars[s["id"]] = var
                tk.Checkbutton(row, variable=var, bg=BG, activebackground=BG, selectcolor=PANEL2,
                               highlightthickness=0, bd=0, cursor="hand2").pack(side="left")
                tk.Label(row, text=s["name"], bg=BG, fg=TEXT, font=self.font_small).pack(side="left")
                desc = " ".join((s["description"] or "").split())
                if desc:
                    tk.Label(row, text=f" · {desc[:16]}{'…' if len(desc) > 16 else ''}", bg=BG, fg=MUTED,
                             font=self.font_small).pack(side="left")
                tk.Button(row, text="删除", command=lambda sid=s["id"], nm=s["name"]: remove_skill(sid, nm),
                          bg=BG, fg=WARN, relief="flat", activebackground=PANEL2, activeforeground=WARN,
                          font=self.font_small, cursor="hand2", bd=0, highlightthickness=0,
                          padx=4).pack(side="right")

        skills_btn_row = tk.Frame(body, bg=BG)
        skills_btn_row.pack(anchor="w", padx=18, pady=(2, 6))
        for txt, cmd in (("安装技能包…", install_skill_zip), ("从文件夹安装…", install_skill_dir),
                         ("打开技能目录", open_skill_dir)):
            tk.Button(skills_btn_row, text=txt, command=cmd, bg="#0f3346", fg=CYAN, relief="flat",
                      font=self.font_small, cursor="hand2", padx=6).pack(side="left", padx=(0, 5))
        render_skills()

        section("微信文件传输助手（唤醒词指令）")
        tk.Label(body, text="监听电脑端微信的「文件传输助手」：新消息里含唤醒词（默认是名字连说两遍，如「小信小信 今日工作简报」）"
                            "就当指令执行，办完把结果回发到文件传输助手。需要电脑端微信已登录、主窗口打开着。",
                 bg=BG, fg=MUTED, font=self.font_small, wraplength=int(400 * self.scale),
                 justify="left").pack(anchor="w", padx=18)
        wx_on_var = tk.BooleanVar(value=bool(self.cfg.get("wechat.enabled", True)))
        tk.Checkbutton(body, text="开启文件传输助手监听", variable=wx_on_var, bg=BG, fg=TEXT, selectcolor=PANEL2,
                       activebackground=BG, activeforeground=TEXT, font=self.font_small).pack(anchor="w", padx=16, pady=(4, 0))
        wx_wake_e = field("唤醒词（留空 = 名字连说两遍；多个用 | 分隔）", self.cfg.get("wechat.wake", ""))
        tk.Label(body, text=f"当前生效的唤醒词：{'、'.join(wechat_mod.wake_words(self.cfg))}", bg=BG, fg=MUTED,
                 font=self.font_small).pack(anchor="w", padx=18)
        wx_row = tk.Frame(body, bg=BG)
        wx_row.pack(anchor="w", padx=18, pady=(4, 8))
        wx_btn = tk.Button(wx_row, text="检测微信", bg="#0f3346", fg=CYAN, relief="flat",
                           font=self.font_small, cursor="hand2", padx=8)
        wx_btn.pack(side="left", anchor="n")
        wx_state = tk.Label(wx_row, text="", bg=BG, fg=MUTED, font=self.font_small,
                            wraplength=int(280 * self.scale), justify="left")
        wx_state.pack(side="left", padx=(8, 0))

        def wx_test_done(res: dict) -> None:
            try:
                if not win.winfo_exists():
                    return
            except Exception:
                return
            wx_btn.configure(state="normal", text="检测微信")
            st = res.get("state")
            detail = str(res.get("detail") or res.get("error") or "")[:80]
            wx_state.configure(text=f"{wechat_mod.state_label(st)}——{detail}",
                               fg=GREEN if st == "watching" else WARN)

        def test_wechat() -> None:
            wx_btn.configure(state="disabled", text="检测中…")
            wx_state.configure(text="正在看微信窗口…", fg=VIOLET)

            def work() -> None:
                try:
                    res = wechat_mod.diagnose(self.cfg)
                except Exception as e:  # noqa: BLE001
                    res = {"state": "error", "detail": str(e)}
                self.q.put(("wechat_test", res))

            self._settings_wx_cb = wx_test_done
            threading.Thread(target=work, name="wx-test", daemon=True).start()

        self._settings_wx_cb = None
        wx_btn.configure(command=test_wechat)

        section("定时任务")
        tk.Label(body, text="到点自动办事：办完在界面里说一遍，结果（含生成的 Word / 压缩包等文件）发到微信文件传输助手；"
                            "也可以直接对她说「每天 8:00 生成今日工作简报」「每周一 9:00 总结上周工作」「明天下午3点提醒我开会」。",
                 bg=BG, fg=MUTED, font=self.font_small, wraplength=int(400 * self.scale),
                 justify="left").pack(anchor="w", padx=18)
        sched_box = tk.Frame(body, bg=BG)
        sched_box.pack(fill="x", padx=18, pady=(4, 2))

        def remove_sched(sid, sname: str) -> None:
            if not messagebox.askyesno("删除定时任务", f"确定删除定时任务「{sname}」吗？", parent=win):
                return
            try:
                scheduler_mod.remove_task(str(sid))
            except Exception as e:  # noqa: BLE001
                messagebox.showwarning("删除失败", str(e), parent=win)
                return
            render_schedules()

        def _toggle_sched(sid, var) -> None:
            try:
                scheduler_mod.set_enabled(str(sid), bool(var.get()))
            except Exception:
                pass

        def render_schedules() -> None:
            for w in sched_box.winfo_children():
                w.destroy()
            try:
                items = scheduler_mod.load()
            except Exception:
                items = []
            if not items:
                tk.Label(sched_box, text="（还没有定时任务）", bg=BG, fg=DIM,
                         font=self.font_small).pack(anchor="w")
            for st in items:
                row = tk.Frame(sched_box, bg=BG)
                row.pack(fill="x", pady=1)
                on = bool(st.get("enabled", True))
                var = tk.BooleanVar(value=on)
                tk.Checkbutton(row, variable=var, command=lambda tid=st.get("id"), v=var: _toggle_sched(tid, v),
                               bg=BG, activebackground=BG, selectcolor=PANEL2, highlightthickness=0, bd=0,
                               cursor="hand2").pack(side="left")
                tk.Label(row, text=str(st.get("name") or "定时任务"), bg=BG, fg=TEXT if on else DIM,
                         font=self.font_small).pack(side="left")
                tk.Label(row, text=f" · {scheduler_mod.describe(st)} › {str(st.get('prompt', ''))[:14]}",
                         bg=BG, fg=CYAN if on else DIM, font=self.font_small).pack(side="left")
                tk.Button(row, text="删除", command=lambda tid=st.get("id"), nm=st.get("name", ""): remove_sched(tid, nm),
                          bg=BG, fg=WARN, relief="flat", activebackground=PANEL2, activeforeground=WARN,
                          font=self.font_small, cursor="hand2", bd=0, highlightthickness=0,
                          padx=4).pack(side="right")
            body.after_idle(_body_fit)

        def open_sched_dialog() -> None:
            dlg = tk.Toplevel(win)
            dlg.title("新建定时任务")
            dlg.configure(bg=BG)
            dlg.transient(win)
            dlg.grab_set()
            tk.Label(dlg, text="新建定时任务", bg=BG, fg=TEXT, font=self.font_title).pack(anchor="w", padx=16, pady=(12, 6))

            def dfield(label):
                tk.Label(dlg, text=label, bg=BG, fg=MUTED, font=self.font_small).pack(anchor="w", padx=16)
                e = tk.Entry(dlg, bg="#0a1622", fg=TEXT, relief="flat", insertbackground=CYAN, font=self.font_body,
                             highlightthickness=1, highlightbackground=LINE, highlightcolor=CYAN_DEEP)
                e.pack(fill="x", padx=16, ipady=3, pady=(0, 4))
                return e

            name_e2 = dfield("任务名称（可空，自动从要做的事里取）")
            prompt_e = dfield("要做什么（到点时交给数字员工执行，如：生成今日工作简报）")

            freq_row = tk.Frame(dlg, bg=BG)
            freq_row.pack(fill="x", padx=16, pady=(2, 4))
            tk.Label(freq_row, text="频率", bg=BG, fg=MUTED, font=self.font_small, width=5, anchor="w").pack(side="left")
            freq_labels = ["每天", "每个工作日（周一到周五）", "每周", "每月", "仅一次（指定日期）"]
            freq_keys = ["daily", "weekdays", "weekly", "monthly", "once"]
            fbox = ttk.Combobox(freq_row, values=freq_labels, state="readonly")
            fbox.current(0)
            fbox.pack(side="left", fill="x", expand=True, padx=(6, 0))

            time_row = tk.Frame(dlg, bg=BG)
            time_row.pack(fill="x", padx=16, pady=(0, 4))
            tk.Label(time_row, text="时间", bg=BG, fg=MUTED, font=self.font_small, width=5, anchor="w").pack(side="left")
            time_e = tk.Entry(time_row, bg="#0a1622", fg=TEXT, relief="flat", insertbackground=CYAN, font=self.font_body,
                              highlightthickness=1, highlightbackground=LINE, highlightcolor=CYAN_DEEP, width=8)
            time_e.insert(0, "08:00")
            time_e.pack(side="left", padx=(6, 4))
            tk.Label(time_row, text="24 小时制，如 08:00、17:30", bg=BG, fg=DIM, font=self.font_small).pack(side="left")

            wd_row = tk.Frame(dlg, bg=BG)
            tk.Label(wd_row, text="周几", bg=BG, fg=MUTED, font=self.font_small, width=5, anchor="w").pack(side="left")
            wd_box = ttk.Combobox(wd_row, values=[f"周{c}" for c in scheduler_mod.WD_CN], state="readonly", width=6)
            wd_box.current(0)
            wd_box.pack(side="left", padx=(6, 0))

            day_row = tk.Frame(dlg, bg=BG)
            tk.Label(day_row, text="几号", bg=BG, fg=MUTED, font=self.font_small, width=5, anchor="w").pack(side="left")
            day_e = tk.Entry(day_row, bg="#0a1622", fg=TEXT, relief="flat", insertbackground=CYAN, font=self.font_body,
                             highlightthickness=1, highlightbackground=LINE, highlightcolor=CYAN_DEEP, width=6)
            day_e.insert(0, "1")
            day_e.pack(side="left", padx=(6, 4))
            tk.Label(day_row, text="每月 1-31 号（小月按当月最后一天）", bg=BG, fg=DIM, font=self.font_small).pack(side="left")

            date_row = tk.Frame(dlg, bg=BG)
            tk.Label(date_row, text="日期", bg=BG, fg=MUTED, font=self.font_small, width=5, anchor="w").pack(side="left")
            date_e = tk.Entry(date_row, bg="#0a1622", fg=TEXT, relief="flat", insertbackground=CYAN, font=self.font_body,
                              highlightthickness=1, highlightbackground=LINE, highlightcolor=CYAN_DEEP, width=12)
            date_e.insert(0, datetime.now().strftime("%Y-%m-%d"))
            date_e.pack(side="left", padx=(6, 4))
            tk.Label(date_row, text="如 2026-12-31（也可写 明天）", bg=BG, fg=DIM, font=self.font_small).pack(side="left")

            def sync_rows(_e=None):
                for r in (wd_row, day_row, date_row):
                    r.pack_forget()
                key = freq_keys[fbox.current()]
                if key == "weekly":
                    wd_row.pack(fill="x", padx=16, pady=(0, 4))
                elif key == "monthly":
                    day_row.pack(fill="x", padx=16, pady=(0, 4))
                elif key == "once":
                    date_row.pack(fill="x", padx=16, pady=(0, 4))

            fbox.bind("<<ComboboxSelected>>", sync_rows)

            to_row = tk.Frame(dlg, bg=BG)
            to_row.pack(fill="x", padx=16, pady=(2, 4))
            tk.Label(to_row, text="结果", bg=BG, fg=MUTED, font=self.font_small, width=5, anchor="w").pack(side="left")
            to_box = ttk.Combobox(to_row, values=["发到微信文件传输助手（同时在界面显示）", "只在界面里显示和播报"],
                                  state="readonly")
            to_box.current(0)
            to_box.pack(side="left", fill="x", expand=True, padx=(6, 0))

            tip = tk.Label(dlg, text="", bg=BG, fg=WARN, font=self.font_small,
                           wraplength=int(340 * self.scale), justify="left")
            tip.pack(anchor="w", padx=16, pady=(0, 4))

            def save_sched() -> None:
                key = freq_keys[fbox.current()]
                ok_, msg_, _task = scheduler_mod.add_task(
                    name=name_e2.get().strip(), prompt=prompt_e.get().strip(), repeat=key,
                    time=time_e.get().strip(),
                    weekday=wd_box.current() + 1 if key == "weekly" else None,
                    day=day_e.get().strip() if key == "monthly" else None,
                    date=date_e.get().strip() if key == "once" else "",
                    deliver="wechat" if to_box.current() == 0 else "local")
                if not ok_ or _task is None:
                    tip.configure(text=msg_)
                    return
                render_schedules()
                dlg.destroy()

            btm = tk.Frame(dlg, bg=BG)
            btm.pack(fill="x", padx=16, pady=(4, 12))
            tk.Button(btm, text="取消", command=dlg.destroy, bg=PANEL2, fg=MUTED, relief="flat",
                      font=self.font_small, cursor="hand2", padx=10).pack(side="right")
            tk.Button(btm, text="保存任务", command=save_sched, bg="#0f3346", fg=CYAN, relief="flat",
                      font=self.font_body, cursor="hand2", padx=10).pack(side="right", padx=(0, 6))
            sync_rows()
            dlg.update_idletasks()
            w_ = int(380 * self.scale)
            h_ = min(dlg.winfo_reqheight(), int(560 * self.scale))
            _, _, ww_, wh_ = winapi.work_area()
            dlg.geometry(f"{w_}x{h_}+{max(0, (ww_ - w_) // 2)}+{max(0, (wh_ - h_) // 3)}")

        sched_btn_row = tk.Frame(body, bg=BG)
        sched_btn_row.pack(anchor="w", padx=18, pady=(2, 8))
        tk.Button(sched_btn_row, text="新建定时任务…", command=open_sched_dialog, bg="#0f3346",
                  fg=CYAN, relief="flat", font=self.font_small, cursor="hand2", padx=6).pack(side="left")
        tk.Label(sched_btn_row, text="勾选 = 启用，取消勾选 = 停用（即时生效）", bg=BG, fg=DIM,
                 font=self.font_small).pack(side="left", padx=(8, 0))
        render_schedules()

        # 版本与更新（永远放在设置页最底部）
        section("更新（公开仓库自动升级）")
        tk.Label(body, text="启动后自动检查公开仓库的新版本：发现新版就下载安装，空闲时重启生效（只覆盖程序文件，"
                            "不动 data 里的资料和设置）。国内访问 GitHub 慢时，可在 data\\config.json 的 update.mirror 填加速地址。",
                 bg=BG, fg=MUTED, font=self.font_small, wraplength=int(400 * self.scale),
                 justify="left").pack(anchor="w", padx=18)
        upd_on_var = tk.BooleanVar(value=bool(self.cfg.get("update.enabled", True)))
        upd_auto_var = tk.BooleanVar(value=bool(self.cfg.get("update.auto", True)))
        tk.Checkbutton(body, text="启动时自动检查新版本", variable=upd_on_var, bg=BG, fg=TEXT, selectcolor=PANEL2,
                       activebackground=BG, activeforeground=TEXT, font=self.font_small).pack(anchor="w", padx=16, pady=(4, 0))
        tk.Checkbutton(body, text="自动更新（下载安装并重启；关掉则只提示，等你说「立即更新」）", variable=upd_auto_var,
                       bg=BG, fg=TEXT, selectcolor=PANEL2, activebackground=BG, activeforeground=TEXT,
                       font=self.font_small).pack(anchor="w", padx=16)
        upd_row = tk.Frame(body, bg=BG)
        upd_row.pack(anchor="w", padx=18, pady=(4, 8))
        upd_btn = tk.Button(upd_row, text="检查更新", bg="#0f3346", fg=CYAN, relief="flat",
                            font=self.font_small, cursor="hand2", padx=8)
        upd_btn.pack(side="left")
        upd_state = tk.Label(upd_row, text=f"当前版本 v{updater_mod.VERSION}", bg=BG, fg=MUTED, font=self.font_small)
        upd_state.pack(side="left", padx=(8, 0))

        def check_update_click() -> None:
            upd_btn.configure(state="disabled", text="检查中…")
            upd_state.configure(text=f"当前 v{updater_mod.VERSION} · 正在检查…", fg=VIOLET)

            def work() -> None:
                try:
                    res = updater_mod.check_and_prepare(self.cfg, auto=False)
                except Exception as e:  # noqa: BLE001
                    res = {"ok": False, "error": str(e)}
                self.q.put(("update_manual", res))

            def done(res: dict) -> None:
                try:
                    if not win.winfo_exists():
                        return
                except Exception:
                    return
                upd_btn.configure(state="normal", text="检查更新")
                cur = res.get("current") or updater_mod.VERSION
                if not res.get("ok"):
                    err = str(res.get("error") or "网络不通")[:160]
                    upd_state.configure(text=f"检查失败：{err}", fg=WARN)
                    return
                if not res.get("has_update"):
                    upd_state.configure(text=f"已是最新版本 v{cur}", fg=GREEN)
                    messagebox.showinfo("已是最新版本", f"当前 v{cur}，公开仓库里没有更新的版本。", parent=win)
                    return
                latest = res.get("latest") or ""
                if res.get("prepared"):
                    upd_state.configure(text=f"新版本 v{latest} 已下载安装，重启后生效", fg=GREEN)
                    messagebox.showinfo("发现新版本",
                                        f"发现新版本 v{latest}（当前 v{cur}），已经下载安装好。\n\n"
                                        "重启程序后生效：关掉重开，或对我说「立即更新」。", parent=win)
                else:
                    err = str(res.get("error") or "网络原因")[:160]
                    upd_state.configure(text=f"发现新版本 v{latest}，但下载失败", fg=WARN)
                    messagebox.showwarning("新版本下载失败",
                                           f"发现新版本 v{latest}，但下载没成功：\n{err}\n\n稍后再试即可。", parent=win)

            self._settings_update_cb = done
            threading.Thread(target=work, name="update-check", daemon=True).start()

        self._settings_update_cb = None
        upd_btn.configure(command=check_update_click)

        def save():
            org_v = org_e.get().strip() or DEFAULT_ORG
            email_v = email_e.get().strip()
            code_v = auth_e.get().strip()
            kb_new = kb_e.get().strip().strip('"') or DEFAULT_KB_ROOT
            pkb_new = pkb_e.get().strip().strip('"')
            if email_v and "@" not in email_v:
                messagebox.showwarning("邮箱格式不对", f"工作邮箱看起来不像邮箱：\n{email_v}", parent=win)
                return
            if not Path(kb_new).exists():
                messagebox.showwarning("路径不存在", f"找不到工作资料文件夹：\n{kb_new}\n\n请检查盘符 / 网络连接后再保存。", parent=win)
                return
            if pkb_new:
                if not Path(pkb_new).exists():
                    messagebox.showwarning("路径不存在", f"找不到个人资料文件夹：\n{pkb_new}\n\n请检查盘符 / 网络连接后再保存。", parent=win)
                    return
                if os.path.normcase(os.path.normpath(pkb_new)) == os.path.normcase(os.path.normpath(kb_new)):
                    messagebox.showwarning("文件夹不能相同", "个人资料文件夹不能和工作资料文件夹相同，否则公私资料会混在一起。", parent=win)
                    return
            old_root = self.cfg.get("kb.root", DEFAULT_KB_ROOT) or ""
            root_changed = os.path.normcase(os.path.normpath(str(old_root))) != os.path.normcase(os.path.normpath(kb_new))
            old_pkb = (self.cfg.get("kb.personal_root", "") or "").strip()
            pkb_changed = os.path.normcase(os.path.normpath(old_pkb)) != os.path.normcase(os.path.normpath(pkb_new))

            self.cfg.set("agent_name", name_e.get().strip() or DEFAULT_AGENT_NAME)
            self.cfg.set("user_name", user_e.get().strip())
            self.cfg.set("work.org", org_v)
            self.cfg.set("work.email", email_v)
            self.cfg.set("work.email_auth_code", code_v)
            self.cfg.set("llm.base_url", base_e.get().strip())
            self.cfg.set("llm.model", model_e.get().strip() or "deepseek-chat")
            self.cfg.set("llm.api_key", key_e.get().strip())
            self.cfg.set("vision.base_url", vis_base_e.get().strip())
            self.cfg.set("vision.model", vis_model_e.get().strip())
            self.cfg.set("vision.api_key", vis_key_e.get().strip())
            self.cfg.set("kb.root", kb_new)
            self.cfg.set("kb.personal_root", pkb_new)
            apply_voice_fields()
            self.cfg.set("stt.culture", sbox.get())
            self.cfg.set("ui.always_on_top", bool(top_var.get()))
            self.cfg.set("ui.orb_low_power", bool(orb_var.get()))
            self.cfg.set("awakening.every_time", bool(awake_var.get()))
            self.cfg.set("update.enabled", bool(upd_on_var.get()))
            self.cfg.set("update.auto", bool(upd_auto_var.get()))
            self.cfg.set("wechat.enabled", bool(wx_on_var.get()))
            self.cfg.set("wechat.wake", wx_wake_e.get().strip())
            new_mode = "hud" if mbox.current() == 0 else "script"
            mode_changed = new_mode != self.mode
            self.cfg.set("ui.mode", new_mode)
            try:
                self.orb.interval = 140 if orb_var.get() else 70
            except Exception:
                pass
            self.root.attributes("-topmost", bool(top_var.get()))
            self.cfg.save()
            try:
                if self.wx is not None:
                    self.wx.poke()
            except Exception:
                pass
            for sid, var in skill_vars.items():
                try:
                    skills_mod.set_enabled(sid, bool(var.get()))
                except Exception:
                    pass
            self.agent_name = self.cfg.get("agent_name", DEFAULT_AGENT_NAME) or DEFAULT_AGENT_NAME
            # 工作信息同步：memory.json（recall 可查）+ 工作台起草用的单位/邮箱
            try:
                if hasattr(self.brain, "tools") and hasattr(self.brain.tools, "sync_memory_from_config"):
                    self.brain.tools.sync_memory_from_config()
            except Exception:
                pass
            try:
                if self.desk is not None:
                    self.desk.DEPT = org_v
                    self.desk.SIGN = re.sub(r"(信息部|信息中心|电教馆|教研室|教研部|办公室)$", "", org_v) or org_v
                    if email_v:
                        self.desk.EMAIL = email_v
            except Exception:
                pass
            self.brain.set_memory()
            self.root.title(f"{self.agent_name} · DIGI Agent")
            try:
                self.hud.itemconfigure("name", text=self.agent_name)
            except Exception:
                pass
            # 工作 / 个人资料文件夹变化 → 更新根目录并自动重建索引
            if root_changed and self.kb is not None:
                try:
                    self.kb.root = Path(kb_new)
                    self.kb.meta, self.kb.chunks, self.kb.stats_data = [], [], {}
                    self.kb._postings = None
                except Exception:
                    pass
            if pkb_changed and self.pkb is not None:
                try:
                    self.pkb.root = Path(pkb_new) if pkb_new else None
                    self.pkb.meta, self.pkb.chunks, self.pkb.stats_data = [], [], {}
                    self.pkb._postings = None
                except Exception:
                    pass
            if root_changed or pkb_changed:
                self.root.after(200, self.rebuild_kb)
            self.set_status("配置已保存", GREEN)
            if mode_changed:
                messagebox.showinfo("界面风格已切换", f"重开一次{self.agent_name}就会换成新样式。", parent=win)
            win.destroy()

        tk.Button(btns, text="保存", command=save, bg="#0f3346", fg=CYAN, relief="flat",
                  font=self.font_body, cursor="hand2", width=10).pack(side="right")
        tk.Button(btns, text="取消", command=win.destroy, bg=PANEL2, fg=MUTED, relief="flat",
                  font=self.font_body, cursor="hand2", width=8).pack(side="right", padx=8)

        def fit():
            win.update_idletasks()
            _, _, ww, wh = winapi.work_area()
            w = min(int(450 * self.scale), max(330, ww - 80))
            h = min(int(740 * self.scale), max(420, wh - 40))
            win.geometry(f"{w}x{h}+{max(0, (ww - w) // 2)}+{max(0, (wh - h) // 3)}")

        win.after(30, fit)


def _voice_id(label: str) -> str:
    if "(" in label and label.rstrip().endswith(")"):
        return label.rsplit("(", 1)[1].rstrip(")")
    return label


def _engine_key(label: str) -> str:
    if "火山" in label or "豆包" in label:
        return "volc"
    if "本地" in label:
        return "sapi"
    return "edge"
