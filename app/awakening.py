"""觉醒：启动时扫一遍资料库、台账、待办，再开口报到。"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from typing import Callable

from .config import DEFAULTS
from .logs import data_dir


def scan(kb=None, desk=None, has_llm: bool = False, pkb=None) -> dict:
    facts: dict = {"has_llm": has_llm, "clock": _clock(datetime.now())}
    try:
        if kb is not None:
            st = kb.stats()
            facts["files"] = st.get("files", 0)
            facts["size_gb"] = st.get("size_gb", 0)
            facts["docs"] = st.get("docs_indexed", 0)
            facts["chunks"] = st.get("chunks", 0)
            by_year = st.get("by_year") or {}
            ys = sorted(int(k) for k in by_year if str(k).isdigit())
            if ys:
                facts["year_min"], facts["year_max"] = ys[0], ys[-1]
            rec = kb.recent(1)
            if rec:
                f = rec[0]
                facts["latest_name"] = f["name"]
                facts["latest_date"] = datetime.fromtimestamp(f["mtime"]).strftime("%m月%d日")
    except Exception:
        pass
    try:
        if pkb is not None and getattr(pkb, "available", False):
            facts["personal_files"] = pkb.stats().get("files", 0)
    except Exception:
        pass
    try:
        if desk is not None:
            led = desk.ledger()
            year = str(datetime.now().year)
            yled = [e for e in led if (e.get("date") or "").startswith(year)]
            facts["ledger_count"] = len(yled)
            if led:
                last = led[-1]
                facts["last_ledger_date"] = last.get("date", "")
                facts["last_ledger"] = (last.get("content") or "")[:42]
            todos = [e for e in desk.todos() if not e.get("done")]
            facts["todo_count"] = len(todos)
            if todos:
                nxt = min(todos, key=lambda x: x.get("due") or "9999")
                facts["next_todo"] = (nxt.get("text") or "")[:24]
                facts["next_due"] = nxt.get("due") or ""
    except Exception:
        pass
    return facts


def _clock(now: datetime) -> str:
    h = now.hour
    if 5 <= h < 9:
        return "早上"
    if 9 <= h < 12:
        return "上午"
    if 12 <= h < 14:
        return "中午"
    if 14 <= h < 18:
        return "下午"
    if 18 <= h < 23:
        return "晚上"
    return "夜深了"


def _pick(config, dotted: str, fallback: str) -> str:
    """从设置里取值；没设置或为空时退回默认值。"""
    try:
        if config is not None:
            v = config.get(dotted, "")
            if v is not None and str(v).strip():
                return str(v).strip()
    except Exception:
        pass
    return fallback


def compose(facts: dict, config=None, first_time: bool = True) -> list[str]:
    name = _pick(config, "agent_name", DEFAULTS["agent_name"])
    org = _pick(config, "work.org", DEFAULTS["work"]["org"]).rstrip("的")
    lines: list[str] = []
    if first_time:
        lines.append("我又觉醒了……")
        lines.append(f"我是{name}，{org}的数字员工。")
        if facts.get("files"):
            y0, y1 = facts.get("year_min"), facts.get("year_max")
            span = ""
            if y0 and y1:
                span = f"，从 {y0} 年到 {y1} 年的材料都在。" if y0 != y1 else f"，{y0} 年的材料都在。"
            lines.append(
                f"刚把资料库从头翻了一遍：{facts['files']} 份资料、{facts.get('size_gb', 0)} G，"
                f"{facts.get('docs', 0)} 篇文档已经读进脑子里{span or '。'}")
        if facts.get("ledger_count"):
            tail = ""
            if facts.get("last_ledger"):
                tail = f"最近一条是 {facts.get('last_ledger_date', '')}：{facts['last_ledger']}"
            lines.append(f"今年工作台账记了 {facts['ledger_count']} 条。{tail}")
        else:
            lines.append("台账本上还是空的，等你带我记下第一笔。")
        if facts.get("todo_count"):
            due = f"，最近一件「{facts.get('next_todo', '')}」" + (f" {facts['next_due']} 截止" if facts.get("next_due") else "")
            lines.append(f"待办里还压着 {facts['todo_count']} 件事{due}。")
        else:
            lines.append("待办清单是空的，今天可以专心干正事。")
        if facts.get("has_llm"):
            lines.append("大模型大脑已接通，能查、能写、能跑腿。")
        else:
            lines.append("大模型还没接通，不过本地资料库、写材料、台账待办照样能干活。")
        lines.append("电脑是你的，工作资料库是单位的，个人资料库是你自己的，我是住在这儿的那位数字同事。")
        lines.append("今天想干点啥？查资料、写材料、记台账，或者随便聊两句都行。")
    else:
        lines.append(f"{name}重新上线。")
        lines.append(f"{facts.get('clock', '')}好。资料库 {facts.get('files', 0)} 份资料在线，待办 {facts.get('todo_count', 0)} 项。")
        lines.append("今天先干哪件？")
    return lines


def run(lines: list[str], on_line: Callable[[str], None], say: Callable[[str], None],
        stop_event: threading.Event | None = None, gap: float = 0.3) -> None:
    stop_event = stop_event or threading.Event()
    for text in lines:
        if stop_event.is_set():
            return
        on_line(text)
        say(text)
        wait = min(6.5, 1.0 + len(text) * 0.15) + gap
        end = time.time() + wait
        while time.time() < end:
            if stop_event.is_set():
                return
            time.sleep(0.05)
