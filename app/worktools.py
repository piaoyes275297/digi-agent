"""日常办公工作台：工作台账（流水账）、待办、工作简报、本地起草。

全部落盘在 data/ 下：
- ledger.json：工作流水账
- todos.json：待办事项
- outputs/：起草的材料（docx）
"""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

from . import docgen
from .config import DEFAULT_ORG, DEFAULT_SIGN
from .logs import data_dir

DESK_DIR = data_dir()
LEDGER_PATH = DESK_DIR / "ledger.json"
TODO_PATH = DESK_DIR / "todos.json"
LOCK = threading.RLock()

WEEK_CN = "一二三四五六日"


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def parse_date(text: str) -> str:
    """把「今天/明天/下周三/12月30日/2026-12-31」解析成 YYYY-MM-DD；解析不了返回空串。"""
    t = (text or "").strip()
    if not t:
        return ""
    now = datetime.now()
    if "今天" in t or "今日" in t:
        return now.strftime("%Y-%m-%d")
    if "后天" in t:
        return (now + timedelta(days=2)).strftime("%Y-%m-%d")
    if "明天" in t or "明日" in t:
        return (now + timedelta(days=1)).strftime("%Y-%m-%d")
    m = re.search(r"(20\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})", t)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.search(r"(\d{1,2})月(\d{1,2})[日号]", t)
    if m:
        return f"{now.year:04d}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    m = re.search(r"(下下周|下周|本周|这周)([一二三四五六日天])", t)
    if m:
        target = "一二三四五六日".index(m.group(2).replace("天", "日"))
        delta = target - now.weekday()
        base = {"本周": 0, "这周": 0, "下周": 7, "下下周": 14}[m.group(1)]
        if m.group(1) in ("本周", "这周") and delta < 0:
            delta += 7
        d = now + timedelta(days=base + delta)
        return d.strftime("%Y-%m-%d")
    if re.search(r"周([一二三四五六日天])|星期([一二三四五六日天])", t):
        ch = re.search(r"周([一二三四五六日天])|星期([一二三四五六日天])", t)
        target = "一二三四五六日".index((ch.group(1) or ch.group(2)).replace("天", "日"))
        delta = (target - now.weekday()) % 7 or 7
        return (now + timedelta(days=delta)).strftime("%Y-%m-%d")
    return ""


