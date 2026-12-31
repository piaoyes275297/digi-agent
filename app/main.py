"""入口：python -m app.main  （开发调试用 python -m app.main --selftest）"""
from __future__ import annotations

import logging
import sys
import threading
import tkinter as tk
from collections import deque
from pathlib import Path

from . import appscan, skills, winapi
from .brain import Brain
from .config import Config, DEFAULTS, DEFAULT_AGENT_NAME
from .kb import KB
from .logs import setup_logging
from .stt import Listener
from .tools import SCHEMA, Tools
from .tts import Speaker
from .ui import AgentApp
from .worktools import WorkDesk

log = logging.getLogger("main")


class Confirmer:
    def __init__(self):
        self.cb = None

    def __call__(self, title: str, detail: str) -> bool:
        if self.cb is None:
            return True
        try:
            return self.cb(title, detail)
        except Exception:
            return False


def main(argv: list[str] | None = None) -> int:
    argv = argv or sys.argv[1:]
    setup_logging("-v" in argv)
    winapi.enable_dpi_awareness()
    winapi.set_app_user_model_id()  # 任务栏图标用窗口图标（DIGI 字母标），不显示 pythonw 默认图标

    if "--selftest" in argv:
        return selftest()

    try:  # 手动 python -m app.main 启动时也清一下改名前的旧文件
        updater.cleanup_legacy()
    except Exception:
        pass

    if not winapi.single_instance():
        log.info("已有实例在跑，把窗口叫到前面")
        _name = Config().get("agent_name", "") or DEFAULT_AGENT_NAME
        if not winapi.bring_existing_to_front(f"{_name} · DIGI Agent"):
            winapi.bring_existing_to_front("DIGI Agent")
        return 0

    cfg = Config()
    kb = KB(cfg)
    pkb = KB(cfg, "personal")
    desk = WorkDesk(cfg, kb, pkb)
    speaker = Speaker(cfg)
    speaker.start()
    listener = Listener(cfg)
    confirmer = Confirmer()
    tools = Tools(cfg, catalog=[], confirm=confirmer, kb=kb, pkb=pkb, desk=desk)
    brain = Brain(cfg, tools, kb=kb, desk=desk, catalog=[], pkb=pkb)

    root = tk.Tk()
    app = AgentApp(root, cfg, speaker, listener, brain, kb=kb, desk=desk, pkb=pkb)
    confirmer.cb = app.confirm

    def _cached_app_count() -> int:
        try:
            import json
            data = json.loads(appscan.CACHE.read_text(encoding="utf-8"))
            return len(data.get("items", []))
        except Exception:
            return 0

    if cfg.get("awakening.enabled", True):
        def _awake() -> None:
            from . import awakening
            try:
                facts = awakening.scan(kb, desk, has_llm=cfg.has_llm, pkb=pkb)
            except Exception as e:  # noqa: BLE001
                log.warning("环境扫描失败: %s", e)
                facts = {"has_llm": cfg.has_llm}
            full = bool(cfg.get("awakening.every_time", False)) or not cfg.get("awakening.done", False)
            app.start_awakening(facts, first_time=full)

        root.after(700, _awake)
    else:
        _wname = cfg.get("agent_name", DEFAULTS["agent_name"]) or DEFAULTS["agent_name"]
        hello = (f"{_wname}上线。资料库 {kb.stats().get('files', 0)} 份资料在线，有什么要办的？"
                 if cfg.has_llm else f"{_wname}上线。大模型还没接通，本地资料库、写材料、台账待办照样能用。")
        root.after(800, lambda: app.chat.add("assistant", hello))
        root.after(1000, lambda: speaker.say(hello))

    # 首次运行且索引为空：后台自动建索引（工作资料库、已配置的个人资料库各自建）
    need_work = not kb.chunks
    need_personal = bool(pkb is not None and pkb.available and not pkb.chunks)
    if need_work or need_personal:
        def _first_build():
            try:
                if need_work:
                    app.q.put(("note", "工作资料索引为空，正在首次建立（约 1-2 分钟）…"))
                    st = kb.build(progress=lambda m: app.q.put(("note", m)))
                    app.q.put(("kb_done", st))
                if need_personal:
                    app.q.put(("note", "个人资料索引为空，正在建立（只索引个人资料文件夹）…"))
                    st2 = pkb.build(progress=lambda m: app.q.put(("note", m)))
                    app.q.put(("kb_done", st2))
            except Exception as e:  # noqa: BLE001
                app.q.put(("kb_err", str(e)))

        root.after(1500, lambda: threading.Thread(target=_first_build, name="kb-first", daemon=True).start())

    # 后台建程序目录
    def build_catalog():
        try:
            cat = appscan.load_catalog()
            app.q.put(("catalog", cat))
        except Exception as e:  # noqa: BLE001
            app.q.put(("error", f"程序目录建不起来：{e}"))

    threading.Thread(target=build_catalog, name="catalog", daemon=True).start()

    def on_close():
        app.quit()

    root.protocol("WM_DELETE_WINDOW", on_close)

    def report(exc, val, tb):
        log.exception("界面异常", exc_info=(exc, val, tb))
        app.chat.add_note(f"程序出了点问题：{val}")

    root.report_callback_exception = report
    log.info("界面已启动")
    root.mainloop()
    return 0


