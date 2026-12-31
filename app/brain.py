"""大脑：大模型（OpenAI 兼容接口）负责规划、写作、调用工具；断网/无 key 时走本地指令路由。"""
from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request

from . import persona, skills
from .config import DEFAULTS, DEFAULT_AGENT_NAME
from .tools import SCHEMA, Tools

log = logging.getLogger("brain")

# 资料库公私路由：个人材料类任务查个人资料库（工作资料库只作背景）；其余一律只查工作资料库
PERSONAL_INTENT_RE = re.compile(
    r"(个人(?:工作)?(?:简介|简历|总结|述职|事迹|材料|荣誉|获奖|成长|成果|业绩|档案|鉴定|自评|年度|年终)"
    r"|我的?(?:工作)?(?:简介|简历|总结|述职|事迹|荣誉|获奖|材料|成长|成果|业绩|档案)"
    r"|自我介绍|述职报告|述职述廉|述责述廉|职称评审申报|评职称|申报职称)")
UNIT_MATERIAL_RE = re.compile(
    r"(?:单位|部门|信息部|中心|学校|全区|我区|集体|科室|股室|我们部|本部门)"
    r"[^。；\n]{0,10}(?:工作总结|年度总结|汇报|报告|计划|总结|方案|通知)")


def is_personal_task(text: str) -> bool:
    # 判断是不是写/查个人材料（个人简介、个人总结、述职等）；是 → 只走个人资料库
    t = text or ""
    if not PERSONAL_INTENT_RE.search(t):
        return False
    if UNIT_MATERIAL_RE.search(t):
        # 同时出现单位材料字样时，只有去掉单位材料字样后仍明确指向个人才走个人库
        return bool(PERSONAL_INTENT_RE.search(UNIT_MATERIAL_RE.sub(" ", t)))
    return True



