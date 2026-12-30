# -*- coding: utf-8 -*-
"""定时任务：每天 / 每个工作日 / 每周几 / 每月几号 / 某天几点 自动让数字员工办事。

任务存在 data/schedules.json；界面每 10 秒调用一次 claim_due()：
到点的任务先把 last_run 写回（保证同一时段只触发一次），再交给界面线程走
「大脑执行 → 界面回复 → 可选发到微信文件传输助手（含结果文件）」流程。

任务字段：
  id, name, prompt, repeat(daily/weekdays/weekly/monthly/once), time(HH:MM),
  weekday(1-7，weekly 用), day(1-31，monthly 用), date(YYYY-MM-DD，once 用),
  deliver(wechat/local), enabled, created_at, last_run, last_result, run_count
"""
from __future__ import annotations

import calendar
import json
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

from .logs import data_dir

SCHED_PATH = data_dir() / "schedules.json"
LOCK = threading.RLock()
WD_CN = "一二三四五六日"
GRACE = 600          # 到点后 10 分钟内仍补跑；超过算错过（等下一个周期）
MAX_TASKS = 60

TIME_RE = re.compile(
    r"(凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|晚间|夜里|夜间)?\s*"
    r"(\d{1,2})\s*(?:[:：]|点|时)\s*(半|\d{1,2})?\s*分?")

_REPEAT_ALIASES = {
    "daily": "daily", "每天": "daily", "每日": "daily", "天天": "daily", "everyday": "daily", "day": "daily",
    "weekdays": "weekdays", "工作日": "weekdays", "每个工作日": "weekdays", "周一到周五": "weekdays",
    "周一至周五": "weekdays", "workday": "weekdays", "workdays": "weekdays",
    "weekly": "weekly", "每周": "weekly", "每星期": "weekly", "每礼拜": "weekly", "星期": "weekly", "week": "weekly",
    "monthly": "monthly", "每月": "monthly", "月": "monthly", "month": "monthly",
    "once": "once", "一次": "once", "仅一次": "once", "单次": "once", "某天": "once", "指定日期": "once",
    "日期": "once", "one": "once", "date": "once",
}


def _now() -> datetime:
    return datetime.now()


def _parse_dt(value) -> datetime | None:
    s2 = str(value or "").strip().replace("T", " ")
    if not s2:
        return None
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16)):
        try:
            return datetime.strptime(s2[:n], fmt)
        except Exception:
            continue
    return None


# ---------------------------------------------------------------- 存取

def load(path: Path | None = None) -> list[dict]:
    p = Path(path) if path is not None else SCHED_PATH
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    return [t for t in data if isinstance(t, dict)] if isinstance(data, list) else []


def _save(tasks: list[dict], path: Path | None = None) -> None:
    p = Path(path) if path is not None else SCHED_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


# ---------------------------------------------------------------- 解析

def parse_time(value) -> tuple[int, int] | None:
    """把 '8:00' / '8' / '8点' / '8点半' / '下午3点10分' / '20：30' 解析成 (时, 分)；无效返回 None。"""
    s = str(value if value is not None else "").strip()
    if not s:
        return None
    if re.fullmatch(r"\d{1,2}", s):
        hh = int(s)
        return (hh, 0) if 0 <= hh <= 23 else None
    m = TIME_RE.search(s)
    if not m:
        return None
    period, hh, mm = m.group(1), int(m.group(2)), m.group(3)
    if mm == "半":
        minute = 30
    elif mm:
        minute = int(mm)
    else:
        minute = 0
    if period in ("下午", "傍晚", "晚上", "晚间", "夜里", "夜间") and hh < 12:
        hh += 12
    elif period == "中午" and hh < 12:
        hh += 12
    elif period in ("凌晨",) and hh == 12:
        hh = 0
    if not (0 <= hh <= 23 and 0 <= minute <= 59):
        return None
    return hh, minute