class WorkDesk:
    def __init__(self, cfg=None, kb=None, pkb=None):
        self.cfg = cfg
        self.kb = kb
        self.pkb = pkb
        self.outputs: list[dict] = []
        # 工作单位 / 工作邮箱：跟随设置页（config.json 的 work 段）
        if cfg is not None:
            org = (cfg.get("work.org", "") or "").strip()
            if org:
                self.DEPT = org
                self.SIGN = re.sub(r"(信息部|信息中心|电教馆|教研室|教研部|办公室)$", "", org) or org
            email = (cfg.get("work.email", "") or "").strip()
            if email:
                self.EMAIL = email

    # ------------------------------------------------------------ 台账

    def ledger(self) -> list[dict]:
        data = _load(LEDGER_PATH, [])
        return data if isinstance(data, list) else []

    def add_ledger(self, content: str, date: str = "", category: str = "日常工作",
                   owner: str = "") -> str:
        content = re.sub(r"\s+", " ", (content or "").strip())
        if not content:
            return "台账内容不能为空。"
        day = parse_date(date) or _today()
        with LOCK:
            items = self.ledger()
            for e in items:
                if e.get("date") == day and e.get("content") == content:
                    return f"这条已经记过了：{day} {content}"
            item = {"id": (max((e.get("id", 0) for e in items), default=0) + 1),
                    "date": day, "content": content, "category": category or "日常工作",
                    "owner": owner or "", "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
            items.append(item)
            items.sort(key=lambda e: (e.get("date", ""), e.get("id", 0)))
            _save(LEDGER_PATH, items)
        return f"已记入工作台账（{day} · {item['category']}）：{content}"

    def list_ledger(self, year: str = "", month: str = "", keyword: str = "", limit: int = 30) -> str:
        items = self.ledger()
        year = (year or "").strip()
        month = (month or "").strip()
        if year:
            items = [e for e in items if (e.get("date") or "").startswith(year)]
        if month:
            mm = month.zfill(2)
            items = [e for e in items if (e.get("date") or "")[5:7] == mm]
        if keyword:
            items = [e for e in items if keyword in (e.get("content", "") + e.get("category", ""))]
        if not items:
            return "台账里还没有符合条件的记录。"
        items = items[-limit:]
        lines = [f"共 {len(items)} 条工作台账（最近 {min(len(items), limit)} 条）："]
        for e in items:
            lines.append(f"• {e['date']}｜{e.get('category', '')}｜{e['content']}")
        return "\n".join(lines)

    def export_ledger(self, year: str = "", month: str = "") -> str:
        items = self.ledger()
        year = (year or "").strip()
        month = (month or "").strip()
        if not year:
            year = str(datetime.now().year)
        items = [e for e in items if (e.get("date") or "").startswith(year)]
        if month:
            items = [e for e in items if (e.get("date") or "")[5:7] == month.zfill(2)]
        if not items:
            return f"{year}年{'%s月' % month if month else ''}还没有台账记录，先记几条再导出。"
        label = f"{year}年{month + '月' if month else ''}"
        title = f"{label}{self.DEPT}工作流水账"
        path = docgen.unique_path("台账", title)
        docgen.build_ledger_docx(items, path, title)
        self.outputs.append({"kind": "docx", "title": title + ".docx", "path": str(path),
                             "sub": f"共 {len(items)} 条 · Word 台账表"})
        return f"台账导出好了：{path}（{len(items)} 条）"

    # ------------------------------------------------------------ 待办

    def todos(self) -> list[dict]:
        data = _load(TODO_PATH, [])
        return data if isinstance(data, list) else []

    def add_todo(self, text: str, due: str = "", priority: str = "普通") -> str:
        text = (text or "").strip(" ，。,.")
        if not text:
            return "待办内容不能为空。"
        with LOCK:
            items = self.todos()
            # 从文本里识别截止日期
            parsed = parse_date(due) or parse_date(text)
            clean = text
            if parsed:
                clean = re.sub(r"(截止|ddl|DDL)?\s*(今天|今日|明天|明日|后天|(下下周|下周|本周|这周)?周[一二三四五六日天]|星期[一二三四五六日天]|20\d{2}[-/年.]\d{1,2}[-/月.]\d{1,2}[日号]?|\d{1,2}月\d{1,2}[日号])", "", clean).strip(" ，。,:：")
            item = {"id": (max((e.get("id", 0) for e in items), default=0) + 1),
                    "text": clean or text, "due": parsed, "priority": priority or "普通",
                    "done": False, "created_at": datetime.now().strftime("%Y-%m-%d %H:%M")}
            items.append(item)
            _save(TODO_PATH, items)
        tip = f"（截止 {parsed}）" if parsed else ""
        return f"待办已记下 #{item['id']}：{item['text']}{tip}"

    def list_todos(self, include_done: bool = False) -> str:
        items = self.todos()
        show = items if include_done else [e for e in items if not e.get("done")]
        if not show:
            return "没有未完成的待办，清清爽爽。"
        today = _today()
        lines = [f"未完成待办 {sum(1 for e in items if not e.get('done'))} 项："]
        for e in show:
            mark = "✓" if e.get("done") else "○"
            due = e.get("due") or "未定日期"
            flag = ""
            if not e.get("done") and e.get("due"):
                if e["due"] < today:
                    flag = " · 已逾期"
                elif e["due"] == today:
                    flag = " · 今天截止"
                elif e["due"] == (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d"):
                    flag = " · 明天截止"
            lines.append(f"{mark} #{e['id']} {e['text']}（{due} · {e.get('priority', '普通')}{flag}）")
        return "\n".join(lines)

    def complete_todo(self, ident: str = "") -> str:
        ident = str(ident or "").strip().lstrip("#")
        with LOCK:
            items = self.todos()
            hit = None
            if ident.isdigit():
                hit = next((e for e in items if e.get("id") == int(ident)), None)
            if hit is None and ident:
                hit = next((e for e in items if not e.get("done") and ident in e.get("text", "")), None)
            if hit is None:
                hit = next((e for e in items if not e.get("done")), None)
            if hit is None:
                return "没找到要完成的待办。"
            hit["done"] = True
            hit["done_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            _save(TODO_PATH, items)
        return f"已完成 #{hit['id']}：{hit['text']}"

    # ------------------------------------------------------------ 工作简报

    def work_brief(self) -> str:
        now = datetime.now()
        wd = "一二三四五六日"[now.weekday()]
        year = str(now.year)
        month = f"{now.month:02d}"
        led = [e for e in self.ledger() if (e.get("date") or "").startswith(f"{year}-{month}")]
        today_led = [e for e in self.ledger() if e.get("date") == now.strftime("%Y-%m-%d")]
        open_todos = [e for e in self.todos() if not e.get("done")]
        lines = [f"【工作简报】{now:%Y年%m月%d日} 星期{wd}"]
        # 待办
        if open_todos:
            lines.append(f"▸ 待办 {len(open_todos)} 项：")
            for e in sorted(open_todos, key=lambda x: x.get("due") or "9999")[:6]:
                tag = f"（{e['due']}）" if e.get("due") else ""
                lines.append(f"   · {e['text']}{tag}")
        else:
            lines.append("▸ 待办：暂无。可以在下面直接说「待办：周五前报总结」。")
        # 台账
        lines.append(f"▸ 台账：本月已记 {len(led)} 条，今天 {len(today_led)} 条。")
        for e in today_led[-3:]:
            lines.append(f"   · {e['content']}")
        if self.kb is not None:
            # 年度重点工作（从资料库的总结/计划中抽取）
            hits = self.kb.search("下半年工作计划 重点工作", top_k=3, name_any=("总结", "计划", "工作"))
            if hits:
                terms = ["持续", "推进", "完善", "加快", "开展", "建设", "深化", "实施"]
                picked = []
                for h in hits[:2]:
                    for sent in re.split(r"(?<=[。；])", h["text"].replace("\n", "")):
                        s = sent.strip()
                        s = s.strip("•· ")
                        if 14 <= len(s) <= 110 and any(k in s for k in terms) and not s.startswith(("一、", "二、", "三、", "四、", "（一）", "（二）")):
                            picked.append(s.rstrip("。；;，, "))
                if picked:
                    lines.append("▸ 资料库 · 年度重点工作参考：")
                    for s in picked[:4]:
                        lines.append(f"   · {s}。")
            st = self.kb.stats()
            lines.append(f"▸ 资料库在线：{st.get('files', 0)} 份资料 / {st.get('docs_indexed', 0)} 篇已解析；索引时间 {st.get('built_at', '未建')}")
        return "\n".join(lines)

    # ------------------------------------------------------------ 本地起草

    DEPT = DEFAULT_ORG
    SIGN = DEFAULT_SIGN
    EMAIL = ""

    def _evidence(self, topic: str, limit: int = 4, lib=None) -> list[str]:
        k = lib if lib is not None else self.kb
        if k is None or not str(topic or "").strip():
            return []
        if getattr(k, "is_personal", False) and not k.available:
            return []
        hits = k.search(topic, top_k=6)
        terms = [t for t in re.split(r"[\s，,、]+", topic) if len(t) >= 2]
        out = []
        for h in hits:
            for sent in re.split(r"(?<=[。；])", h["text"].replace("\n", "")):
                s = sent.strip()
                if 16 <= len(s) <= 120 and any(t[:4] in s for t in terms or [topic[:4]]):
                    if s not in out:
                        out.append(s)
                if len(out) >= limit:
                    return out
        return out

    def draft(self, kind: str, topic: str, points: str = "") -> tuple[str, str, str]:
        """返回 (标题, docx路径, 正文纯文本)。个人材料（个人总结/个人简介/述职报告）只依据个人资料库。"""
        kind = (kind or "材料").strip()
        topic = (topic or "").strip().strip("《》\"“”")
        personal_word = ""
        if any(w in kind for w in ("个人", "述职", "简历", "自我介绍")):
            personal_word = "简介" if any(w in kind for w in ("简介", "简历", "自我介绍")) else ("述职" if "述职" in kind else "总结")
        if not topic:
            topic = "个人工作" if personal_word else "单位重点工作"
        now = datetime.now()
        date_cn = f"{now.year}年{now.month}月{now.day}日"
        ev_query = ("工作 总结 荣誉 获奖 负责 主持 主要成员 参与" if personal_word
                    else "") if topic == "个人工作" else topic
        ev = self._evidence(ev_query, lib=(self.pkb if personal_word else self.kb))
        extra = [p.strip() for p in re.split(r"[\n；;]+", points or "") if p.strip()]
        evidence_lines = [f"{i + 1}. {s}" for i, s in enumerate((extra + ev)[:5])]
        if evidence_lines:
            ev_block = "\n".join(evidence_lines)
        elif personal_word:
            ev_block = "1. 【请补充本人负责/参与的具体工作、本人角色（主持、牵头、主要成员等）与可核实成效；只写有个人资料库材料支撑的内容】"
        else:
            ev_block = "1. 【请补充本条工作的具体做法与成效，可加入学校、场次、人次、获奖等数据】"

        if personal_word:
            word = {"简介": "个人简介", "述职": "述职报告", "总结": "个人工作总结"}[personal_word]
            if topic == "个人工作":
                title = f"{now.year}年度{word}" if personal_word != "简介" else word
            elif word in topic or "个人" in topic or "述职" in topic:
                title = topic
            else:
                title = f"{topic}{word}"
            disc = "说明：本材料只依据个人资料库中的本人材料；单位集体成绩未经个人贡献证据（负责人、牵头人、主要成员、第一完成人等）确认，不写成个人成绩。"
            if personal_word == "简介":
                body = f"""【姓名】，【性别】，【出生年月】，【学历】，现为{self.DEPT}【职务/职称】。现将个人情况简介如下。
一、基本情况与工作经历
{ev_block}
二、主要工作与业绩
（一）【待补充：本人负责/牵头/作为主要成员参与的重点工作，写明本人角色（主持、牵头、主要成员等）、具体做法与成效、可核实数据】
三、个人荣誉与成果
【待补充：本人获得的荣誉、奖项、聘书、发表成果等；集体荣誉须有本人贡献证据才能写成个人荣誉】
四、专业发展方向
【待补充】
{disc}"""
            elif personal_word == "述职":
                body = f"""各位领导、同志们：
现将本人{now.year}年度履职情况报告如下。
一、主要工作及成效
{ev_block}
二、存在问题与不足
一是【待补充】；二是【待补充】。
三、下一步工作打算
（一）【待补充】。
（二）【待补充】。
{disc}"""
            else:
                work_topic = "本职工作" if topic == "个人工作" else topic
                body = f"""一年来，本人认真履行岗位职责，围绕{work_topic}扎实开展工作。现将个人工作总结如下。
一、主要工作及成效
{ev_block}
二、存在的不足
一是【待补充】；二是【待补充】。
三、下一步努力方向
（一）【待补充】。
（二）【待补充】。
{disc}"""
            path = docgen.unique_path("个人材料", title)
            docgen.build_docx(title, body, path, with_sign=False)
            return title, str(path), body

        kw = kind
        if any(k in kw for k in ("通知",)):
            title = f"关于开展{topic}的通知"
            body = f"""各中小学（含民办学校），区直各学校：
为深入贯彻落实国家教育数字化战略行动部署，扎实推进{topic}工作，根据年度工作安排，决定开展{topic}。现将有关事项通知如下：
一、活动时间
{now.year}年【待补充】月【待补充】日
二、活动地点
【待补充】
三、参加人员
【待补充：各学校分管领导、相关学科教师】
四、主要内容
（一）专题培训。围绕{topic}开展政策解读、实践路径与典型案例分享。
（二）交流研讨。组织参训教师开展分组研讨，交流学校推进经验与问题困惑。
（三）成果打磨。对参训教师提交的作品或案例进行现场指导、逐一打磨。
五、工作要求
（一）提高认识，精心组织。各学校要充分认识{topic}的重要意义，明确专人负责，认真组织相关人员参加。
（二）注重实效，学用结合。参训教师要带着问题学、结合教学用，切实将学习成果转化为课堂教学改进。
（三）及时总结，按时报送。请各学校于活动结束后【待补充】日内将参训情况、心得体会及活动照片报送至工作邮箱：{self.EMAIL}。
附件：1. {topic}报名回执
　　　2. {topic}活动安排表"""
            path = docgen.unique_path("通知", title)
            docgen.build_docx(title, body, path, with_sign=True)
            return title, str(path), body

        if any(k in kw for k in ("方案", "计划", "规划")):
            is_plan = "计划" in kw or "规划" in kw
            title = f"{topic}工作方案" if not is_plan else f"{topic}工作计划"
            part1 = "指导思想" if not is_plan else "总体思路"
            body = f"""为深入推进我区教育数字化转型，切实做好{topic}工作，结合我区教育信息化工作实际，特制定本{'方案' if not is_plan else '计划'}。
一、{part1}
以国家教育数字化战略行动为指引，围绕“应用驱动、融合创新、赋能师生、优化治理”的工作导向，坚持问题导向、目标导向和结果导向，统筹推进{topic}，全面提升教师数字素养与教育教学融合创新能力。
二、工作目标
通过系统推进{topic}，健全工作机制，完善实施路径，打造一批可推广的典型案例与优质资源，推动全区教师信息技术与学科教学深度融合。
三、重点任务
{ev_block}
四、实施步骤
（一）动员部署阶段。制定工作方案，明确责任分工，召开工作部署会。
（二）组织实施阶段。按照时间节点推进各项任务，定期调度进展，及时解决问题。
（三）总结提升阶段。全面梳理工作成效，提炼经验做法，形成总结材料并推广。
五、保障措施
（一）加强组织领导。成立工作小组，明确牵头领导与具体负责人，压实工作责任。
（二）强化过程管理。建立工作台账，实行每月调度、季度通报，确保各项任务落地见效。
（三）做好宣传推广。及时总结提炼典型经验，通过单位公众号、视频号等渠道宣传推广。"""
            path = docgen.unique_path(kw, title)
            docgen.build_docx(title, body, path, with_sign=True)
            return title, str(path), body

        if any(k in kw for k in ("总结", "汇报", "报告")):
            title = f"{topic}工作总结" if "总结" in kw else f"关于{topic}工作情况的报告"
            body = f"""今年以来，{self.DEPT}认真落实上级教育数字化工作部署，围绕{topic}，坚持应用驱动、以点带面，扎实推进各项工作，现将有关情况总结如下。
一、主要工作及成效
{ev_block}
通过上述工作，全区教师数字素养和信息化教学能力得到进一步提升，信息技术与学科教学融合不断深化。
二、存在问题
一是部分农村学校数字化应用水平仍不均衡，教师常态化应用能力有待加强；二是优质资源供给与教师实际需求还不够精准，典型成果的辐射带动作用有待进一步发挥。
三、下一步工作计划
（一）持续深化应用。完善常态化推进机制，加强对薄弱学校的精准帮扶，推动{topic}走深走实。
（二）强化培训指导。分层分类开展专题培训与入校指导，培育一批种子教师和典型案例。
（三）加强总结推广。及时提炼可复制、可推广的经验做法，通过资源库和视频号等平台向全区推广。"""
            path = docgen.unique_path(kw, title)
            docgen.build_docx(title, body, path, with_sign=True)
            return title, str(path), body

        if any(k in kw for k in ("讲话", "发言", "致辞", "主持")):
            title = f"在{topic}上的讲话"
            body = f"""同志们：
大家好！今天，我们在这里举行{topic}。借此机会，我代表{self.DEPT}，向长期以来关心支持我区教育信息化工作的各位领导、各位老师表示衷心的感谢！
下面，我讲三点意见。
一、提高站位，充分认识{topic}的重要意义
教育数字化是建设教育强国的重要支撑。推进{topic}，是落实国家教育数字化战略行动的具体举措，也是提升教师数字素养、提高教育教学质量的内在要求。各学校要切实增强责任感和紧迫感，把这项工作摆在更加突出的位置。
二、聚焦重点，扎实做好{topic}各项工作
（一）坚持应用为王。把数字化工具和优质资源真正用起来，融入备课、上课、作业、评价全过程。
（二）坚持培训赋能。分层分类开展专题培训和入校指导，让每位教师都会用、愿用、善用。
（三）坚持典型引路。及时发现和培育先进典型，总结推广好经验好做法，以点带面、整体提升。
三、强化保障，确保{topic}取得实效
要加强组织领导，明确责任分工；要加强过程管理，建立工作台账；要加强宣传引导，营造良好氛围。希望大家珍惜机会、学有所获、学以致用。
最后，预祝本次{topic}取得圆满成功！谢谢大家！
{date_cn}"""
            path = docgen.unique_path("讲话稿", title)
            docgen.build_docx(title, body, path, with_sign=False)
            return title, str(path), body

        if any(k in kw for k in ("新闻", "推文", "通讯", "稿")):
            title = f"{self.SIGN}开展{topic}"
            lead = ev[0] if ev else f"近日，{self.DEPT}组织开展{topic}，进一步推动人工智能与教育教学深度融合。"
            body = f"""【导语】{lead}
据了解，本次活动紧扣{topic}主题，通过专题讲座、案例分享、互动研讨等形式，为参训教师提供了系统、务实的指导。活动现场气氛热烈，参训教师认真聆听、积极互动，纷纷表示收获颇丰。
{ev_block}
此次活动是{self.SIGN}推进教师数字素养提升的重要举措。下一步，{self.DEPT}将持续深化{topic}，不断丰富培训形式与内容，推动数字技术与教育教学深度融合，为区域教育高质量发展注入新动能。
（供稿：{self.DEPT}）"""
            path = docgen.unique_path("新闻稿", title)
            docgen.build_docx(title, body, path, with_sign=False)
            return title, str(path), body

        # 兜底：通用材料
        title = f"关于{topic}的材料"
        body = f"""一、基本情况
{ev_block}
二、下一步打算
围绕{topic}，进一步明确工作重点，细化工作措施，压实工作责任，确保各项工作有序推进、取得实效。"""
        path = docgen.unique_path("材料", title)
        docgen.build_docx(title, body, path, with_sign=True)
        return title, str(path), body