def selftest() -> int:
    print("== 工具数量 ==", len(SCHEMA))
    cfg = Config()
    kb = KB(cfg)
    pkb = KB(cfg, "personal")
    st = kb.stats()
    pst = pkb.stats()
    print("== 配置 ==", cfg.path, "has_llm=", cfg.has_llm, "| kb root=", kb.root)
    print("== 个人资料库 ==", (f"已配置 root={pkb.root} | files={pst.get('files', 0)} docs={pst.get('docs_indexed', 0)}"
                            if pkb.available else "未配置（设置 → 资料库 → 个人资料文件夹）"))
    print("== 技能 ==", len(skills.scan()), "个 |", skills.summary_text().splitlines()[0])
    from . import updater
    _us = updater.settings(cfg)
    print("== 版本 ==", updater.state_text(), "| 启动检查", "开" if _us["enabled"] else "关",
          "| 自动更新", "开" if _us["auto"] else "关", "| 仓库", _us["repo"])
    from . import wechat
    _ws = wechat.diagnose(cfg)
    print("== 微信 ==", wechat.state_label(_ws.get("state")), "|", _ws.get("detail"),
          "| 监听", "开" if cfg.get("wechat.enabled", True) else "关",
          "| 唤醒词", "、".join(wechat.wake_words(cfg)))
    from . import scheduler
    print("== 定时任务 ==", len(scheduler.load()), "个 |", scheduler.list_text().splitlines()[0])
    print("== 资料库 ==", {k: st.get(k) for k in ("files", "docs_indexed", "chunks", "size_gb")})
    for q in ("2026年精品课获奖情况", "信息部职责分工", "正版化采购"):
        hits = kb.search(q, top_k=3)
        print(f"  搜 {q!r} -> {[h['name'][:28] for h in hits]}")
    desk = WorkDesk(cfg, kb)
    print("== 台账 ==", len(desk.ledger()), "条 | 待办", len([e for e in desk.todos() if not e.get("done")]), "项")
    print("== 简报 ==")
    print(desk.work_brief()[:400])
    # 离线模式（强制去掉 key）走一遍本地路由
    tools = Tools(cfg, catalog=[], kb=kb, pkb=pkb, desk=desk)
    off = Config(cfg.path)
    off.set("llm.api_key", "")
    brain = Brain(off, tools, kb=kb, desk=desk, pkb=pkb)
    for text in ("你好", "2025年精品课获奖情况怎么样", "今日工作简报", "我的待办", "信息部职责分工"):
        out = brain.reply(text)
        print(f"\n[你] {text}\n[数字员工] {out[:180]}")
    print("\nSELFTEST OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