def parse_weekday(value) -> int:
    """周几 → 1(周一) … 7(周日)；解析不了返回 0。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value if 1 <= value <= 7 else 0
    s = str(value if value is not None else "").strip()
    if not s:
        return 0
    if re.fullmatch(r"[1-7]", s):
        return int(s)
    if re.search(r"[日天七7]\s*$", s) or s in ("日", "天", "七", "7"):
        return 7
    m = re.search(r"([一二三四五六])", s)
    if m:
        return "一二三四五六".index(m.group(1)) + 1
    return 0


def norm_repeat(repeat, weekday=None, day=None, date="") -> str:
    s = str(repeat if repeat is not None else "").strip()
    low = s.lower()
    if low in _REPEAT_ALIASES:
        return _REPEAT_ALIASES[low]
    if re.search(r"每?(?:个)?工作日|周[一1]到周?[五5]|周[一1]至周?[五5]", s):
        return "weekdays"
    if re.search(r"每(?:个)?(?:周|星期|礼拜)", s):
        return "weekly"
    if re.search(r"每(?:个)?月", s):
        return "monthly"
    if re.search(r"每天|每日|天天", s):
        return "daily"
    if re.search(r"一次|单次|某天|指定", s):
        return "once"
    if str(date or "").strip():
        return "once"
    if str(weekday or "").strip() not in ("", "0", "None") and not str(day or "").strip():
        return "weekly"
    if str(day or "").strip() not in ("", "0", "None"):
        return "monthly"
    return ""


def norm_deliver(deliver) -> str:
    s = str(deliver if deliver is not None else "").strip().lower()
    if s in ("local", "本地", "界面", "仅界面", "只在界面", "只在本地", "不进微信", "不发微信", "不用发微信",
             "none", "ui"):
        return "local"
    return "wechat"


def _auto_name(prompt: str) -> str:
    s = str(prompt or "").strip()
    for _ in range(3):
        old = s
        s = re.sub(r"^(?:帮我|帮忙|请|给我|为我|把|将|提醒我|提醒|通知我|告诉我|发个|发|推送|"
                   r"生成|写|做|导出|整理|汇总|准备|查一下|查|看看|查看|播报|更新)+", "", s)
        s = re.sub(r"^[，,。：:\s]+", "", s)
        if s == old:
            break
    s = re.sub(r"[。！!？?～~，,]+$", "", s)
    return (s[:12] or "定时任务").strip()


def _fmt(hh: int, mm: int) -> str:
    return f"{hh:02d}:{mm:02d}"


def describe(task: dict) -> str:
    """任务频率的人话描述，如「每天 08:00」「每周一 09:00」。"""
    tm = parse_time(task.get("time", "")) or (8, 0)
    hhmm = _fmt(*tm)
    rep = task.get("repeat")
    if rep == "daily":
        return f"每天 {hhmm}"
    if rep == "weekdays":
        return f"每个工作日 {hhmm}"
    if rep == "weekly":
        wd = parse_weekday(task.get("weekday"))
        return f"每周{WD_CN[wd - 1] if 1 <= wd <= 7 else '?'} {hhmm}"
    if rep == "monthly":
        return f"每月{int(task.get('day') or 0)}号 {hhmm}"
    if rep == "once":
        return f"{task.get('date') or '?'} {hhmm}（仅一次）"
    return hhmm


def _to_dt(y: int, m: int, d: int, hh: int, mm: int) -> datetime:
    return datetime(y, m, d, hh, mm)


def _last_day(y: int, m: int) -> int:
    return calendar.monthrange(y, m)[1]


def next_run(task: dict, now: datetime | None = None) -> datetime | None:
    """下一次执行时间（严格晚于 now）；算不出返回 None。"""
    now = (now or _now()).replace(second=0, microsecond=0)
    tm = parse_time(task.get("time", ""))
    if not tm:
        return None
    hh, mm = tm
    rep = task.get("repeat")
    today = now.date()
    if rep == "once":
        d = _parse_dt(str(task.get("date", "")) + " 00:00:00")
        if d is None:
            return None
        cand = _to_dt(d.year, d.month, d.day, hh, mm)
        return cand if cand > now else None
    if rep == "daily":
        cand = _to_dt(today.year, today.month, today.day, hh, mm)
        return cand if cand > now else cand + timedelta(days=1)
    if rep == "weekdays":
        cand = _to_dt(today.year, today.month, today.day, hh, mm)
        if cand <= now:
            cand += timedelta(days=1)
        while cand.weekday() >= 5:
            cand += timedelta(days=1)
        return cand
    if rep == "weekly":
        wd = parse_weekday(task.get("weekday"))
        if not 1 <= wd <= 7:
            return None
        target = wd - 1
        cand = _to_dt(today.year, today.month, today.day, hh, mm)
        cand += timedelta(days=(target - cand.weekday()) % 7)
        if cand <= now:
            cand += timedelta(days=7)
        return cand
    if rep == "monthly":
        day = int(task.get("day") or 0)
        if not 1 <= day <= 31:
            return None
        for k in range(0, 60):
            y = today.year + (today.month - 1 + k) // 12
            m = (today.month - 1 + k) % 12 + 1
            dd = min(day, _last_day(y, m))
            cand = _to_dt(y, m, dd, hh, mm)
            if cand > now:
                return cand
        return None
    return None


def latest_slot(task: dict, now: datetime | None = None) -> datetime | None:
    """不晚于 now 的最近一个计划时刻；没有返回 None。"""
    now = now or _now()
    tm = parse_time(task.get("time", ""))
    if not tm:
        return None
    hh, mm = tm
    rep = task.get("repeat")
    today = now.date()
    if rep == "once":
        d = _parse_dt(str(task.get("date", "")) + " 00:00:00")
        if d is None:
            return None
        cand = _to_dt(d.year, d.month, d.day, hh, mm)
        return cand if cand <= now else None
    if rep == "daily":
        cand = _to_dt(today.year, today.month, today.day, hh, mm)
        return cand if cand <= now else cand - timedelta(days=1)
    if rep == "weekdays":
        cand = _to_dt(today.year, today.month, today.day, hh, mm)
        if cand > now:
            cand -= timedelta(days=1)
        while cand.weekday() >= 5:
            cand -= timedelta(days=1)
        return cand
    if rep == "weekly":
        wd = parse_weekday(task.get("weekday"))
        if not 1 <= wd <= 7:
            return None
        target = wd - 1
        cand = _to_dt(today.year, today.month, today.day, hh, mm)
        cand -= timedelta(days=(cand.weekday() - target) % 7)
        if cand > now:
            cand -= timedelta(days=7)
        return cand
    if rep == "monthly":
        day = int(task.get("day") or 0)
        if not 1 <= day <= 31:
            return None
        for k in range(0, 60):
            y = today.year + (today.month - 1 - k) // 12
            m = (today.month - 1 - k) % 12 + 1
            dd = min(day, _last_day(y, m))
            cand = _to_dt(y, m, dd, hh, mm)
            if cand <= now:
                return cand
        return None
    return None


# ---------------------------------------------------------------- 增删改查

def _find(tasks: list[dict], ident) -> dict | None:
    s = str(ident if ident is not None else "").strip().lstrip("#").strip()
    if not s:
        return None
    if s.isdigit():
        for t in tasks:
            if int(t.get("id", 0) or 0) == int(s):
                return t
    key = s.lower()
    for field in ("name", "prompt"):
        for t in tasks:
            if key and key in str(t.get(field) or "").lower():
                return t
    return None


def ident_in_text(text: str, tasks: list[dict] | None = None) -> str:
    """从一句话里认出指的是哪个任务：优先 #编号，其次任务名/prompt 出现在话里。"""
    s = str(text or "")
    m = re.search(r"#\s*(\d+)", s) or re.search(r"第\s*(\d+)\s*(?:个|条|项)", s)
    items = load() if tasks is None else tasks
    if m:
        return m.group(1)
    hits: list[tuple[int, int]] = []
    for t in items:
        for field in ("name", "prompt"):
            key = str(t.get(field) or "").strip()
            if len(key) >= 2 and key in s:
                hits.append((len(key), int(t.get("id", 0) or 0)))
    if hits:
        hits.sort(reverse=True)
        return str(hits[0][1])
    return ""