class Brain:
    def __init__(self, config, tools: Tools, kb=None, desk=None, catalog: list[dict] | None = None, pkb=None):
        self.cfg = config
        self.tools = tools
        self.kb = kb
        self.pkb = pkb if pkb is not None else getattr(tools, "pkb", None)
        self.desk = desk or tools.desk
        self.catalog = catalog or []
        self.history: list[dict] = []
        self.on_tool = None
        self.last_offline = False
        self.system_prompt = self._build_prompt()
        try:
            self._skills_block = skills.prompt_block()
        except Exception:  # noqa: BLE001
            self._skills_block = ""

    # ------------------------------------------------------------ prompt

    def _build_prompt(self) -> str:
        stats = self.kb.stats() if self.kb is not None else {}
        pstats = self.pkb.stats() if self.pkb is not None else {}
        brief = ""
        try:
            brief = self.desk.work_brief()
        except Exception:
            pass
        return persona.build_system_prompt(self.cfg, memory_text=self.tools.memory_text(),
                                           kb_stats=stats, brief=brief,
                                           skills_text=skills.prompt_block(), pkb_stats=pstats)

    def set_catalog(self, catalog: list[dict]) -> None:
        self.catalog = catalog
        self.tools.catalog = catalog

    def set_memory(self) -> None:
        self.system_prompt = self._build_prompt()
        try:
            self._skills_block = skills.prompt_block()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ 入口

    def reply(self, text: str, skill: dict | None = None) -> str:
        text = (text or "").strip()
        if not text:
            return ""
        # 技能装/卸或启停后（清单变了）立刻重建系统提示词，不用重开程序
        try:
            block = skills.prompt_block()
            if block != self._skills_block:
                self._skills_block = block
                self.system_prompt = self._build_prompt()
        except Exception:  # noqa: BLE001
            pass
        self.history.append({"role": "user", "content": text})
        sid = ""
        extra = ""
        if isinstance(skill, dict) and (skill.get("id") or skill.get("name")):
            sid = str(skill.get("id") or skill.get("name")).strip()
            sname = str(skill.get("name") or sid).strip()
            extra = (f"\n\n【本轮指定技能】用户已在输入框选用技能「{sname}」（id: {sid}）。"
                     f"本轮必须先调用 read_skill(name=\"{sid}\") 读取完整步骤，再严格按步骤执行；"
                     "配套文件用 read_skill_file 读，需要跑脚本用 run_command。")
        if self.cfg.has_llm:
            try:
                out = self._llm_reply(text, extra=extra)
                self.last_offline = False
            except Exception as e:  # noqa: BLE001
                log.warning("大模型调用失败，转本地: %s", e)
                self.last_offline = True
                if sid:
                    out = self.tools.dispatch("read_skill", {"name": sid})
                else:
                    out = self._offline_reply(text)
        else:
            self.last_offline = True
            if sid:
                out = self.tools.dispatch("read_skill", {"name": sid})
            else:
                out = self._offline_reply(text)
        self.history.append({"role": "assistant", "content": out})
        self._trim()
        return out

    def _trim(self) -> None:
        max_hist = int(self.cfg.get("behavior.max_history", 18))
        if len(self.history) > max_hist:
            self.history = self.history[-max_hist:]
            while self.history and self.history[0]["role"] != "user":
                self.history.pop(0)

    def reset(self) -> None:
        self.history.clear()

    # ------------------------------------------------------------ LLM

    def _post(self, payload: dict) -> dict:
        base = (self.cfg.get("llm.base_url", "") or "").rstrip("/")
        url = base + "/chat/completions"
        key = self.cfg.get("llm.api_key", "")
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer {key}")
        timeout = int(self.cfg.get("llm.timeout", 90))
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:400]
            raise RuntimeError(f"HTTP {e.code}: {body}") from e

    def _context_for(self, text: str) -> str:
        """自动 RAG：按公私路由资料库，把最相关的几段塞进本轮 system。"""
        if self.kb is None or len(text) < 5:
            return ""
        if re.search(r"^(你好|嗨|在吗|谢谢|哈哈|早安|晚安)", text):
            return ""
        query = text
        for w in ("帮我", "请", "查一下", "查查", "搜一下", "找一下", "资料", "告诉我", "关于"):
            query = query.replace(w, " ")
        if is_personal_task(text):
            blocks: list[str] = []
            if self.pkb is not None and self.pkb.available:
                try:
                    pblock, _hits = self.pkb.context_block(query, top_k=4, max_chars=2200)
                except Exception:
                    pblock = ""
                if pblock:
                    blocks.append("【个人资料库·预检索结果（写个人材料的依据，可引用）】\n" + pblock)
                else:
                    blocks.append("【个人资料库·预检索结果】个人资料库里没有检索到直接相关的内容；缺的个人事实请用【待补充】标出或先问用户，不要拿工作资料库的集体成绩来凑。")
            else:
                blocks.append("【个人资料库未配置】写个人材料应以个人资料库为准；目前还没配置个人资料文件夹，请提醒用户到 设置 → 资料库 → 个人资料文件夹 填写。涉及个人事实先用【待补充】标出，绝不拿工作资料库的集体成绩当个人成绩。")
            try:
                wblock, _hits2 = self.kb.context_block(query, top_k=3, max_chars=1500)
            except Exception:
                wblock = ""
            if wblock:
                blocks.append("【工作资料库·仅作单位背景参考（集体资料）】以下内容属于单位集体，不能直接写成个人成绩；"
                              "只有当个人资料库里明确证明本人是负责人/牵头人/主要成员/第一作者或带领团队获得时，才可按证据写成个人贡献：\n" + wblock)
            return "\n\n" + "\n\n".join(blocks)
        try:
            block, hits = self.kb.context_block(query, top_k=4, max_chars=2400)
        except Exception:
            return ""
        if not block:
            return ""
        return ("\n\n【本轮资料库预检索结果】以下片段由系统按问题自动从工作资料库（单位/集体资料）检索，可能相关也可能不对口；"
                "引用前请核对，必要时再用 search_archive / read_document 查证（本轮未检索个人资料库，个人材料不得混入单位材料）：\n" + block)

    def _llm_reply(self, user_text: str, extra: str = "") -> str:
        ctx = self._context_for(user_text)
        messages: list[dict] = [{"role": "system", "content": self.system_prompt + ctx + (extra or "")}]
        messages += self.history
        rounds = max(1, int(self.cfg.get("llm.max_rounds", 28)))
        max_calls = max(4, int(self.cfg.get("llm.max_tool_calls", 40)))
        total_calls = 0
        for rnd in range(rounds):
            self._shrink_tools(messages)
            payload = {
                "model": self.cfg.get("llm.model", "deepseek-chat"),
                "messages": messages,
                "tools": self.tools.schema,
                "tool_choice": "auto",
                "temperature": float(self.cfg.get("llm.temperature", 0.6)),
            }
            data = self._post(payload)
            try:
                msg = data["choices"][0]["message"]
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"接口返回看不懂：{str(data)[:300]}") from e
            calls = msg.get("tool_calls") or []
            if not calls:
                content = (msg.get("content") or "").strip()
                return content or persona.pick(persona.DONE)
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            left_rounds = rounds - rnd - 1
            warned = False
            for c in calls:
                fn = (c.get("function") or {})
                name = fn.get("name") or ""
                raw = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw) if isinstance(raw, str) else (raw or {})
                except Exception:
                    args = {}
                total_calls += 1
                if self.on_tool:
                    try:
                        self.on_tool(name, args)
                    except Exception:
                        pass
                if total_calls > max_calls:
                    result = ("本轮工具调用总次数已达上限，别再调工具了，"
                              "请直接基于已经拿到的信息回答用户，没做完的说明差在哪。")
                else:
                    result = self.tools.dispatch(name, args)
                # 步数预算快用完时，在工具结果末尾提醒收尾交付，而不是让循环跑到断气
                left_calls = max_calls - total_calls
                if not warned and (left_rounds <= 1 or left_calls <= 3):
                    warned = True
                    result = (str(result)[:5200] +
                              f"\n\n【步数提醒】本次任务最多 {rounds} 轮 / {max_calls} 次工具调用，"
                              f"现在只剩 {left_rounds} 轮、{max(0, left_calls)} 次调用。"
                              "请立刻停止检索，用手里已有的信息把活干完（该写表格的用 edit_table 写、"
                              "该导出的导出），然后回答用户；实在查不到的写【待补充】。")
                messages.append({
                    "role": "tool",
                    "tool_call_id": c.get("id") or name,
                    "content": str(result)[:6000],
                })
        return self._wrap_up(messages)

    @staticmethod
    def _shrink_tools(messages: list[dict], budget: int = 36000, keep_recent: int = 6) -> None:
        """上下文护栏：工具结果累计太长时，把较早的长结果压成开头，保住最近几轮、不撑爆上下文。"""
        tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]

        def total() -> int:
            return sum(len(str(m.get("content") or "")) for m in messages[1:])

        if total() <= budget:
            return
        for i in tool_idx[:-keep_recent]:
            if total() <= budget:
                break
            c = str(messages[i].get("content") or "")
            if len(c) > 800:
                messages[i]["content"] = c[:600] + "\n…（这条较早的工具结果较长，已压缩；需要时重新调用工具即可）"

    def _wrap_up(self, messages: list[dict]) -> str:
        """轮数用完了：不带工具再问一次，让模型交代已完成/未完成，而不是只说一句丧气话。"""
        try:
            self._shrink_tools(messages)
            payload = {
                "model": self.cfg.get("llm.model", "deepseek-chat"),
                "messages": messages + [{
                    "role": "user",
                    "content": "（系统提示）步数预算用完了，不要再调用工具。请用两三句话向用户交代："
                               "已经完成了哪些（写入了哪个文件/哪些单元格）、还差什么、建议下一步怎么做。",
                }],
                "temperature": 0.3,
            }
            data = self._post(payload)
            content = ((data["choices"][0]["message"].get("content") or "")).strip()
            if content:
                return content
        except Exception as e:  # noqa: BLE001
            log.warning("收尾总结失败：%s", e)
        return "这活儿绕的步骤有点多，我先停在这儿。可以把要求拆小一点再交给我。"

    # ------------------------------------------------------------ 本地指令

    def _personal_missing(self) -> str:
        return ("个人资料库还没配置，我不好拿单位的材料来充数。请到 设置 → 资料库 → 个人资料文件夹 填上你的个人资料文件夹"
                "（个人简历、个人总结、个人荣誉、职称材料等），保存后我建好索引，再帮你写个人材料。")

    def _offline_reply(self, text: str) -> str:
        t = text.strip()
        low = t.lower()

        def done(extra: str = "") -> str:
            return f"{persona.pick(persona.DONE)}{extra}"

        # 打招呼
        if re.fullmatch(r"(你好|哈啰|哈喽|嗨|hi|hello|在吗|在不在|在|小信|早上好|上午好|下午好|晚上好|早安|晚安|谢谢|多谢|辛苦了|好的|ok)[呀啊啦!！。.～~，,\s]*", low):
            if re.search(r"谢谢|多谢|辛苦", t):
                return "不客气，应该的。还有活儿随时叫我。"
            return persona.pick(persona.GREETINGS, name=self.cfg.get("agent_name", "") or DEFAULT_AGENT_NAME)

        if re.search(r"(你是谁|你叫什么|介绍一下你|自我介绍|你是干什么的)", t):
            _name = self.cfg.get("agent_name", "") or DEFAULTS["agent_name"]
            _org = (self.cfg.get("work.org", "") or "").strip() or DEFAULTS["work"]["org"]
            return (f"我是{_name}，{_org}的数字员工，住在这台电脑里。"
                    "资料库里的文件我都能翻，写材料、记台账、排待办、桌面跑腿也归我管。")

        if re.search(r"(你会什么|能做什么|有什么功能|帮我做什么|怎么用|能帮我干嘛)", t):
            return persona.pick(persona.HELP)

        # 技能（Skills）：安装 / 卸载 / 启用停用 / 列表 / 读步骤
        m = re.search(r"^(?:帮我|请|给我)?(?:安装|装|添加|导入|更新)(?:一个|个|一下)?(?:技能包|技能|skill)[：:\s]+(.+)$", t, re.I)
        if m:
            return self.tools.dispatch("install_skill", {"source": m.group(1).strip().strip("「」\"'“”《》")})
        if re.fullmatch(r"(?:帮我|请)?(?:安装|装|添加|导入)(?:一个|个|一下)?(?:技能包|技能|skill)[？?。!！]*", t, re.I):
            return ("装哪个？把技能包 zip 或技能文件夹的完整路径发我，比如：安装技能 D:\\技能包\\会议纪要.zip；"
                    "也可以去「设置 → 技能」里点按钮安装。")
        m = re.search(r"^(?:帮我|请)?(?:卸载|删除|删掉|移除)(?:技能|skill)[：:\s]+(.+)$", t, re.I)
        if m:
            return self.tools.dispatch("uninstall_skill", {"name": m.group(1).strip().strip("「」\"'“”《》")})
        m = re.search(r"^(?:帮我|请)?(启用|开启|停用|禁用|关闭)(?:技能|skill)[：:\s]+(.+)$", t, re.I)
        if m:
            on = m.group(1) in ("启用", "开启")
            return self.tools.dispatch("set_skill_enabled", {"name": m.group(2).strip().strip("「」\"'“”《》"), "enabled": on})
        m = re.search(r"^(?:读|查看|打开|看看)(?:一下)?(?:技能|skill)[：:\s]+(.+)$", t, re.I)
        if m and not re.search(r"(清单|列表|有哪些|哪些)$", m.group(1).strip()):
            return self.tools.dispatch("read_skill", {"name": m.group(1).strip().strip("「」\"'“”《》")})
        if (re.search(r"技能|skills?", low)
                and re.search(r"(有哪些|有什么|哪些|列出|列表|清单|查看|看看|装了|已安装|我的)", t)):
            return self.tools.dispatch("list_skills", {})

        # 软件更新（公开仓库有新版本时自动下载，重启生效）
        if re.search(r"^(?:帮我|请)?(?:检查|看看|查一下|查查|查|搜一下)(?:一下)?(?:更新|新版本|最新版本|升级|有没有新版本)"
                     r"|有没有(?:新版本|更新)|有新版本(?:吗|没|么)|最新版本是|版本号|当前版本|现在(?:是)?(?:什么|哪个)版本", t):
            return self.tools.dispatch("check_update", {})
        if (re.search(r"^(?:帮我|请)?(?:立即|马上|现在|直接|赶紧)?(?:重启)?(?:更新|升级)"
                      r"(?:程序|软件|版本|到最新版?本?|到新版本|安装新版本|一下)?[吧啊。！!～~]*$", t)
                or re.search(r"重启(?:更新|升级)|(?:立即|马上|现在就?)(?:更新|升级)", t)):
            return self.tools.dispatch("apply_update", {})

        # 微信文件传输助手：监听开关 / 状态 / 主动发消息
        m_wx_on = re.search(
            r"^(?:帮我|请)?(开启|打开|启用|关闭|关掉|停用|关)(?:一下)?(?:电脑端?的?)?(?:微信)?(?:文件传输助手)?(?:的)?(?:监听|监控)"
            r"(?:功能)?[吧了啊。！!～~]*$", t)
        if m_wx_on:
            on = m_wx_on.group(1) in ("开启", "打开", "启用")
            setter = getattr(self.tools, "set_wechat_watch", None)
            return setter(on) if setter else "监听开关暂时不可用。"
        if ((re.search(r"(微信|文件传输助手).*(监听|监控)|(监听|监控).*(微信|文件传输助手)", t)
             and re.search(r"(状态|开着|关着|开了|关没|怎么样|在监听|生效|正常|开着吗|开了吗|开着没|有没有)", t))
                or re.fullmatch(r"(?:看看|查看|查一下)?(?:电脑端?的?)?(?:微信|文件传输助手)(?:的)?(?:监听|监控)(?:状态)?[？?。!！]*", t)):
            return self.tools.dispatch("wechat_status", {})
        m_wx_a = re.search(
            r"^(?:帮我|请)?(?:发到|发往|发至)(?:我的?)?(?:电脑端?的?)?(?:微信)?(?:文件传输助手|微信)?"
            r"\s*[：:，,\s]\s*(.+)$", t)
        m_wx_b = re.search(
            r"^(?:帮我|请)?(?:给|向|往|对|用|通过)?(?:我的?)?(?:电脑端?的?)?(?:微信|文件传输助手)(?:的)?(?:文件传输助手)?\s*"
            r"(?:发(?:送|个|条|一条|一下)?(?:消息|信息)?\s*[：:，,]?\s*|说\s*[：:]\s*)(.+)$", t)
        m_wx = m_wx_a or m_wx_b
        if m_wx and not re.search(r"(监听|监控|状态|开启|打开|启用|关闭|关掉|停用)", t):
            body = m_wx.group(1).strip()
            if body:
                return self.tools.dispatch("wechat_send", {"text": body})

        # 定时任务：查看 / 取消（停用）/ 删除 / 新建
        _sched_kw = re.search(r"(定时任务|计划任务|定时提醒|提醒|闹钟|定时)", t)
        if _sched_kw and "待办" not in t and re.search(r"(有哪些|有什么|列表|清单|列出|查看|看看|查一下|我的|详情|状态)", t) \
                and not re.search(r"(取消|停用|关闭|删|移除|新建|创建|添加|设置|设个|加个|开启|启用|打开)", t) \
                and not re.search(r"(提醒我|到点)", t):
            return self.tools.dispatch("list_schedules", {})
        if _sched_kw and re.search(r"(删掉|删除|移除|不要了|取消|停用|停掉|停止|关闭|关掉|暂停|开启|启用|打开|恢复)", t):
            from . import scheduler as _sch
            _tasks = _sch.load()
            _ident = _sch.ident_in_text(t, _tasks)
            if not _ident:
                m_id = re.search(r"(\d+)\s*[号个条]?", t)
                if m_id and re.search(r"(?:#|第|编号|任务)\s*\d+", t):
                    _ident = m_id.group(1)
            if not _ident:
                return "要" + ("删除" if re.search(r"(删|移除|不要)", t) else "停用") + "哪个定时任务？说编号或名字都行，比如「取消定时任务 #1」；先说「有哪些定时任务」也能看清单。"
            if re.search(r"(删掉|删除|移除|不要了)", t):
                return self.tools.dispatch("remove_schedule", {"ident": _ident})
            _on = bool(re.search(r"(开启|启用|打开|恢复)", t)) and not re.search(r"(取消|停用|停掉|停止|关闭|关掉|暂停|删)", t)
            return self.tools.dispatch("set_schedule_enabled", {"ident": _ident, "enabled": _on})
        _sched_hint = re.search(r"(定时|每天|每日|每周|每星期|每月|每个工作日|工作日|闹钟)", t) and re.search(r"\d{1,2}\s*(?:[:：]|点|时)", t)
        _sched_hint2 = (re.search(r"(提醒我|到点)", t)
                        and re.search(r"(今天|明天|后天|大后天|(?:20\d{2}[-/年.])?\d{1,2}[-/月.]\d{1,2}[日号]?)\s*(?:凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|晚间)?\s*\d{1,2}\s*(?:[:：]|点|时)", t))
        if _sched_hint or _sched_hint2:
            from . import scheduler as _sch
            _spec, _err = _sch.parse_natural(t)
            if _spec:
                return self.tools.dispatch("add_schedule", _spec)
            return _err or "没看懂这条定时任务，换个说法试试，比如：每天 8:00 生成今日工作简报。"

        # 音乐：带播放模式的点歌 / 切换播放模式
        m_mp = re.search(
            r"^(?:帮我|给我|请)?(?P<mode>单曲循环|循环播放|循环放|连续播放|连续放|连播|顺序播放|一直放(?:音乐|歌)?|只放一首|播完就停)"
            r"[\s，,]*?(?:一下|点|一首|首)?[\s，,]*?(?P<q>[^。！!？?]{0,30}?)(?:吧|呗|谢谢|一下)?[。！!～~？?]*$", t)
        if m_mp:
            mw, mq = m_mp.group("mode"), (m_mp.group("q") or "").strip().strip("「」\"'“”《》")
            act = ("one" if mw == "单曲循环" else
                   "loop" if (mw.startswith("循环") or mw.startswith("一直放")) else
                   "single" if mw in ("只放一首", "播完就停") else "list")
            if mq in ("", "这首歌", "这首", "这一首", "当前这首", "现在这首", "当前", "放这首歌"):
                return self.tools.dispatch("music_control", {"action": act})
            if mq.endswith("的歌"):
                mq = mq[:-2].strip()
            elif mq.endswith("歌曲"):
                mq = mq[:-2].strip()
            return self.tools.dispatch("play_music", {"query": mq, "mode": act})
        # 音乐：播放 / 控制
        if re.search(r"(暂停|停一下).*(音乐|歌|播放)|^暂停(音乐|播放)?$", t):
            return self.tools.dispatch("music_control", {"action": "pause"})
        if re.search(r"(停止|关掉|关了|停掉|别放|不想听).*(音乐|歌|播放)|^(停止音乐|关掉音乐|别放了|停止播放|停掉音乐)$", t):
            return self.tools.dispatch("music_control", {"action": "stop"})
        if re.search(r"^(下一首|换一首|切歌|下一曲|换首歌|下首)[吧啊。！!～~]*$", t) or re.search(r"(换|来)一首(别的|其他)?的?歌", t):
            return self.tools.dispatch("music_control", {"action": "next"})
        if re.search(r"(继续|恢复).*(播放|放|听|音乐|歌)", t) and not re.search(r"(放一首|放首|放点|来点|来一首)", t):
            return self.tools.dispatch("music_control", {"action": "resume"})
        if re.search(r"(在放什么|放的什么歌|现在.*(什么歌|哪首歌)|播放状态|音乐状态)", t):
            return self.tools.dispatch("music_control", {"action": "status"})
        m_play = re.search(
            r"^(?:帮我|给我|请)?(?:播放|放|来点|来一首|来首|听听|听)(?:一首|首|点|一些|段|个)?(?P<q>[^。！!？?]{0,30}?)(?:吧|呗|谢谢|一下)?[。！!～~？?]*$",
            t)
        if m_play and (re.search(r"(音乐|歌|曲|钢琴|bgm|BGM|背景)", t)
                       or re.match(r"^(?:帮我|给我|请)?(?:播放|放一首|放首|来一首|来首)", t)):
            q = (m_play.group("q") or "").strip().strip("「」\"'“”《》")
            if q in ("音乐", "歌", "歌曲", "首歌", "点音乐", "背景音乐", "bgm", "BGM", "点歌", "首", "一首", "点", "一些"):
                q = ""
            elif q.endswith("的歌"):
                q = q[:-2].strip()
            elif q.endswith("歌曲"):
                q = q[:-2].strip()
            return self.tools.dispatch("play_music", {"query": q})

        # 工作简报
        if re.search(r"(工作简报|今日工作|今天.*(安排|要干|该干|做什么|忙什么)|有什么安排|工作台|今天怎么样)", t):
            return self.desk.work_brief()

        # 待办
        m = re.search(r"^(?:帮我)?(?:加个?待办|记个?待办|待办事项|新增待办|待办|提醒我|别忘了)[：:\s]+(.+)$", t)
        if m:
            return self.tools.dispatch("add_todo", {"text": m.group(1).strip()})
        if re.search(r"^(我的|查看|看看|看下|列出)?待办(清单|列表|事项)?[？?。]?$|还有(什么|哪些)(事|待办)|有(什么|哪些)待办|待办.*(有哪些|清单|列表)", t):
            return self.tools.dispatch("list_todos", {"include_done": "全部" in t or "已完成" in t})
        m = re.search(r"(?:完成|做完了|搞定了|已办|划掉|勾掉)\s*(?:第|#)?\s*(\d+|[^\s，。]{1,12})", t)
        if m and ("待办" in t or "事" in t or m.group(1).isdigit()):
            return self.tools.dispatch("complete_todo", {"ident": m.group(1)})

        # 台账
        if re.search(r"(导出|生成|输出).*(台账|流水账)", t):
            ym = re.search(r"(20\d{2})\s*年?", t)
            mm = re.search(r"(\d{1,2})\s*月", t)
            return self.tools.dispatch("export_ledger", {"year": ym.group(1) if ym else "", "month": mm.group(1) if mm else ""})
        if re.search(r"(查|看|列出|看看).*(台账|流水账|做了哪些事|做了什么)", t) or re.search(r"^(本月|这个月|今年).*(台账|流水账|做了)", t):
            ym = re.search(r"(20\d{2})", t)
            mm = re.search(r"(\d{1,2})\s*月", t)
            return self.tools.dispatch("list_ledger", {"year": ym.group(1) if ym else "", "month": mm.group(1) if mm else ""})
        m = re.search(r"(?:记台账|记流水账|记工作台账|记一下|记一笔|帮我记|流水账)[：:\s]*(.+)$", t)
        if m:
            body = m.group(1).strip()
            cat = ""
            for k, v in (("培训", "培训"), ("听课", "听课指导"), ("精品课", "听课指导"), ("科创", "科创竞赛"),
                         ("竞赛", "科创竞赛"), ("平台", "平台应用"), ("会议", "会议"), ("材料", "材料"), ("直播", "直播")):
                if k in body:
                    cat = v
                    break
            return self.tools.dispatch("add_ledger", {"content": body, "category": cat or "日常工作"})

        # 个人材料（个人简介 / 个人总结 / 述职报告）：只依据个人资料库，绝不拿单位集体成绩充数
        m_pkind = re.search(r"(个人简介|个人简历|个人工作总结|个人年度总结|个人年终总结|个人总结|个人述职报告|个人述职|述职报告|述职述廉|自我介绍|个人事迹材料|个人事迹)", t)
        if m_pkind and re.search(r"(写|起草|拟|出|来|生成|做|整理|帮我)", t):
            return self._offline_draft(t, m_pkind.group(1))

        # 写材料（本地模板起草）
        m_kind = re.search(r"(通知|方案|工作计划|计划|工作总结|总结|汇报材料|汇报|讲话稿|讲话|发言稿|致辞|新闻稿|推文|通讯稿|材料)", t)
        if re.search(r"(写|起草|拟|出|来|生成|做)\s*(一份|一个|一篇|个|篇|份)?.*" + (m_kind.group(0) if m_kind else "____"), t) and m_kind:
            return self._offline_draft(t, m_kind.group(0))

        # 邮箱：查收件箱 / 未读邮件（发送邮件需要收件人+正文，交给大模型或明确指令）
        if (re.search(r"(查|看|翻|收).{0,4}(邮件|邮箱|收件箱|来信)|^(未读|新)邮件|有没有(新)?邮件", t)
                and not re.search(r"(发送|发一?封|发给|写给|写邮件|回复|转发|回邮件)", t)):
            folder = "收件箱"
            for k, v in (("已发送", "已发送"), ("发件箱", "已发送"), ("垃圾", "垃圾箱"), ("草稿", "草稿箱"), ("删除", "已删除")):
                if k in t:
                    folder = v
                    break
            unread = bool(re.search(r"(未读|新邮件|有没有.*邮件)", t))
            kw = ""
            mkw = re.search(r"(?:主题|关于|来自|有关)[：:\s]*([^\s，。？?]{1,20})", t)
            if mkw:
                kw = mkw.group(1)
            return self.tools.dispatch("list_emails", {"folder": folder, "limit": 10,
                                                       "unread_only": unread, "keyword": kw})

        # 部门信息
        if re.search(r"(职责|分工|有谁|哪些人|人员|成员|部长|电话|邮箱)", t) and not re.search(r"(获奖|名单|老师)", t):
            ans, _ = self.kb.answer(t) if self.kb is not None else ("", [])
            return ans

        # 桌面：摄像头拍照（放在「截图」前面，避免「摄像头截图」被当成屏幕截图）
        if re.search(r"(拍照|拍张照|拍个照|拍一张照?|拍照片|拍个照片|用摄像头|开摄像头|打开摄像头|摄像头看看|摄像头拍|摄像头截图|camera_snapshot)", low) \
                and not re.search(r"(不拍|别拍|不用拍|关掉摄像|关闭摄像)", low):
            want_look = bool(re.search(r"(看看|看到|看见|什么|啥|是谁|谁|认识|识别|内容|写着|写了|文字|读)", t))
            r = self.tools.dispatch("camera_snapshot", {"analyze": want_look})
            if "拍好" in r:
                head = "拍好了，照片在下面，点图片卡片就能看。"
                m_desc = re.search(r"画面内容（视觉模型识别）：\n(.+?)(?:\n（|$)", r, re.S)
                if m_desc:
                    return head + "\n画面里：" + m_desc.group(1).strip()
                m_err = re.search(r"画面识别没成功：([^\n]+)", r)
                if m_err:
                    return head + "\n不过画面内容没认出来：" + m_err.group(1).strip()
                return head
            return r

        # 桌面：截图
        if re.search(r"(截图|截屏|屏幕)?(截|抓)个?(图|屏)|screenshot", low):
            r = self.tools.dispatch("screenshot", {})
            return f"截好了。{'' if '失败' not in r else r}"

        if re.search(r"(显示桌面|回到桌面|最小化全部|收起窗口)", t):
            self.tools.dispatch("show_desktop", {})
            return "桌面清好了。"
        if re.search(r"(锁屏|锁定屏幕|锁一下)", t):
            self.tools.dispatch("lock_screen", {})
            return "锁啦，快去忙。"

        # 音量
        m = re.search(r"(音量|声音|喇叭).*?(\d{1,3})", t)
        if m:
            lv = min(100, max(0, int(m.group(2))))
            self.tools.dispatch("set_volume", {"action": "level", "level": lv})
            return f"音量调到 {lv}% 了。"
        if re.search(r"(静音|mute)", low):
            self.tools.dispatch("set_volume", {"action": "mute"})
            return "静音了。"
        if re.search(r"(音量|声音).*(大|大声|调高|加大)", t):
            self.tools.dispatch("set_volume", {"action": "up", "steps": 6})
            return "调大了。"
        if re.search(r"(音量|声音).*(小|小声|调低|减小)", t):
            self.tools.dispatch("set_volume", {"action": "down", "steps": 6})
            return "调小了。"

        if re.search(r"(几点|现在时间|日期|几号|星期几|礼拜几)", t):
            return self.tools.dispatch("get_time", {})
        if re.search(r"(剪贴板|复制了什么|我复制)", t):
            return self.tools.dispatch("clipboard", {"action": "get"})
        m = re.search(r"(?:记住|记一下|帮我记)[：:\s]*(.+)", t)
        if m and "台账" not in t:
            body = m.group(1).strip()
            return self.tools.dispatch("remember", {"key": body[:12], "value": body})

        if re.search(r"(装了哪些|有什么程序|列出程序|程序列表)", t):
            return self.tools.dispatch("list_installed_apps", {"keyword": ""})

        # 关闭程序
        m = re.search(r"(?:帮我)?(?:关掉|关闭|关一下|关了吧|关起来|退出|结束掉|结束)\s*[：:]?\s*(.+?)(?:吧|啦|一下|好吗|谢谢)?[。！!～~]*$", t)
        if not m:
            m = re.search(r"(?:把|将)\s*(.+?)\s*(?:关掉|关闭|关一下|关了吧|关起来|退出|结束掉)[。！!～~]*$", t)
        if m:
            target = m.group(1).strip().strip("「」\"'“”")
            if target and not re.fullmatch(r"(掉|闭|了)", target) and "台账" not in target:
                return self.tools.dispatch("close_app", {"name": target})

        # 打开资料库文件/文件夹
        m = re.search(r"(?:打开|调出|找出|看看)\s*(.{2,40}?)(?:的)?(?:文件|文件夹|资料|文档)?[。！!～~]*$", t)
        if m and re.search(r"(资料|文件|文档|文件夹|通知|方案|总结|名单|表格|照片)", t) and self.kb is not None:
            kw = m.group(1).strip().strip("「」\"'“”")
            files = self.kb.find_files(kw, limit=5)
            if files:
                f = files[0]
                target = str(self.kb.root / f["rel"])
                self.tools.dispatch("open_path", {"path": target})
                return f"翻到了：{f['name']}（{f['year']} · {f['cat']}），已经帮你打开。"

        # 打开程序
        m = re.search(r"(?:帮我)?(?:打开|开启|启动|叫出|开一下|开个|运行)\s*[：:]?\s*(.+?)(?:吧|啦|一下|好吗|谢谢)?[。！!～~]*$", t)
        if not m:
            m = re.search(r"(?:帮我)?(?:打开|开启|启动|叫出|开一下|开个|运行)\s*[：:]?\s*(.+)$", t)
        if not m:
            m = re.search(r"(?:把|将)\s*(.+?)\s*(?:打开|开起来|叫出来|启动)[。！!～~]*$", t)
        if m:
            target = m.group(1).strip().strip("「」\"'“”")
            if target and not re.search(r"^(资料|文件|文件夹)", target):
                from . import appscan
                ok, msg, entry = appscan.open_app(self.tools.catalog, target)
                if ok:
                    name = entry["name"] if entry else target
                    return persona.pick(["开好了，{n}已启动。", "{n}帮你打开了。", "好啦，{n}开着了。"], n=name)
                if "都没起来" in msg:
                    return f"欸，{msg}"
                suggestion = appscan.search(self.tools.catalog, target, limit=3)
                if suggestion:
                    return f"没找到「{target}」，你是要 {'、'.join(e['name'] for e in suggestion)} 吗？"
                # 可能是网址/文件路径
                if "." in target and " " not in target:
                    return self.tools.dispatch("open_url", {"target": target})
                return persona.pick(persona.NOT_FOUND, q=target)

        # 搜索网页
        m = re.search(r"(?:帮我)?(?:上网搜|搜索一下|搜一下|搜索|百度|谷歌)\s*(?:一下)?\s*[：:]?\s*(.+)", t, re.I)
        if m:
            q = m.group(1).strip()
            if q:
                self.tools.dispatch("open_url", {"target": q})
                return f"帮你搜「{q}」了，网页开在浏览器里。"

        # 查资料（公私分开：个人材料类只查个人资料库，其余只查工作资料库）
        m = re.search(r"^(?:帮我)?(?:查一下|查查|查询|查|搜一下|找一下|翻一下|资料)[：:\s]*(.+)$", t)
        q = m.group(1).strip() if m else None
        if q and self.kb is not None:
            if is_personal_task(t) or is_personal_task(q):
                if self.pkb is None or not self.pkb.available:
                    return self._personal_missing()
                ans, _hits = self.pkb.answer(q)
                return "（依据个人资料库）" + ans
            ans, hits = self.kb.answer(q)
            return ans
        if self.kb is not None and re.search(r"(吗|呢|多少|哪些|什么|怎么样|如何|是不是|有没有|是谁|何时|什么时候|情况|进展|数据|获奖|名单|总结|计划)\s*[？?。]?$", t) and len(t) >= 5:
            if is_personal_task(t):
                if self.pkb is None or not self.pkb.available:
                    return self._personal_missing()
                ans, _hits = self.pkb.answer(t)
                return "（依据个人资料库）" + ans
            ans, hits = self.kb.answer(t)
            if "没找到" not in ans.splitlines()[0]:
                return ans

        # 存在 kb 时对任何较长陈述都尝试检索
        if self.kb is not None and len(t) >= 6:
            if is_personal_task(t):
                if self.pkb is None or not self.pkb.available:
                    return self._personal_missing()
                ans, hits = self.pkb.answer(t)
                if hits:
                    return "（依据个人资料库）" + ans
            else:
                ans, hits = self.kb.answer(t)
                if hits:
                    return ans

        if not self.cfg.has_llm:
            return ("我现在的思路是本地模式：能查资料库、写材料初稿、记台账、排待办、看简报，也能开关程序、截图、摄像头拍照并识别画面内容。"
                    "复杂一点的对话，到设置里把 API Key 填上就好；或者换个说法，比如「查一下2026年精品课获奖情况」。")
        return persona.pick(persona.CANNOT)

    # ------------------------------------------------------------ 本地起草

    _KIND_NORM = {
        "通知": "通知", "方案": "方案", "工作计划": "工作计划", "计划": "工作计划",
        "工作总结": "工作总结", "总结": "工作总结", "汇报材料": "汇报材料", "汇报": "汇报材料",
        "讲话稿": "讲话稿", "讲话": "讲话稿", "发言稿": "讲话稿", "致辞": "讲话稿",
        "新闻稿": "新闻稿", "推文": "新闻稿", "通讯稿": "新闻稿", "材料": "材料",
        "个人总结": "个人总结", "个人工作总结": "个人总结", "个人年度总结": "个人总结", "个人年终总结": "个人总结",
        "个人简介": "个人简介", "个人简历": "个人简介", "自我介绍": "个人简介",
        "述职报告": "述职报告", "个人述职报告": "述职报告", "个人述职": "述职报告", "述职述廉": "述职报告",
        "个人事迹材料": "个人总结", "个人事迹": "个人总结",
    }

    def _offline_draft(self, text: str, kind_word: str) -> str:
        kind = self._KIND_NORM.get(kind_word, kind_word)
        personal = kind in ("个人总结", "个人简介", "述职报告")
        topic = ""
        m = re.search(r"(?:关于|围绕|就)\s*(.+?)\s*的?\s*" + re.escape(kind_word), text)
        if m:
            topic = m.group(1).strip()
        if not topic:
            m = re.search(r"(?:写|起草|拟|出|来|生成|做|整理)\s*(?:一份|一个|一篇|个|篇|份)?\s*(?:关于|围绕)?\s*(.+?)\s*(?:的)?\s*" + re.escape(kind_word), text)
            if m:
                topic = m.group(1).strip()
        topic = re.sub(r"^(?:一份|一个|一篇|份|篇|个)?(?:关于|围绕)?", "", topic or "").strip("的 　")
        topic = re.sub(r"^(?:我的|本人的?|我)", "", topic).strip("的 　")
        if personal:
            if topic in ("", "一份", "一份工作", "工作"):
                topic = "个人工作"
        elif not topic and self.desk is not None:
            led = self.desk.ledger()
            if led:
                topic = led[-1]["content"][:24]
        if not topic:
            topic = "单位重点工作"
        if self.desk is None:
            return "工作台还没准备好，稍后再试。"
        title, path, body = self.desk.draft(kind, topic, "")
        self.tools.outputs.append({"kind": "docx", "title": title, "path": path, "sub": f"{kind} · Word 初稿"})
        self.desk.outputs.clear()
        preview = body.replace("\n", " ")[:90]
        return f"{persona.pick(persona.DONE)}《{title}》已按公文版式排好 Word，存在产出目录。正文开头：{preview}……"