def add_task(name: str = "", prompt: str = "", repeat: str = "daily", time: str = "08:00",
             weekday=None, day=None, date: str = "", deliver: str = "wechat", enabled: bool = True,
             path: Path | None = None, now: datetime | None = None) -> tuple[bool, str, dict | None]:
    """新建定时任务 → (成功?, 给用户看的话, 任务dict)。"""
    from .worktools import parse_date
    now = now or _now()
    prompt = re.sub(r"\s+", " ", str(prompt or "")).strip()
    if not prompt:
        return False, "没说要定时做什么（缺少 prompt，比如：生成今日工作简报）。", None
    rep = norm_repeat(repeat, weekday=weekday, day=day, date=date)
    if not rep:
        return False, (f"看不懂频率「{repeat}」，可用：每天 / 工作日 / 每周 / 每月 / 一次"
                       "（daily / weekdays / weekly / monthly / once）。"), None
    tm = parse_time(time)
    if not tm:
        return False, f"时间「{time}」不对，请用 24 小时制 HH:MM，例如 08:00、17:30。", None
    hh, mm = tm
    wd, day_num, date_s = 0, 0, ""
    if rep == "weekly":
        wd = parse_weekday(weekday) or parse_weekday(repeat)
        if not wd:
            return False, "每周任务要说明周几（weekday：1=周一 … 7=周日）。", None
    elif rep == "monthly":
        raw = str(day if day is not None else "").strip()
        day_num = int(raw) if raw.isdigit() else 0
        if not day_num:
            m = re.search(r"(\d{1,2})\s*[号日]", str(repeat or ""))
            day_num = int(m.group(1)) if m else 0
        if raw and not raw.isdigit() and not day_num:
            m = re.search(r"(\d{1,2})", raw)
            day_num = int(m.group(1)) if m else 0
        if not 1 <= day_num <= 31:
            return False, "每月任务要说明几号（day：1-31）。", None
    elif rep == "once":
        date_s = parse_date(str(date or "")) or parse_date(str(repeat or ""))
        if not date_s:
            return False, "一次性的任务要说明日期（date：YYYY-MM-DD，或 今天/明天）。", None
        try:
            dt = datetime.strptime(f"{date_s} {_fmt(hh, mm)}", "%Y-%m-%d %H:%M")
        except Exception:
            return False, f"日期「{date or repeat}」不对，请用 YYYY-MM-DD。", None
        if dt <= now:
            return False, f"这个时间已经过去了（{date_s} {_fmt(hh, mm)}），请换一个将来的时间。", None

    deliv = norm_deliver(deliver)
    name = str(name or "").strip() or _auto_name(prompt)
    name = name[:24]
    with LOCK:
        tasks = load(path)
        if len(tasks) >= MAX_TASKS:
            return False, f"定时任务已经很多了（{len(tasks)} 个），先删掉一些再建。", None
        for t in tasks:
            if (t.get("prompt") == prompt and t.get("repeat") == rep and t.get("time") == _fmt(hh, mm)
                    and int(t.get("weekday") or 0) == wd and int(t.get("day") or 0) == day_num
                    and (t.get("date") or "") == date_s):
                return False, (f"已经有一样的定时任务 #{t.get('id')}（{describe(t)} · {t.get('prompt')}），"
                               "没有重复添加。"), t
        task = {
            "id": max((int(t.get("id", 0) or 0) for t in tasks), default=0) + 1,
            "name": name, "prompt": prompt, "repeat": rep, "time": _fmt(hh, mm),
            "weekday": wd, "day": day_num, "date": date_s, "deliver": deliv,
            "enabled": bool(enabled), "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "last_run": "", "last_result": "", "run_count": 0,
        }
        tasks.append(task)
        _save(tasks, path)
    return True, f"已创建定时任务 #{task['id']}「{task['name']}」：{describe(task)}。", task


def remove_task(ident, path: Path | None = None) -> tuple[bool, str]:
    with LOCK:
        tasks = load(path)
        hit = _find(tasks, ident)
        if hit is None:
            return False, f"没找到定时任务「{ident}」。"
        tasks = [t for t in tasks if t is not hit]
        _save(tasks, path)
    return True, f"已删除定时任务 #{hit.get('id')}「{hit.get('name')}」（{describe(hit)}）。"


def set_enabled(ident, enabled: bool, path: Path | None = None,
                now: datetime | None = None) -> tuple[bool, str]:
    with LOCK:
        tasks = load(path)
        hit = _find(tasks, ident)
        if hit is None:
            return False, f"没找到定时任务「{ident}」。"
        if enabled and next_run(hit, now) is None:
            return False, f"定时任务 #{hit.get('id')}「{hit.get('name')}」的时间已经过了，启用不了；改个时间新建一个吧。"
        hit["enabled"] = bool(enabled)
        _save(tasks, path)
    if enabled:
        return True, f"已开启定时任务 #{hit.get('id')}「{hit.get('name')}」（{describe(hit)}）。"
    return True, f"已停用定时任务 #{hit.get('id')}「{hit.get('name')}」（不会删除，随时可再开启）。"


def mark_result(task_id, result: str, path: Path | None = None) -> None:
    with LOCK:
        tasks = load(path)
        changed = False
        for t in tasks:
            if t.get("id") == task_id:
                t["last_result"] = str(result or "")[:80]
                changed = True
                break
        if changed:
            _save(tasks, path)


def claim_due(now: datetime | None = None, path: Path | None = None,
              grace: int = GRACE) -> list[dict]:
    """扫一遍到点的任务：写回 last_run（一次性任务顺手关闭）并返回副本列表。"""
    now = now or _now()
    fired: list[dict] = []
    with LOCK:
        tasks = load(path)
        if not tasks:
            return []
        changed = False
        for t in tasks:
            if not t.get("enabled", True):
                continue
            slot = latest_slot(t, now)
            if slot is None:
                continue
            created = _parse_dt(t.get("created_at"))
            if created is not None and slot <= created:
                continue
            last = _parse_dt(t.get("last_run"))
            if last is not None and slot <= last:
                continue
            if (now - slot).total_seconds() > grace:
                continue
            t["last_run"] = slot.strftime("%Y-%m-%d %H:%M:%S")
            t["run_count"] = int(t.get("run_count", 0) or 0) + 1
            if t.get("repeat") == "once":
                t["enabled"] = False
            changed = True
            fired.append(dict(t))
        if changed:
            _save(tasks, path)
    return fired


def list_text(path: Path | None = None, now: datetime | None = None) -> str:
    tasks = load(path)
    if not tasks:
        return "现在没有定时任务。可以说「每天 8:00 生成今日工作简报」来创建一个。"
    now = now or _now()
    lines = [f"共 {len(tasks)} 个定时任务："]
    for t in sorted(tasks, key=lambda x: int(x.get("id", 0) or 0)):
        flag = "开" if t.get("enabled", True) else "关"
        to = "发到微信文件传输助手" if norm_deliver(t.get("deliver")) == "wechat" else "只在界面"
        nr = next_run(t, now)
        nxt = nr.strftime("%Y-%m-%d %H:%M") if nr else "无（已过期）"
        extra = f"｜上次：{t.get('last_result')}" if t.get("last_result") else ""
        lines.append(f"#{t.get('id')} [{flag}] {describe(t)} · {t.get('name') or ''}：{t.get('prompt')}"
                     f"（{to}；下次 {nxt}{extra}）")
    return "\n".join(lines)


# ---------------------------------------------------------------- 自然语言

_NL_PREFIX = re.compile(
    r"^\s*(?:请|帮我|帮忙|麻烦|给我)?\s*"
    r"(?:设置|设定|设|定|加|添加|增加|新建|创建|安排|弄|建|开|设个|定个|加个)?\s*"
    r"(?:一个|个|一条|条)?\s*"
    r"(?:定时任务|计划任务|定时提醒|定时|提醒我|提醒|闹钟)?\s*"
    r"[：:，,\s]*"
)

_NL_TRIGGER = re.compile(
    r"^(?P<trig>"
    r"每(?:个)?工作日|工作日|周[一1]到周?[五5]|周[一1]至周?[五5]"
    r"|每(?:天|日)|天天|每日"
    r"|每(?:个)?(?:周|星期|礼拜)\s*[一二三四五六日天1-7]"
    r"|每(?:个)?月\s*\d{1,2}\s*[号日]"
    r"|(?:20\d{2}[-/年.]\d{1,2}[-/月.]\d{1,2}[日号]?|\d{1,2}月\d{1,2}[日号]?)"
    r"|大后天|后天|明天|明日|今天|今日"
    r")\s*"
)

_NL_WECHAT = re.compile(r"(?:发到|发至|发往|发在|发)?(?:我的?)?(?:微信)?(?:的)?(?:文件传输助手|微信)(?:上|里)?")
_NL_LOCAL = re.compile(r"(?:只在电脑|只在本地|只在界面|仅在界面|仅界面|只在屏幕上|不用发微信|不要发微信|别发微信|不发微信|不进微信|不用进微信)(?:上面|上|里|中)?")


def _apply_time(m: re.Match) -> tuple[int, int] | None:
    period, hh, mm = m.group(1), int(m.group(2)), m.group(3)
    if mm == "半":
        minute = 30
    elif mm:
        minute = int(mm)
    else:
        minute = 0
    if period in ("下午", "傍晚", "晚上", "晚间", "夜里", "夜间") and hh < 12:
        hh += 12
    elif period == "中午" and hh < 12:
        hh += 12
    elif period == "凌晨" and hh == 12:
        hh = 0
    if not (0 <= hh <= 23 and 0 <= minute <= 59):
        return None
    return hh, minute


def _clean_prompt(s: str) -> str:
    s = s.strip(" \t，,。：:；;、")
    for _ in range(4):
        old = s
        s = re.sub(r"^(?:然后|再|就|并且|并|自动|按时|定时|到点|记得|帮我|帮忙|请|给我|为我|发给我|发到|发往|"
                   r"向我|通知我|告诉我|把|将)+", "", s).strip(" \t，,。：:；;、")
        if s == old:
            break
    s = _NL_LOCAL.sub("", s)
    s = re.sub(r"[，,\s]*(?:发到|发至|发往|发)(?:我的?)?(?:微信)?(?:文件传输助手|微信)(?:上|里)?[。！!～~]*$", "", s)
    s = re.sub(r"(?:[，,\s]*(?:并且|并|然后|再|就))*[，,\s]*(?:只需要|只要|只需|只)?[。！!～~]*$", "", s)
    return s.strip(" \t，,。：:；;、~～!！")


def parse_natural(text: str, now: datetime | None = None) -> tuple[dict | None, str]:
    """把「每天8点 生成今日工作简报」「每周一9点提醒我写总结」「明天下午3点提醒我开会」解析成任务参数。
    返回 (spec, 错误说明)；spec 可直接传给 add_task(**spec, name=...)。"""
    now = now or _now()
    raw = str(text or "").strip()
    if not raw:
        return None, "没说什么事。"
    s = _NL_PREFIX.sub("", raw, count=1)
    m_trig = _NL_TRIGGER.match(s)
    if not m_trig:
        return None, ("没看出频率和时间。可以这样说：每天 8:00 生成今日工作简报；"
                      "每周一 9:00 提醒我写总结；明天下午3点提醒我开会。")
    trig = m_trig.group("trig").strip()
    rest = s[m_trig.end():]
    rest = re.sub(r"^[的，,、\s]+", "", rest)
    m_time = TIME_RE.search(rest[:16])
    if not m_time:
        return None, f"「{trig}」后面要带几点的（如 8:00、下午3点、8点半）。"
    tm = _apply_time(m_time)
    if tm is None:
        return None, "时间不对，请用 24 小时制，如 08:00、17:30。"
    hh, mm = tm
    after = rest[m_time.end():]
    after = re.sub(r"^(?:整|开始|的时候|时候|分|的?提醒[：:，,\s]+|的[，,：:\s]+)", "", after)

    rep, wd, day_num, date_s = "", 0, 0, ""
    if re.search(r"工作日|周[一1]到周?[五5]|周[一1]至周?[五5]", trig):
        rep = "weekdays"
    elif re.search(r"每(?:个)?(?:周|星期|礼拜)", trig):
        rep = "weekly"
        wd = parse_weekday(trig)
    elif re.search(r"每(?:个)?月", trig):
        rep = "monthly"
        m_day = re.search(r"(\d{1,2})\s*[号日]", trig)
        day_num = int(m_day.group(1)) if m_day else 0
    elif re.search(r"每天|每日|天天", trig):
        rep = "daily"
    else:
        rep = "once"
        m_date = re.search(r"(20\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})", trig)
        if m_date:
            date_s = f"{int(m_date.group(1)):04d}-{int(m_date.group(2)):02d}-{int(m_date.group(3)):02d}"
        else:
            # 「今天/明天/后天」按传入的 now 算（测试/补跑都按基准时间），其余再交给 parse_date
            _rel = {"今天": 0, "今日": 0, "明天": 1, "明日": 1, "后天": 2}
            for _k, _d in _rel.items():
                if _k in trig:
                    date_s = (now + timedelta(days=_d)).strftime("%Y-%m-%d")
                    break
            if not date_s:
                from .worktools import parse_date
                date_s = parse_date(trig)
        if not date_s:
            return None, f"没看懂日期「{trig}」，请写 2026-12-31 / 12月31日 / 明天。"

    deliver = "wechat"
    if _NL_LOCAL.search(after) or _NL_LOCAL.search(raw):
        deliver = "local"
    prompt = _clean_prompt(after)
    prompt = re.sub(r"\s+", " ", prompt).strip()
    if not prompt:
        return None, "要定时做什么？比如：每天 8:00 生成今日工作简报。"
    return {"prompt": prompt, "repeat": rep, "time": _fmt(hh, mm), "weekday": wd,
            "day": day_num, "date": date_s, "deliver": deliver}, ""


if __name__ == "__main__":
    print(list_text())
