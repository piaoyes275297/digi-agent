"""工具层：桌面操作 + 日常办公工具。

所有工具返回给大模型看的中文结果字符串；会产出文件的工具把成品登记到
self.outputs，界面在回复后弹出文件卡片。
"""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from . import appscan, docgen, skills, winapi
from .config import DEFAULT_KB_ROOT, DEFAULT_ORG
from .logs import data_dir
from .worktools import WorkDesk

log = logging.getLogger("tools")

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DANGEROUS = re.compile(
    r"(rm\s+-rf|del\s+/[sq]|format\s+[a-z]:|rd\s+/s|rmdir\s+/s|"
    r"remove-item.*-recurse|clear-disk|diskpart|"
    r"shutdown|restart-computer|stop-computer|"
    r"reg\s+delete|remove-itemproperty|"
    r"takeown|icacls.*/reset|"
    r"net\s+user.*/delete|vssadmin\s+delete)",
    re.I,
)

MEMORY_FILE = data_dir() / "memory.json"
SHOT_DIR = data_dir() / "screenshots"


def _expand(path: str) -> str:
    p = os.path.expandvars(os.path.expanduser((path or "").strip().strip('"')))
    return p


def _ps(script: str, timeout: int = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
             "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + script],
            capture_output=True, timeout=timeout, creationflags=_NO_WINDOW,
        )
        out = p.stdout.decode("utf-8", "replace").strip()
        err = p.stderr.decode("utf-8", "replace").strip()
        return p.returncode, (out or err)
    except subprocess.TimeoutExpired:
        return -1, "命令超时了"
    except Exception as e:  # noqa: BLE001
        return -2, str(e)


def _fn(name: str, desc: str, props: dict, required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required or []},
        },
    }


SCHEMA: list[dict] = [
    # ---------------- 工作工具 ----------------
    _fn("search_archive", "在资料库中检索正文，返回相关段落与文件。写材料、查数据、找依据前先用它。"
        "lib='work'（默认）查工作资料库（Z:\\信息部工作，单位/集体资料）；lib='personal' 查个人资料库（个人简历、个人总结、个人荣誉、职称材料等个人材料，只用于写个人简介、个人总结、述职等个人材料）。两库严格分开：写单位材料绝不查个人库。",
        {"query": {"type": "string", "description": "检索关键词，如「2026年精品课获奖」「正版化采购数量」"},
         "lib": {"type": "string", "enum": ["work", "personal"],
                 "description": "查哪个资料库：work=工作资料库（默认，单位/集体资料）；personal=个人资料库（仅个人材料）"},
         "year": {"type": "string", "description": "限定年份，如 2026，可空"},
         "top_k": {"type": "integer", "description": "返回条数，默认 6"}}, ["query"]),
    _fn("ask_archive", "向资料库提问，返回带出处的要点摘要（本地检索）。适合快速查事实。lib 默认 work=工作资料库；lib='personal'=个人资料库。",
        {"question": {"type": "string", "description": "问题，如「2025年精品课拿了多少省级奖」"},
         "lib": {"type": "string", "enum": ["work", "personal"],
                 "description": "work=工作资料库（默认）；personal=个人资料库"}}, ["question"]),
    _fn("read_document", "读取资料库中某份文档的正文内容，path 可以是资料库相对路径或绝对路径（工作资料库、个人资料库均可）。",
        {"path": {"type": "string", "description": "文档相对路径（如 2026信息部工作/xxx.docx；个人资料库则填其相对路径）或绝对路径"}}, ["path"]),
    _fn("list_archive_files", "按文件名/路径查找资料库里的任意文件（含表格、照片、压缩包）。lib 默认 work=工作资料库；lib='personal'=个人资料库。",
        {"keyword": {"type": "string", "description": "文件名关键词"},
         "lib": {"type": "string", "enum": ["work", "personal"],
                 "description": "work=工作资料库（默认）；personal=个人资料库"},
         "year": {"type": "string", "description": "限定年份，可空"},
         "limit": {"type": "integer", "description": "最多返回条数，默认 20"}}, ["keyword"]),
    _fn("archive_stats", "查看资料库概况：工作资料库与个人资料库各自的文件总数、已解析文档数、按年份分布、最近入库文件。", {}),
    _fn("write_material", "按公文模板起草一份材料初稿并导出 Word。kind 可选：通知、方案、工作计划、工作总结、汇报材料、讲话稿、新闻稿。适合需要快速成稿；若要精雕细琢，请自己写好全文后调用 export_document。",
        {"kind": {"type": "string", "description": "通知/方案/工作计划/工作总结/汇报材料/讲话稿/新闻稿；写个人材料用：个人总结/个人简介/述职报告（只依据个人资料库，绝不把单位集体成绩写成个人成绩）"},
         "topic": {"type": "string", "description": "主题，如「2026年国家智慧教育平台教师数字素养提升实践活动」"},
         "points": {"type": "string", "description": "补充要点，可空；多条用换行分隔"}}, ["kind", "topic"]),
    _fn("export_document", "把成稿导出为规范公文排版的 Word（.docx），保存到产出目录并展示给用户。适合在你自己撰写完整正文后调用。",
        {"title": {"type": "string", "description": "公文标题"},
         "content": {"type": "string", "description": "正文全文（可含 一、/（一）/1. 等层级；无需写落款单位与日期）"},
         "with_sign": {"type": "boolean", "description": "是否自动加落款单位和日期，默认 true"},
         "doc_type": {"type": "string", "description": "类型标签，如 通知/方案/总结，用于文件名"}}, ["title", "content"]),
    _fn("add_ledger", "往工作台账（流水账）里记一条工作。",
        {"content": {"type": "string", "description": "工作内容"}, "date": {"type": "string", "description": "日期 YYYY-MM-DD 或 今天/昨天，可空默认今天"},
         "category": {"type": "string", "description": "类别：培训/听课指导/科创竞赛/平台应用/会议/材料/其他"}, "owner": {"type": "string", "description": "负责人，可空"}}, ["content"]),
    _fn("list_ledger", "查询工作台账记录。",
        {"year": {"type": "string", "description": "年份，可空"}, "month": {"type": "string", "description": "月份 1-12，可空"},
         "keyword": {"type": "string", "description": "关键词，可空"}}),
    _fn("export_ledger", "把工作台账导出成 Word 表格《工作流水账》。",
        {"year": {"type": "string", "description": "年份，默认今年"}, "month": {"type": "string", "description": "月份，可空表示全年"}}),
    _fn("list_emails", "查看工作邮箱的邮件列表（用设置页里保存的工作邮箱 + 授权码自动连接 IMAP，无需再问授权码）。"
                       "查有没有新邮件、看收件箱、找某人来信、查已发送都用它。返回时间、发件人、主题、UID、是否未读。",
        {"folder": {"type": "string", "description": "文件夹：收件箱（默认）/已发送/草稿箱/垃圾箱/已删除"},
         "limit": {"type": "integer", "description": "最多返回几封，默认 10，最大 50"},
         "unread_only": {"type": "boolean", "description": "只看未读，默认 false"},
         "keyword": {"type": "string", "description": "按发件人/主题关键词过滤，可空"}}),
    _fn("read_email", "读取某一封邮件的正文和附件清单。uid 取自上一步 list_emails 的结果；"
                      "save_attachments=true 时把附件存到产出目录并展示。",
        {"uid": {"type": "string", "description": "邮件 UID（list_emails 返回的 UID）"},
         "folder": {"type": "string", "description": "文件夹，默认 收件箱"},
         "save_attachments": {"type": "boolean", "description": "是否保存附件到产出目录，默认 false"}}, ["uid"]),
    _fn("send_email", "用设置页里的工作邮箱发邮件（SMTP，发送前会弹确认）。正文为纯文本，附件传本机文件路径（多个用分号隔开）。"
                      "发之前先把收件人、主题、正文、附件跟用户核对清楚。",
        {"to": {"type": "string", "description": "收件人邮箱，多个用分号或逗号隔开"},
         "subject": {"type": "string", "description": "邮件主题"},
         "body": {"type": "string", "description": "邮件正文（纯文本）"},
         "cc": {"type": "string", "description": "抄送邮箱，可空"},
         "attachments": {"type": "string", "description": "附件路径，多个用分号隔开，可空"}}, ["to", "subject", "body"]),
    _fn("add_todo", "添加一条工作待办，可带截止时间（支持 明天/周五/12月30日/2026-12-31）。",
        {"text": {"type": "string", "description": "待办事项"}, "due": {"type": "string", "description": "截止时间，可空"},
         "priority": {"type": "string", "description": "普通/重要/紧急，可空"}}, ["text"]),
    _fn("list_todos", "查看待办清单。", {"include_done": {"type": "boolean", "description": "是否包含已完成，默认 false"}}),
    _fn("complete_todo", "把某条待办标记为完成（传编号或关键词）。",
        {"ident": {"type": "string", "description": "待办编号（如 3）或关键词"}}, ["ident"]),
    _fn("work_brief", "生成今日工作简报：待办、台账、年度重点工作参考、资料库状态。", {}),
    # ---------------- 技能（Skills） ----------------
    _fn("list_skills", "查看已安装的技能（Skills）清单：名称、说明、启用状态。用户问「有哪些技能 / 装了哪些技能」时用。", {}),
    _fn("read_skill", "读取某个技能的完整操作步骤（SKILL.md 正文）和配套文件清单。用户的任务命中某个已安装技能时，必须先调用它，再严格按步骤执行。",
        {"name": {"type": "string", "description": "技能 id 或技能名称（先用 list_skills 查看）"}}, ["name"]),
    _fn("read_skill_file", "读取某个技能目录里的配套文件（模板、参考文档、脚本等文本文件）。path 填 read_skill 返回的相对路径。",
        {"name": {"type": "string", "description": "技能 id 或名称"},
         "path": {"type": "string", "description": "技能目录内的相对路径，如 references/模板.md"}}, ["name", "path"]),
    _fn("install_skill", "安装一个技能包（Skills）：source 可以是本地 .zip、包含 SKILL.md 的文件夹路径，或 zip 的下载直链（http/https）。"
                         "zip 里必须有 SKILL.md（开头可用 --- 写 name / description）。同名技能会被更新。用户说「安装技能 xxx」时用。",
        {"source": {"type": "string", "description": "技能包 .zip 路径、技能文件夹路径，或 zip 直链"}}, ["source"]),
    _fn("uninstall_skill", "卸载已安装的技能（删除 data/skills 下的技能副本，会先弹确认）。",
        {"name": {"type": "string", "description": "技能 id 或名称"}}, ["name"]),
    _fn("set_skill_enabled", "启用或停用已安装的技能。停用后不再出现在提示词里，但文件保留，随时可再启用。",
        {"name": {"type": "string", "description": "技能 id 或名称"},
         "enabled": {"type": "boolean", "description": "true 启用，false 停用"}}, ["name", "enabled"]),
    # ---------------- 自动更新 ----------------
    _fn("check_update", "检查公开仓库里有没有新版本（返回当前版本、最新版本、更新说明）。"
                        "有新版本时会自动下载并暂存，重启后生效。用户问「有没有新版本 / 检查更新 / 现在是什么版本」时用。", {}),
    _fn("apply_update", "立即应用已经下载好的新版本并重启程序完成更新。用户说「立即更新 / 重启更新 / 升级到最新版」时用。", {}),
    # ---------------- 微信文件传输助手 ----------------
    _fn("wechat_send", "给电脑端微信的「文件传输助手」发一条消息（用户说发到微信 / 微信文件传输助手 / 给我微信发消息时用）。"
                       "只能发纯文本；会通过界面自动化操作，微信需要已登录。",
        {"text": {"type": "string", "description": "要发送的消息正文（纯文本）"}}, ["text"]),
    _fn("wechat_send_file", "把本地文件（Word / Excel / PPT / PDF / 压缩包等）通过电脑端微信的「文件传输助手」发出去。"
                            "用户在微信里说「把它发给我 / 发到微信 / 发到这个文件传输助手上 / 传给我」，或让你把某个文件发到微信时用："
                            "先用 search_files 等找到文件，再传它的绝对路径。可以一次发多个文件。会通过界面自动化点「发送文件」并发送，微信需已登录。",
        {"paths": {"type": "array", "items": {"type": "string"}, "description": "要发送的文件绝对路径列表"},
         "path": {"type": "string", "description": "单个文件路径（只发一个文件时用）"}},
        []),
    # ---------------- 定时任务 ----------------
    _fn("add_schedule", "创建定时任务：到点自动让数字员工执行 prompt（到点后的指令），并把结果（含生成的结果文件）发到微信文件传输助手"
                        "（deliver=wechat，默认；同时在界面里显示并播报）或只在界面里办（deliver=local）。"
                        "用户说「每天/每个工作日/每周几/每月几号/某月某日 几点 做什么」「定时……」「到点提醒我……」时用。"
                        "一次只建一个任务；用户一句话里说了多件事就分多次调用。",
        {"name": {"type": "string", "description": "任务名称（简短，如 每日工作简报、开会提醒）；可空，会自动从 prompt 里取"},
         "prompt": {"type": "string", "description": "到点要执行的事，写成给数字员工的指令，如「生成今日工作简报」「提醒我开会」"},
         "repeat": {"type": "string", "description": "频率：daily 每天 / weekdays 每个工作日（周一到周五）/ weekly 每周 / monthly 每月 / once 仅一次（指定日期）",
                    "enum": ["daily", "weekdays", "weekly", "monthly", "once"]},
         "time": {"type": "string", "description": "时间，24 小时制 HH:MM，如 08:00、17:30、20:30"},
         "weekday": {"type": "integer", "description": "repeat=weekly 时必填：周几，1=周一、2=周二 … 7=周日"},
         "day": {"type": "integer", "description": "repeat=monthly 时必填：每月几号 1-31"},
         "date": {"type": "string", "description": "repeat=once 时必填：日期 YYYY-MM-DD（如 2026-12-31）"},
         "deliver": {"type": "string", "description": "结果送到哪：wechat 发到微信文件传输助手（默认）/ local 只在界面里显示和播报",
                     "enum": ["wechat", "local"]}},
        ["prompt", "repeat", "time"]),
    _fn("list_schedules", "查看所有定时任务：编号、开关、频率时间、做什么、结果发到哪、下次执行时间、上次执行结果。", {}),
    _fn("remove_schedule", "删除定时任务（传编号或名称/关键词）。",
        {"ident": {"type": "string", "description": "任务编号（如 1 或 #1）或名称/关键词"}}, ["ident"]),
    _fn("set_schedule_enabled", "启用或停用定时任务（传编号或名称/关键词）；停用不删除，随时可再开启。",
        {"ident": {"type": "string", "description": "任务编号（如 1）或名称/关键词"},
         "enabled": {"type": "boolean", "description": "true 启用，false 停用"}}, ["ident", "enabled"]),
    _fn("wechat_status", "查看微信「文件传输助手」唤醒词监听的状态：监听开没开、微信是否登录、当前会话是否打开、最近收到的指令。", {}),
    _fn("summarize_table", "读取 Excel 表格（.xlsx/.xls）并给出概况：工作表、行列数、表头、前几行数据。用于名单、统计表、汇总表分析；扩展名写错的旧版 .xls 也能读。",
        {"path": {"type": "string", "description": "表格路径（绝对路径或资料库相对路径）"}}, ["path"]),
    _fn("edit_table", "填写/修改 Excel 表格的单元格并保存回原文件（自动先备份）。改之前先用 summarize_table 看清行列位置；"
                      "cells 是 {单元格坐标: 新内容} 的对象，例如 {\"C5\": \"正文\", \"D5\": \"…\"}；支持 .xlsx 和旧版 .xls。",
        {"path": {"type": "string", "description": "表格路径（绝对路径或资料库相对路径）"},
         "cells": {"type": "object", "description": "要写入的单元格：键为坐标如 C5，值为文本", "additionalProperties": {"type": "string"}},
         "sheet": {"type": "string", "description": "工作表名或序号（1 起），默认第一个"}}, ["path", "cells"]),
    _fn("search_music", "在线搜索歌曲（网易云音乐曲库），返回歌名、歌手、时长，并标明是[免费]还是[VIP/付费]。"
                        "只是想找歌/看有没有免费版本时用；要直接听歌用 play_music。",
        {"keyword": {"type": "string", "description": "歌名、歌手或风格，如「轻音乐」「周杰伦」「晴天」"},
         "limit": {"type": "integer", "description": "返回条数，默认 8，最多 20"}}, ["keyword"]),
    _fn("play_music", "播放音乐：自动联网搜索免费歌曲并后台播放（只播免费可播的，VIP/付费会自动跳过换成免费版本/翻唱）。"
                      "用户说放首歌、来点音乐、听歌、放某歌手的歌都用它。默认只放一首、播完自动停；"
                      "只有用户明确要求连续播放/循环播放/单曲循环时才传 mode=list/loop/one。不影响说话和干活。",
        {"query": {"type": "string", "description": "歌名/歌手/风格，如「周杰伦」「轻音乐」「治愈钢琴」；留空或「随便」则自动挑轻音乐"},
         "mode": {"type": "string", "description": "播放模式：single 只放一首播完自动停（默认）；list 顺序连播放完这一轮停；loop 循环连播；one 单曲循环。用户没明说就连 single 或留空",
                  "enum": ["single", "list", "loop", "one"]}}),
    _fn("music_control", "控制正在播放的音乐：pause 暂停、resume 继续（播完后再继续会重播这首）、stop 停止、next 下一首、status 看正在放什么；"
                         "single 只放一首、list 顺序连播、loop 循环连播、one 单曲循环（切换当前播放模式）。",
        {"action": {"type": "string", "description": "pause / resume / stop / next / status / single / list / loop / one",
                    "enum": ["pause", "resume", "stop", "next", "status", "single", "list", "loop", "one"]}}, ["action"]),
    # ---------------- 桌面工具 ----------------
    _fn("open_app", "打开电脑上已安装的程序。支持模糊名字，例如「微信」「chrome」「计算器」「剪映」。",
        {"name": {"type": "string", "description": "程序名称"}}, ["name"]),
    _fn("list_installed_apps", "列出这台电脑装了哪些程序，可按关键词过滤。", {"keyword": {"type": "string", "description": "过滤关键词，可空"}}),
    _fn("close_app", "关闭正在运行的窗口/程序（按窗口标题或进程名匹配）。", {"name": {"type": "string", "description": "窗口标题或程序名关键词"}}, ["name"]),
    _fn("list_windows", "列出当前打开着的窗口。", {}),
    _fn("open_path", "用系统默认方式打开文件、文件夹或任意 URI。",
        {"path": {"type": "string", "description": "文件/文件夹路径或 URI"}}, ["path"]),
    _fn("open_url", "在默认浏览器打开网址，或搜索关键词。", {"target": {"type": "string", "description": "网址或要搜索的内容"}}, ["target"]),
    _fn("search_files", "按文件名在用户目录、工作区和资料库中找文件。",
        {"query": {"type": "string", "description": "文件名关键词"}, "root": {"type": "string", "description": "搜索起点，可空"}}, ["query"]),
    _fn("screenshot", "截取整个屏幕并存成图片，然后打开给用户看。", {}),
    _fn("camera_snapshot", "打开电脑摄像头（默认第一个）拍一张照片，保存成图片并在界面弹出图片卡片；默认同时识别画面内容（看图模型），可直接回答「你看到什么 / 摄像头里有什么」。适合用户说「拍张照」「用摄像头看看」「打开摄像头拍一张」「打开摄像头看看你看到什么」等任务；用户只是要拍照发图时可传 analyze=false。",
        {"camera": {"type": "integer", "description": "摄像头编号，默认 0（第一个摄像头）"},
         "width": {"type": "integer", "description": "照片宽度，默认 1280"},
         "height": {"type": "integer", "description": "照片高度，默认 720"},
         "analyze": {"type": "boolean", "description": "是否同时识别画面内容，默认 true；用户问「看到什么 / 看看是什么 / 图里有什么」必须保持 true"}}),
    _fn("describe_image", "识别一张本地图片的内容（摄像头拍的照片、截图、保存的图片都行）：画面里有什么、在做什么、图里有哪些文字。用户问「看看这张图 / 这张照片里是什么 / 帮我认一下 / 图里写了什么字」时用；也可以查看摄像头刚拍的照片。",
        {"path": {"type": "string", "description": "图片文件路径（jpg/png/bmp/webp 等）"},
         "question": {"type": "string", "description": "可选：用户特别想知道什么，如「图里有几个人」「写了什么字」"}}, ["path"]),
    _fn("type_text", "把一段文字输入到当前获得焦点的窗口里。", {"text": {"type": "string", "description": "要输入的文字"}}, ["text"]),
    _fn("press_hotkey", "按一次组合键，例如 ctrl+s、alt+tab、win+d、ctrl+shift+esc。",
        {"keys": {"type": "string", "description": "组合键，用 + 连接"}}, ["keys"]),
    _fn("set_volume", "调整系统音量或静音。",
        {"action": {"type": "string", "enum": ["up", "down", "mute", "level"]}, "level": {"type": "integer", "description": "action=level 时的目标音量 0-100"}}, ["action"]),
    _fn("run_command", "执行一条 PowerShell 命令。仅在其他工具做不到时使用；破坏性命令会被拦下来确认。",
        {"command": {"type": "string", "description": "PowerShell 命令"}, "timeout": {"type": "integer", "description": "超时秒数，默认 60"}}, ["command"]),
    _fn("list_dir", "列出一个目录里的文件和子目录。", {"path": {"type": "string", "description": "目录路径"}}, ["path"]),
    _fn("read_file", "读取文本文件内容（最多 8000 字）。", {"path": {"type": "string", "description": "文件路径"}}, ["path"]),
    _fn("write_file", "写入文本文件（覆盖原内容），父目录会自动创建。资料库原件不可写。",
        {"path": {"type": "string", "description": "文件路径"}, "content": {"type": "string", "description": "要写入的完整内容"}}, ["path", "content"]),
    _fn("delete_path", "删除文件或空文件夹（需要用户确认）。", {"path": {"type": "string", "description": "要删除的路径"}}, ["path"]),
    _fn("get_time", "取得现在的日期、时间和星期。", {}),
    _fn("clipboard", "读或写系统剪贴板。",
        {"action": {"type": "string", "enum": ["get", "set"]}, "text": {"type": "string", "description": "action=set 时要复制的文字"}}, ["action"]),
    _fn("remember", "记住一件关于用户的事（偏好、习惯、常用路径），以后能想起来。",
        {"key": {"type": "string", "description": "简短标签"}, "value": {"type": "string", "description": "内容"}}, ["key", "value"]),
    _fn("recall", "回想之前记住的事；不传 key 就全部列出来。", {"key": {"type": "string", "description": "标签，可空"}}),
    _fn("show_desktop", "显示桌面（最小化所有窗口）。", {}),
    _fn("lock_screen", "锁屏。", {}),
]


class Tools:
    def __init__(self, config, catalog: list[dict] | None = None,
                 confirm: Callable[[str, str], bool] | None = None,
                 kb=None, pkb=None, desk: WorkDesk | None = None):
        self.cfg = config
        self.catalog = catalog or []
        self._confirm = confirm or (lambda t, d: True)
        self.kb = kb
        if pkb is None and config is not None:
            try:
                from .kb import KB as _KB
                pkb = _KB(config, "personal")
            except Exception:  # noqa: BLE001
                pkb = None
        self.pkb = pkb
        self.desk = desk or WorkDesk(config, kb, pkb)
        root_txt = str(kb.root) if kb is not None else str((config.get("kb.root", DEFAULT_KB_ROOT) if config else DEFAULT_KB_ROOT))
        self.schema = copy.deepcopy(SCHEMA)
        for item in self.schema:
            fn = item.get("function", {})
            if isinstance(fn.get("description"), str):
                fn["description"] = fn["description"].replace("Z:\\信息部工作", root_txt)
        self.activity: list[str] = []
        self.outputs: list[dict] = []
        self.wechat_sent_files: list[str] = []   # 本轮已经通过 wechat_send_file 发过微信的文件（自动回发时去重）
        self.restricted = False
        self.restart_requested = False

    # ------------------------------------------------------------ 调度

    def dispatch(self, name: str, args: dict[str, Any]) -> str:
        fn = getattr(self, f"_t_{name}", None)
        if fn is None:
            return f"没有这个工具：{name}"
        try:
            result = fn(**(args or {})) if isinstance(args, dict) else fn()
            note = f"{name}({json.dumps(args or {}, ensure_ascii=False)[:120]})"
            self.activity.append(note)
            log.info("tool %s -> %s", note, str(result)[:200])
            return str(result)
        except TypeError as e:
            return f"参数不对：{e}"
        except Exception as e:  # noqa: BLE001
            log.exception("tool %s failed", name)
            return f"出错了：{e}"

    def pop_outputs(self) -> list[dict]:
        out, self.outputs = self.outputs[:], []
        return out

    def _rel_or_abs(self, path: str) -> Path:
        p = _expand(path)
        cand = Path(p)
        if cand.exists() or cand.is_absolute():
            return cand
        for k in (self.kb, self.pkb):
            if k is None or k.root is None:
                continue
            c2 = Path(k.root) / p
            if c2.exists():
                return c2
        return cand

    def _get_lib(self, lib: str = "work"):
        """按 lib 取资料库：work=工作资料库（默认），personal=个人资料库；两库严格分开。"""
        key = (lib or "work").strip().lower()
        if key in ("personal", "personal_kb", "个人", "个人库", "个人资料库", "mine", "private"):
            return self.pkb
        if key in ("work", "work_kb", "工作", "工作库", "工作资料库", "单位", "archive", "public", "default"):
            return self.kb
        return None

    @staticmethod
    def _lib_unavailable(k) -> str:
        if k is None:
            return "资料库还没接上。"
        if getattr(k, "is_personal", False):
            return ("个人资料库还没配置，或文件夹不存在。请到 设置 → 资料库 → 个人资料文件夹 填上个人资料文件夹"
                    "（放个人简历、个人总结、个人荣誉、职称材料等），保存后会自动建索引。")
        return f"{k.label}文件夹暂时打不开：{k.root}（请检查盘符或网络连接）。"

    def _in_archive(self, p: Path) -> bool:
        for k in (self.kb, self.pkb):
            if k is None or k.root is None:
                continue
            try:
                root = Path(k.root).resolve()
                rp = p.resolve()
                if root in rp.parents or rp == root:
                    return True
            except Exception:
                continue
        return False

    # ------------------------------------------------------------ 工作工具

    def _t_search_archive(self, query: str = "", year: str = "", top_k: int = 6, lib: str = "work") -> str:
        k = self._get_lib(lib)
        if k is None:
            return "没有这个资料库：lib 只能填 work（工作资料库）或 personal（个人资料库）。"
        if k.is_personal and not k.available:
            return self._lib_unavailable(k)
        hits = k.search(query, year=year or None, top_k=int(top_k or 6))
        if not hits:
            files = k.find_files(query, year=year or None, limit=8)
            if files:
                return f"{k.label}没有正文命中，但找到这些相关文件：\n" + "\n".join(
                    f"- {f['rel']}（{f['size'] // 1024}KB）" for f in files)
            return f"{k.label}里没找到和「{query}」相关的内容。"
        lines = [f"在{k.label}（{k.root}）找到 {len(hits)} 段相关内容："]
        for i, h in enumerate(hits, 1):
            lines.append(f"[{i}] {h['name']}｜{h['year']}｜{h['cat']}｜相关性 {h['score']}\n路径：{h['rel']}\n内容：{h['text'][:480]}")
        return "\n\n".join(lines)

    def _t_ask_archive(self, question: str = "", lib: str = "work") -> str:
        k = self._get_lib(lib)
        if k is None:
            return "没有这个资料库：lib 只能填 work（工作资料库）或 personal（个人资料库）。"
        if k.is_personal and not k.available:
            return self._lib_unavailable(k)
        text, _ = k.answer(question)
        return text

    def _locate_doc(self, p: Path):
        for k in (self.kb, self.pkb):
            if k is None or k.root is None:
                continue
            try:
                rel = str(p.resolve().relative_to(Path(k.root).resolve())).replace("\\", "/")
                return k, rel
            except Exception:
                continue
        return None, None

    def _t_read_document(self, path: str = "") -> str:
        p = self._rel_or_abs(path)
        k, rel = self._locate_doc(p)
        if rel is not None and k is not None:
            txt = k.doc_text(rel, max_chars=7000)
            label = k.label
        elif p.exists() and p.is_file():
            from .kb import extract_text
            txt = extract_text(p)[:7000]
            label = ""
        else:
            return f"找不到文档：{path}"
        if not txt:
            return f"《{p.name}》里没抽出正文（可能是扫描件、图片或旧版 doc 格式）。"
        return f"《{p.name}》正文（节选）{('· ' + label) if label else ''}：\n{txt}"

    def _t_list_archive_files(self, keyword: str = "", year: str = "", limit: int = 20, lib: str = "work") -> str:
        k = self._get_lib(lib)
        if k is None:
            return "没有这个资料库：lib 只能填 work（工作资料库）或 personal（个人资料库）。"
        if k.is_personal and not k.available:
            return self._lib_unavailable(k)
        files = k.find_files(keyword, year=year or None, limit=int(limit or 20))
        if not files:
            return f"{k.label}里没有文件名包含「{keyword}」的文件。"
        lines = [f"在{k.label}找到 {len(files)} 个文件："]
        for f in files:
            lines.append(f"- {f['rel']}（{f['year']} · {f['size'] // 1024}KB）")
        return "\n".join(lines)

    def _t_archive_stats(self) -> str:
        if self.kb is None:
            return "资料库还没接上。"
        lines: list[str] = []
        for k in (self.kb, self.pkb):
            if k is None:
                continue
            if k.is_personal and not k.available:
                lines.append("【个人资料库】未配置（设置 → 资料库 → 个人资料文件夹 可填写：个人简历、个人总结、个人荣誉、职称材料等放这里，只在写个人材料时使用）。")
                continue
            st = k.stats()
            years = "、".join(f"{y}年{n}份" for y, n in (st.get("by_year") or {}).items())
            lines.append(f"【{k.label}】根目录：{st.get('root')}")
            lines.append(f"文件总数 {st.get('files')} 份（{st.get('size_gb')} GB），可解析文档 {st.get('docs_total')} 篇，已入库正文 {st.get('docs_indexed')} 篇 / {st.get('chunks')} 个段落。")
            if years:
                lines.append(f"年份分布：{years}")
            recent = k.recent(4)
            if recent:
                lines.append("最近更新的文件：" + "；".join(
                    f"{f['name']}（{datetime.fromtimestamp(f['mtime']):%Y-%m-%d} · {f['cat']}）" for f in recent))
        lines.append("提示：写单位材料只用工作资料库；写个人简介、个人总结、述职报告等个人材料用个人资料库，两库不得混用。")
        return "\n".join(lines)

    def _t_write_material(self, kind: str = "通知", topic: str = "", points: str = "") -> str:
        title, path, body = self.desk.draft(kind, topic, points)
        self.outputs.append({"kind": "docx", "title": title, "path": path, "sub": f"{kind} · Word 初稿"})
        return (f"已起草《{title}》并导出 Word：{path}\n正文：\n{body[:1400]}\n"
                f"（提示：文中【待补充】处需按实际情况填写。）")

    def _t_export_document(self, title: str = "", content: str = "", with_sign: bool = True,
                           doc_type: str = "材料") -> str:
        if not (title or "").strip() or not (content or "").strip():
            return "标题和正文都不能为空。"
        path = docgen.unique_path(doc_type or "材料", title)
        docgen.build_docx(title, content, path, with_sign=bool(with_sign))
        self.outputs.append({"kind": "docx", "title": title, "path": str(path),
                             "sub": f"{doc_type} · 已按公文版式排版"})
        return f"已导出 Word：{path}（{len(content)} 字，{doc_type}）"

    def _t_add_ledger(self, content: str = "", date: str = "", category: str = "日常工作", owner: str = "") -> str:
        return self.desk.add_ledger(content, date, category, owner)

    def _t_list_ledger(self, year: str = "", month: str = "", keyword: str = "") -> str:
        return self.desk.list_ledger(year, month, keyword)

    def _t_export_ledger(self, year: str = "", month: str = "") -> str:
        res = self.desk.export_ledger(year, month)
        if self.desk.outputs:
            self.outputs.extend(self.desk.outputs)
            self.desk.outputs.clear()
        return res

    def _t_add_todo(self, text: str = "", due: str = "", priority: str = "普通") -> str:
        return self.desk.add_todo(text, due, priority)

    def _t_list_todos(self, include_done: bool = False) -> str:
        return self.desk.list_todos(bool(include_done))

    def _t_complete_todo(self, ident: str = "") -> str:
        return self.desk.complete_todo(ident)

    def _t_work_brief(self) -> str:
        return self.desk.work_brief()

    # ------------------------------------------------------------ 邮箱

    def _t_list_emails(self, folder: str = "收件箱", limit: int = 10,
                        unread_only: bool = False, keyword: str = "") -> str:
        from . import mailbox
        try:
            return mailbox.list_messages(self.cfg, folder=folder, limit=limit,
                                         unread_only=bool(unread_only), keyword=keyword or "")
        except mailbox.MailError as e:
            return str(e)

    def _t_read_email(self, uid: str = "", folder: str = "收件箱", save_attachments: bool = False) -> str:
        from . import mailbox
        try:
            text, atts = mailbox.read_message(self.cfg, uid=uid, folder=folder or "收件箱")
        except mailbox.MailError as e:
            return str(e)
        if not (save_attachments and atts):
            return text
        out_dir = data_dir() / "outputs" / "邮件附件" / f"{datetime.now():%Y%m%d-%H%M%S}"
        saved: list[str] = []
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            used: set[str] = set()
            for i, a in enumerate(atts, 1):
                base = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (a.get("name") or f"附件{i}")).strip(" .") or f"附件{i}"
                name, n = base, 1
                while name in used:
                    stem, dot, ext = base.rpartition(".")
                    name = f"{stem}({n}).{ext}" if dot else f"{base}({n})"
                    n += 1
                used.add(name)
                p = out_dir / name
                p.write_bytes(a.get("data") or b"")
                saved.append(str(p))
                self.outputs.append({"kind": "file", "title": name, "path": str(p), "sub": "邮件附件"})
        except Exception as e:  # noqa: BLE001
            return text + f"\n附件保存失败：{e}"
        return text + "\n已保存附件：" + "；".join(saved)

    def _t_send_email(self, to: str = "", subject: str = "", body: str = "",
                      cc: str = "", attachments: str = "") -> str:
        from . import mailbox
        detail = (f"收件人：{to}\n" + (f"抄送：{cc}\n" if (cc or "").strip() else "")
                  + f"主题：{subject}\n" + (f"附件：{attachments}\n" if (attachments or "").strip() else "")
                  + f"正文预览：{(body or '')[:160]}")
        if not self._confirm("确认发送这封邮件？", detail):
            return "已取消，邮件没有发出。"
        try:
            return mailbox.send_message(
                self.cfg, to=to, subject=subject, body=body, cc=cc, attachments=attachments,
                from_name=(self.cfg.get("agent_name", "") or "数字员工") + "·" + (self.cfg.get("work.org", "") or DEFAULT_ORG))
        except mailbox.MailError as e:
            return str(e)

    # ------------------------------------------------------------ 音乐

    def _t_search_music(self, keyword: str = "", limit: int = 8) -> str:
        from . import music
        try:
            return music.search_text(keyword, limit=limit)
        except music.MusicError as e:
            return str(e)

    def _t_play_music(self, query: str = "", mode: str = "") -> str:
        from . import music
        try:
            return music.play_music(query or "", mode=mode or "")
        except music.MusicError as e:
            return str(e)

    def _t_music_control(self, action: str = "status") -> str:
        from . import music
        try:
            return music.music_control(action or "status")
        except music.MusicError as e:
            return str(e)

    # ------------------------------------------------------------ 技能（Skills）

    def _t_list_skills(self) -> str:
        return skills.summary_text()

    def _t_read_skill(self, name: str = "") -> str:
        try:
            return skills.read_skill(name)
        except skills.SkillError as e:
            return str(e)

    def _t_read_skill_file(self, name: str = "", path: str = "") -> str:
        try:
            return skills.read_skill_file(name, path)
        except skills.SkillError as e:
            return str(e)

    def _t_install_skill(self, source: str = "") -> str:
        src = (source or "").strip().strip("「」\"'“”")
        if not src:
            return "要装哪个技能？把技能包 zip 路径、技能文件夹路径或 zip 下载网址发我。"
        if re.match(r"^https?://", src, re.I):
            if not self._confirm("安装技能", f"要从网上下载并安装技能包：\n{src}\n\n"
                               "技能包只会解压到本机 data/skills，不会自动运行；确认安装吗？"):
                return "用户取消了安装。"
        try:
            info = skills.install(src)
        except skills.SkillError as e:
            return f"安装失败：{e}"
        verb = "更新" if info.get("replaced") else "安装"
        return (f"已{verb}技能「{info['name']}」（id: {info['id']}，共 {info['files']} 个文件）。\n"
                f"说明：{info['description'][:160]}\n"
                f"接下来可以用 read_skill('{info['id']}') 查看步骤，然后照它干活。")

    def _t_uninstall_skill(self, name: str = "") -> str:
        s = skills.find(name)
        if s is None:
            return f"没找到技能「{(name or '').strip()}」。"
        if not self._confirm("卸载技能", f"确定删除已安装的技能「{s['name']}」吗？\n{s['path']}"):
            return "用户取消了卸载。"
        try:
            skills.uninstall(s["id"])
        except skills.SkillError as e:
            return f"卸载失败：{e}"
        return f"已卸载技能「{s['name']}」。原始技能包文件没有被删除。"

    def _t_set_skill_enabled(self, name: str = "", enabled: bool = True) -> str:
        try:
            s = skills.set_enabled(name, bool(enabled))
        except skills.SkillError as e:
            return str(e)
        return f"技能「{s['name']}」已{'启用' if s['enabled'] else '停用'}。"

    # ------------------------------------------------------------ 自动更新

    def _t_check_update(self) -> str:
        from . import updater
        res = updater.check_and_prepare(self.cfg, auto=False)
        cur = res.get("current") or updater.VERSION
        if not res.get("ok"):
            return f"检查更新没成功：{res.get('error', '网络不通')}。当前版本 v{cur}。"
        if not res.get("has_update"):
            return f"当前已是最新版本 v{cur}，公开仓库里没有更新的版本。"
        msg = f"发现新版本 v{res.get('latest')}（当前 v{cur}）。"
        notes = (res.get("notes") or "").strip()
        if notes:
            msg += f"\n更新说明：{notes[:300]}"
        if res.get("prepared"):
            msg += "\n新版本已经下载安装好，说「立即更新」我就重启生效；下次启动也会自动换上。"
        else:
            msg += f"\n新版本没下载下来：{res.get('error', '网络原因')}，稍后再试。"
        return msg

    def _t_apply_update(self) -> str:
        from . import updater
        pend = updater.pending_info()
        if pend and updater.is_newer(str(pend.get("version") or ""), updater.VERSION):
            self.restart_requested = True
            return f"新版本 v{pend['version']} 已经准备好了，正在重启更新，稍等一下我就回来。"
        res = updater.check_and_prepare(self.cfg, auto=False)
        cur = res.get("current") or updater.VERSION
        if not res.get("ok"):
            return f"更新没成功：{res.get('error', '检查更新出错')}。当前还是 v{cur}。"
        if not res.get("has_update"):
            return f"当前已是最新版本 v{cur}，不用更新。"
        if not res.get("prepared"):
            return f"新版本 v{res.get('latest')} 下载失败：{res.get('error', '网络原因')}，稍后再试。"
        self.restart_requested = True
        return f"新版本 v{res.get('latest')} 已下载安装好，正在重启更新，稍等一下我就回来。"

    # ------------------------------------------------------------ 微信文件传输助手

    def _t_wechat_send(self, text: str = "") -> str:
        from . import wechat
        text = (text or "").strip()
        if not text:
            return "没给要发的消息内容。"
        return wechat.send_now(self.cfg, text[:4000])

    def _t_wechat_send_file(self, paths=None, path=None) -> str:
        """把文件发到微信文件传输助手（模型可能把 paths 写成字符串、或用 path 传单个文件，都接住）。"""
        from . import wechat
        raw: list[str] = []
        for v in (paths, path):
            if isinstance(v, str):
                raw.append(v)
            elif isinstance(v, (list, tuple)):
                raw.extend(str(x) for x in v)
        files, err = wechat.normalize_files(raw)
        if err:
            return err + "（微信发文件要传存在的文件绝对路径，比如 C:////Users////…////桌面////xxx.docx）"
        out = wechat.send_files_now(self.cfg, files)
        if out.startswith("已发到微信"):
            for p in files:
                if p not in self.wechat_sent_files:
                    self.wechat_sent_files.append(p)
        return out

    def _t_wechat_status(self) -> str:
        from . import wechat
        res = wechat.diagnose(self.cfg)
        on = bool(self.cfg.get("wechat.enabled", True))
        wakes = "、".join(wechat.wake_words(self.cfg))
        lines = [f"微信文件传输助手监听：{'已开启' if on else '已关闭'}（唤醒词：{wakes}）",
                 f"当前状态：{wechat.state_label(res.get('state'))}——{res.get('detail', '')}"]
        watcher = getattr(self, "wechat_watcher", None)
        if watcher is not None:
            try:
                lines.append(f"后台线程：{watcher.status_line()}")
                if watcher.last_command:
                    lines.append(f"最近一条微信指令：{watcher.last_command[:60]}（累计 {watcher.seen_commands} 条）")
                ls = watcher.last_send
                if ls:
                    lines.append(f"最近一次回发：{'成功' if ls.get('ok') else '失败'}（{ls.get('detail', '')}）")
            except Exception:
                pass
        return "\n".join(lines)

    # ---------------- 定时任务 ----------------

    def _t_add_schedule(self, prompt: str = "", repeat: str = "daily", time: str = "08:00",
                        name: str = "", weekday=None, day=None, date: str = "",
                        deliver: str = "wechat") -> str:
        from . import scheduler
        ok, msg, task = scheduler.add_task(name=name, prompt=prompt, repeat=repeat, time=time,
                                           weekday=weekday, day=day, date=date, deliver=deliver)
        if not ok or task is None:
            return msg
        nr = scheduler.next_run(task)
        when = f"，下次 {nr:%Y-%m-%d %H:%M}" if nr else ""
        to = "办完把文字结果和结果文件发到微信文件传输助手" if task.get("deliver") == "wechat" else "只在界面里显示并播报"
        return (f"已创建定时任务 #{task['id']}「{task['name']}」：{scheduler.describe(task)}，{to}{when}。"
                "到点程序会自动执行，不用再设闹钟。")

    def _t_list_schedules(self) -> str:
        from . import scheduler
        return scheduler.list_text()

    def _t_remove_schedule(self, ident: str = "") -> str:
        from . import scheduler
        _ok, msg = scheduler.remove_task(ident)
        return msg

    def _t_set_schedule_enabled(self, ident: str = "", enabled: bool = True) -> str:
        from . import scheduler
        _ok, msg = scheduler.set_enabled(ident, bool(enabled))
        return msg

    def set_wechat_watch(self, enabled: bool) -> str:
        """开关微信监听（离线口令 / 设置页共用）：写配置并唤醒监听线程立即生效。"""
        self.cfg.set("wechat.enabled", bool(enabled))
        try:
            self.cfg.save()
        except Exception:
            pass
        watcher = getattr(self, "wechat_watcher", None)
        if watcher is not None:
            try:
                watcher.poke()
            except Exception:
                pass
        if enabled:
            return "微信文件传输助手监听已开启。手机给「文件传输助手」发「唤醒词 + 指令」，我就办，办完把结果发回微信。"
        return "微信文件传输助手监听已关闭，不再响应微信里的唤醒词指令。"

    # ------------------------------------------------------------ 表格读写

    @staticmethod
    def _table_kind(p: Path) -> str:
        """按文件头判真实格式：zip→xlsx；OLE(D0CF11E0)→旧版 xls（哪怕扩展名写成了 .xlsx）。"""
        try:
            with open(p, "rb") as f:
                head = f.read(8)
            if head[:4] == b"PK\x03\x04":
                return "xlsx"
            if head[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
                return "xls"
        except Exception:
            pass
        return "xlsx" if p.suffix.lower() in (".xlsx", ".xlsm") else "xls"

    @staticmethod
    def _mismatch_note(p: Path, kind: str) -> str:
        ext = p.suffix.lower()
        if kind == "xls" and ext in (".xlsx", ".xlsm"):
            return f"（注意：扩展名是 {ext}，实际是旧版 .xls 格式，已按 xls 处理）"
        if kind == "xlsx" and ext == ".xls":
            return "（注意：扩展名是 .xls，实际是 .xlsx 格式，已按 xlsx 处理）"
        return ""

    @staticmethod
    def _pick_xlsx_sheet(wb, sheet: str):
        sheets = wb.worksheets
        if not sheets:
            return None
        s = str(sheet or "").strip()
        if not s:
            return wb.active or sheets[0]
        if s.isdigit():
            i = int(s)
            if 1 <= i <= len(sheets):
                return sheets[i - 1]
            if i == 0:
                return sheets[0]
            return None
        for ws in sheets:
            if ws.title == s:
                return ws
        for ws in sheets:
            if s in ws.title:
                return ws
        return None

    @staticmethod
    def _pick_xls_sheet(rb, sheet: str):
        names = rb.sheet_names()
        if not names:
            return None
        s = str(sheet or "").strip()
        if not s:
            return rb.sheet_by_index(0)
        if s.isdigit():
            i = int(s)
            if 1 <= i <= len(names):
                return rb.sheet_by_index(i - 1)
            if i == 0:
                return rb.sheet_by_index(0)
            return None
        for n in names:
            if n == s:
                return rb.sheet_by_name(n)
        for n in names:
            if s in n:
                return rb.sheet_by_name(n)
        return None

    def _t_summarize_table(self, path: str = "") -> str:
        p = self._rel_or_abs(path)
        if not p.exists():
            return f"找不到表格：{path}"
        kind = self._table_kind(p)
        note = self._mismatch_note(p, kind)
        tip = "要填写/修改：直接调用 edit_table(path=…, cells={\"C5\": \"内容\", …})，会写回原文件并自动备份。"
        try:
            if kind == "xlsx":
                import openpyxl  # type: ignore
                wb = openpyxl.load_workbook(str(p), read_only=True, data_only=True)
                lines = [f"《{p.name}》共 {len(wb.sheetnames)} 个工作表{note}："]
                for ws in wb.worksheets[:4]:
                    rows = []
                    for i, row in enumerate(ws.iter_rows(values_only=True)):
                        if i >= 12:
                            break
                        cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
                        if cells:
                            rows.append(" | ".join(cells)[:180])
                    lines.append(f"【{ws.title}】约 {ws.max_row or '?'} 行 × {ws.max_column or '?'} 列")
                    lines.extend("  " + r for r in rows[:8])
                wb.close()
                lines.append(tip)
                return "\n".join(lines)
            import xlrd  # type: ignore
            book = xlrd.open_workbook(str(p))
            lines = [f"《{p.name}》共 {book.nsheets} 个工作表{note}："]
            for sh in book.sheets()[:4]:
                lines.append(f"【{sh.name}】{sh.nrows} 行 × {sh.ncols} 列")
                for r in range(min(sh.nrows, 12)):
                    cells = [re.sub(r"\s*\n\s*", " / ", str(c).strip()) for c in sh.row_values(r) if str(c).strip()]
                    if cells:
                        lines.append("  " + " | ".join(cells)[:180])
            lines.append(tip)
            return "\n".join(lines)
        except Exception as e:  # noqa: BLE001
            return f"读表格失败：{e}"

    @staticmethod
    def _a1_to_rc(kk: str) -> tuple[int, int]:
        m = re.fullmatch(r"([A-Z]{1,3})([1-9]\d*)", kk)
        col = 0
        for ch in m.group(1):
            col = col * 26 + (ord(ch) - 64)
        return int(m.group(2)) - 1, col - 1

    def _t_edit_table(self, path: str = "", cells: dict | None = None, sheet: str = "") -> str:
        if not isinstance(cells, dict) or not cells:
            return "没收到要写入的单元格：cells 要是 {\"C5\": \"内容\", \"D5\": \"内容\"} 这样的对象。"
        p = self._rel_or_abs(path)
        if not p.exists():
            return f"找不到表格：{path}"
        if self._in_archive(p):
            return "资料库原件是只读的，不能改；要改请先复制到资料库外面。"
        norm: dict[str, str] = {}
        for k, v in cells.items():
            kk = re.sub(r"[^A-Za-z0-9]", "", str(k)).upper()
            if not re.fullmatch(r"[A-Z]{1,3}[1-9]\d{0,6}", kk):
                return f"单元格坐标不对：{k}（应形如 C5、D6，列字母+行号）。"
            norm[kk] = "" if v is None else str(v)
        kind = self._table_kind(p)
        note = self._mismatch_note(p, kind)
        backup_dir = data_dir() / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        bak = backup_dir / f"{p.stem}.{datetime.now().strftime('%Y%m%d_%H%M%S')}{p.suffix}"
        try:
            shutil.copy2(p, bak)
        except Exception as e:  # noqa: BLE001
            return f"备份原文件失败，为安全起见没动手：{e}"
        try:
            if kind == "xlsx":
                import openpyxl  # type: ignore
                wb = openpyxl.load_workbook(str(p))
                ws = self._pick_xlsx_sheet(wb, sheet)
                if ws is None:
                    return f"没找到工作表「{sheet}」，现有：{'、'.join(wb.sheetnames)}"
                for kk, val in norm.items():
                    ws[kk] = val
                    if "\n" in val:
                        ws[kk].alignment = openpyxl.styles.Alignment(
                            wrap_text=True, vertical="top",
                            horizontal=ws[kk].alignment.horizontal)
                wb.save(str(p))
                sheet_used = ws.title
            else:
                sheet_used = self._edit_legacy_xls(p, norm, sheet)
                if not sheet_used:
                    return f"没找到工作表「{sheet}」。"
        except PermissionError:
            return (f"写不进去：{p.name} 正被 WPS/Excel 打开占用，请先把文件关掉再让我写。"
                    f"原文件没动，备份在 {bak}。")
        except Exception as e:  # noqa: BLE001
            return f"写入失败：{e}（原文件没动，备份在 {bak}）"
        got = self._read_cells(p, kind, list(norm.keys()), sheet_used)
        ok = [f"{kk}=「{str(got.get(kk, ''))[:40]}」" for kk in norm]
        self.outputs.append({"kind": "xlsx", "title": p.name, "path": str(p),
                             "sub": f"已写入 {len(norm)} 个单元格 · 表格"})
        return (f"已写入 {len(norm)} 个单元格到《{p.name}》的【{sheet_used}】工作表{note}：\n  "
                + "；".join(ok) + f"\n原文件已备份：{bak}（已回读校验）")

    def _edit_legacy_xls(self, p: Path, norm: dict[str, str], sheet: str) -> str:
        """改旧版 .xls：XLRDReader + XLWTWriter 整本复制（保留字体/边框/列宽/行高/合并），
        再用该单元格原本的 XFStyle 对象写回，样式不会丢。"""
        import xlrd  # type: ignore
        import xlwt  # type: ignore
        from xlutils.filter import XLRDReader, XLWTWriter, process  # type: ignore

        rb = xlrd.open_workbook(str(p), formatting_info=True)
        rs = self._pick_xls_sheet(rb, sheet)
        if rs is None:
            return ""
        writer = XLWTWriter()
        process(XLRDReader(rb, p.name), writer)
        wb = writer.output[0][1]
        styles = writer.style_list          # 原 XF 序号 -> 新工作簿里的 XFStyle 对象
        ws = wb.get_sheet(rb.sheet_names().index(rs.name))
        fallback = xlwt.XFStyle()
        fallback.alignment.wrap = 1
        fallback.alignment.vert = xlwt.Alignment.VERT_TOP
        for kk, val in norm.items():
            r, c = self._a1_to_rc(kk)
            orig = rs.cell(r, c).xf_index if (r < rs.nrows and c < rs.ncols) else None
            style = styles[orig] if (orig is not None and 0 <= orig < len(styles)) else fallback
            text = str(val)
            ws.write(r, c, text, style)
            # 行高：多行文本且原行高不够时调高，免得打开只看到一两行
            if "\n" in text or len(text) > 30:
                try:
                    per_line = max(16, int(rs.computed_column_width(c) / 10.5))
                    lines = sum(max(1, math.ceil(len(seg) / per_line)) for seg in text.split("\n"))
                    want = min(409, lines * 15 + 6) * 20
                    row = ws.row(r)
                    if (getattr(row, "height", 0) or 0) < want:
                        row.height = want
                        row.height_mismatch = True
                except Exception:
                    pass
        tmp = p.with_name(p.name + ".tmp_xls")
        wb.save(str(tmp))
        tmp.replace(p)
        return rs.name

    def _read_cells(self, p: Path, kind: str, keys: list[str], sheet: str) -> dict[str, str]:
        out: dict[str, str] = {}
        try:
            if kind == "xlsx":
                import openpyxl  # type: ignore
                wb = openpyxl.load_workbook(str(p), data_only=False)
                ws = self._pick_xlsx_sheet(wb, sheet)
                for kk in keys:
                    v = ws[kk].value if ws is not None else None
                    out[kk] = "" if v is None else str(v)
                wb.close()
            else:
                import xlrd  # type: ignore
                rb = xlrd.open_workbook(str(p))
                rs = self._pick_xls_sheet(rb, sheet)
                for kk in keys:
                    if rs is None:
                        out[kk] = ""
                        continue
                    r, c = self._a1_to_rc(kk)
                    out[kk] = str(rs.cell_value(r, c)) if (r < rs.nrows and c < rs.ncols) else ""
        except Exception:
            pass
        return out

    # ------------------------------------------------------------ 桌面：程序

    def _t_open_app(self, name: str = "") -> str:
        if self.restricted:
            return "我现在跑在受限权限里，开程序起不来，先在桌面自己点一下吧。"
        ok, msg, entry = appscan.open_app(self.catalog, name)
        return msg

    def _t_list_installed_apps(self, keyword: str = "") -> str:
        if not self.catalog:
            return "程序目录还没建好，等一下再试。"
        if keyword:
            items = appscan.search(self.catalog, keyword, limit=20)
            if not items:
                return f"没找到跟「{keyword}」有关的程序。"
            return "找到这些：" + "、".join(e["name"] for e in items)
        names = [e["name"] for e in self.catalog]
        return f"这台电脑收录了 {len(names)} 个程序，前 60 个是：" + "、".join(names[:60])

    def _t_close_app(self, name: str = "") -> str:
        wins = winapi.list_windows()
        q = name.strip().lower()
        hits = [w for w in wins if q in w["title"].lower() or q in (w.get("exe") or "").lower()]
        if not hits:
            return f"没找到开着的「{name}」窗口。"
        for w in hits:
            winapi.close_window(w["hwnd"])
        return "已经关掉：" + "、".join(w["title"][:24] for w in hits[:5])

    def _t_list_windows(self) -> str:
        wins = winapi.list_windows()
        if not wins:
            return "现在桌面干干净净，什么窗口都没有。"
        uniq, seen = [], set()
        for w in wins:
            t = w["title"].strip()
            if t.lower() in seen:
                continue
            seen.add(t.lower())
            uniq.append(f"{t[:36]}（{w.get('exe') or '?'}）")
        return f"现在开着 {len(uniq)} 个窗口：" + "；".join(uniq[:15])

    # ------------------------------------------------------------ 桌面：打开

    def _t_open_path(self, path: str = "") -> str:
        p = _expand(path)
        if not p:
            return "路径是空的。"
        if self.restricted:
            return f"我现在跑在受限权限里，打不开：{p}"
        before = appscan._snapshot()
        try:
            os.startfile(p)
        except Exception as e:  # noqa: BLE001
            return f"打不开 {p}：{e}"
        if appscan._wait_new_window(before, 3.0) or appscan._title_matches(Path(p).stem, appscan._snapshot()[0]):
            return f"已打开 {p}"
        return f"{Path(p).name} 已经交给系统打开（没等到新窗口，可能被已开着的程序接走了）。"

    def _t_open_url(self, target: str = "") -> str:
        t = (target or "").strip()
        if not t:
            return "要打开什么？"
        if self.restricted:
            return f"我现在跑在受限权限里，浏览器起不来。地址：{t}"
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", t):
            if "." in t and " " not in t:
                t = "https://" + t
            else:
                t = self.cfg.get("behavior.web_search_engine", "https://www.bing.com/search?q={q}").replace("{q}", quote(t))
        before = appscan._snapshot()
        try:
            os.startfile(t)
        except Exception as e:  # noqa: BLE001
            log.info("startfile 失败: %s", e)
        if appscan._wait_new_window(before, 2.0):
            return f"浏览器已打开：{t}"
        for exe in ("chrome.exe", "msedge.exe"):
            path = self._find_exe(exe)
            if not path:
                continue
            try:
                subprocess.Popen([path, t])
            except Exception:
                continue
            if appscan._wait_new_window(before, 2.2):
                return f"浏览器已打开：{t}"
        return f"浏览器没起来（默认浏览器可能没设好）。地址是 {t}"

    def _find_exe(self, exe: str) -> str:
        for e in self.catalog:
            if (e.get("exe") or "").lower() == exe and e.get("kind") == "exe":
                return e["path"]
            if e.get("kind") == "shortcut" and (e.get("exe") or "").lower() == exe:
                t = (e.get("target") or "").strip()
                if t and Path(t).exists():
                    return t
        for base in (r"C:\Program Files", r"C:\Program Files (x86)"):
            for rel in (f"Google\\Chrome\\Application\\{exe}", f"Microsoft\\Edge\\Application\\{exe}"):
                p = Path(base) / rel
                if p.exists():
                    return str(p)
        return ""

    # ------------------------------------------------------------ 桌面：文件

    def _t_search_files(self, query: str = "", root: str = "") -> str:
        q = (query or "").strip()
        if not q:
            return "要找什么文件？"
        found: list[str] = []
        if not root and self.kb is not None:
            for f in self.kb.find_files(q, limit=15):
                found.append(str(self.kb.root / f["rel"]))
        if not root and self.pkb is not None and self.pkb.available:
            for f in self.pkb.find_files(q, limit=10):
                found.append(str(self.pkb.root / f["rel"]))
        roots = [root] if root else [str(Path.home()), "E:\\work"]
        deadline = time.time() + 15
        for r in roots:
            if not Path(r).exists() or len(found) >= 25:
                continue
            try:
                for dirpath, dirnames, filenames in os.walk(r):
                    if time.time() > deadline or len(found) >= 25:
                        break
                    dirnames[:] = [d for d in dirnames if not d.startswith((".", "$", "AppData", "node_modules"))][:50]
                    for f in filenames:
                        if q.lower() in f.lower():
                            found.append(os.path.join(dirpath, f))
                            if len(found) >= 25:
                                break
            except Exception:
                continue
        if not found:
            return f"没找到名字里有「{q}」的文件。"
        return f"找到 {len(found)} 个：\n" + "\n".join(found[:20])

    def _t_list_dir(self, path: str = "") -> str:
        p = Path(_expand(path or "."))
        if not p.exists():
            return f"这个路径不存在：{p}"
        if not p.is_dir():
            return f"{p} 不是文件夹。"
        dirs, files = [], []
        for child in sorted(p.iterdir(), key=lambda x: x.name.lower())[:200]:
            try:
                if child.is_dir():
                    dirs.append(f"[夹] {child.name}")
                else:
                    files.append(f"{child.name} ({child.stat().st_size // 1024}KB)")
            except Exception:
                continue
        return f"{p} 里有 {len(dirs)} 个文件夹、{len(files)} 个文件：\n" + "\n".join(dirs[:40] + files[:80])

    def _t_read_file(self, path: str = "") -> str:
        p = Path(_expand(path))
        if not p.exists():
            return f"找不到文件：{p}"
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            return f"读不了：{e}"
        return txt[:8000] + ("\n…（后面还有，先给这么多）" if len(txt) > 8000 else "")

    def _t_write_file(self, path: str = "", content: str = "") -> str:
        p = Path(_expand(path))
        if self._in_archive(p):
            return "资料库原件目录（工作资料库 / 个人资料库）是只读的，不能往里写文件；请写到 data/outputs 或桌面。"
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
            return f"写好了：{p}（{len(content)} 字）"
        except Exception as e:  # noqa: BLE001
            return f"写入失败：{e}"

    def _t_delete_path(self, path: str = "") -> str:
        p = Path(_expand(path))
        if not p.exists():
            return f"这个路径本来就不存在：{p}"
        if self._in_archive(p):
            return "资料库原件受保护，不能删除。"
        if self.cfg.get("behavior.confirm_dangerous", True):
            if not self._confirm("要删掉这个吗？", f"{p}"):
                return "用户取消了删除。"
        try:
            if p.is_dir():
                p.rmdir()
            else:
                p.unlink()
            return f"删掉了：{p}"
        except Exception as e:  # noqa: BLE001
            return f"删不掉：{e}"

    # ------------------------------------------------------------ 桌面：屏幕/输入

    def _t_screenshot(self) -> str:
        SHOT_DIR.mkdir(parents=True, exist_ok=True)
        out = SHOT_DIR / f"shot-{datetime.now():%Y%m%d-%H%M%S}.png"
        script = (
            "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
            "$vs=[System.Windows.Forms.SystemInformation]::VirtualScreen;"
            "$bmp=New-Object System.Drawing.Bitmap $vs.Width,$vs.Height;"
            "$g=[System.Drawing.Graphics]::FromImage($bmp);"
            "$g.CopyFromScreen($vs.Location,[System.Drawing.Point]::Empty,$vs.Size);"
            f"$bmp.Save('{out}',[System.Drawing.Imaging.ImageFormat]::Png);"
            "$bmp.Dispose();$g.Dispose();"
        )
        rc, msg = _ps(script, 40)
        if not out.exists():
            return f"截图失败：{msg}"
        try:
            os.startfile(str(out))
        except Exception:
            pass
        return f"截好了，存在 {out}"

    def _t_camera_snapshot(self, camera: int = 0, width: int = 1280, height: int = 720,
                           analyze: bool = True) -> str:
        from . import camera as camera_mod
        try:
            shot = camera_mod.snapshot(camera=camera, width=width, height=height)
        except camera_mod.CameraError as e:
            return str(e)
        p = Path(shot["path"])
        self.outputs.append({"kind": "camera", "title": p.name, "path": str(p),
                             "sub": f"摄像头抓拍 · {shot['width']}×{shot['height']}"})
        base = (f"用摄像头拍好一张照片：{p}（宽 {shot['width']} × 高 {shot['height']}）。"
                "照片已保存，界面下方会弹出图片卡片，用户点开就能看。")
        if not analyze:
            return (base + " 用户这次没要求识别画面内容。"
                    "如果用户接着问画面里有什么，再调用 describe_image(path=...) 看这张图。")
        try:
            from . import vision as vision_mod
            desc = vision_mod.describe(self.cfg, p)
        except Exception as e:  # noqa: BLE001
            msg = " ".join(str(e).split())
            return (base + f"\n画面识别没成功：{msg}\n"
                    "（请如实告诉用户：照片拍好了、就在下面的图片卡片里，但画面内容这次没认出来，原因如上；绝不编造画面内容。"
                    "如果这轮是微信指令、需要把照片发回文件传输助手，再调用 wechat_send_file 传这个路径。）")
        return (base + "\n画面内容（视觉模型识别）：\n" + desc + "\n"
                "（回答用户时直接依据这段画面内容；看不清的细节别编。"
                "如果这轮是微信指令、需要把照片发回文件传输助手，再调用 wechat_send_file 传这个路径。）")

    def _t_describe_image(self, path: str = "", question: str = "") -> str:
        if not (path or "").strip():
            return "要识别哪张图片？请给出图片文件的路径。"
        p = self._rel_or_abs(path.strip().strip('"'))
        if not p.is_file():
            return f"找不到图片：{p}"
        try:
            from . import vision as vision_mod
            desc = vision_mod.describe(self.cfg, p, question=question or "")
        except Exception as e:  # noqa: BLE001
            return f"图片识别没成功：{' '.join(str(e).split())}"
        return "图片内容（视觉模型识别）：\n" + desc + "\n（依据这段识别结果回答用户，看不清的细节别编。）"

    def _t_type_text(self, text: str = "") -> str:
        if not text:
            return "要打什么字？"
        winapi.type_text(text)
        return f"帮你打进去了：{text[:60]}"

    def _t_press_hotkey(self, keys: str = "") -> str:
        winapi.press_hotkey(keys)
        return f"按了 {keys}"

    def _t_set_volume(self, action: str = "up", level: int | None = None) -> str:
        winapi.volume(level=level if action == "level" else None, action=action)
        if action == "mute":
            return "静音了。"
        if action == "level" and level is not None:
            return f"音量大概调到 {level}% 了。"
        return f"音量{'调大' if action == 'up' else '调小'}了。"

    def _t_run_command(self, command: str = "", timeout: int = 60) -> str:
        if not command.strip():
            return "命令是空的。"
        if DANGEROUS.search(command) and self.cfg.get("behavior.confirm_dangerous", True):
            if not self._confirm("这条命令有点危险，确定要跑吗？", command):
                return "用户拒绝执行这条命令。"
        rc, out = _ps(command, int(timeout))
        body = out if len(out) <= 3000 else out[:3000] + "\n…（后面省略）"
        return f"退出码 {rc}\n{body}" if body else f"跑完了，没有输出（退出码 {rc}）。"

    # ------------------------------------------------------------ 杂项

    def _t_get_time(self) -> str:
        now = datetime.now()
        return f"现在是 {now:%Y-%m-%d %H:%M:%S}，星期{'一二三四五六日'[now.weekday()]}"

    def _t_clipboard(self, action: str = "get", text: str = "") -> str:
        if action == "set":
            ok = winapi.clipboard_set(text)
            return "复制好了。" if ok else "剪贴板被别的程序占着，没写进去。"
        content = winapi.clipboard_get()
        return f"剪贴板内容是：{content[:1500]}" if content else "剪贴板是空的。"

    def _t_remember(self, key: str = "", value: str = "") -> str:
        mem = self._load_mem()
        mem[key.strip()] = value
        MEMORY_FILE.write_text(json.dumps(mem, ensure_ascii=False, indent=2), encoding="utf-8")
        return f"记住了：{key} = {value}"

    def _t_recall(self, key: str = "") -> str:
        mem = self._load_mem()
        if key:
            return f"{key}：{mem.get(key, '（没记过这个）')}"
        if not mem:
            return "我还没记你什么事呢。"
        return "我记得：" + "；".join(f"{k}={v}" for k, v in mem.items())

    def _t_show_desktop(self) -> str:
        winapi.show_desktop()
        return "桌面清干净了。"

    def _t_lock_screen(self) -> str:
        winapi.lock_screen()
        return "锁屏了。"

    def _load_mem(self) -> dict:
        try:
            return json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def sync_memory_from_config(self) -> None:
        """把设置页里的工作单位 / 工作邮箱 / 授权码同步进 memory.json（recall 可查）。"""
        if self.cfg is None:
            return
        mem = self._load_mem()
        org = (self.cfg.get("work.org", "") or "").strip()
        email = (self.cfg.get("work.email", "") or "").strip()
        code = (self.cfg.get("work.email_auth_code", "") or "").strip()
        for key, val in (("工作单位", org), ("工作邮箱", email), ("工作邮箱授权码", code)):
            if val:
                mem[key] = val
            else:
                mem.pop(key, None)
        MEMORY_FILE.write_text(json.dumps(mem, ensure_ascii=False, indent=2), encoding="utf-8")

    def memory_text(self) -> str:
        mem = self._load_mem()
        if not mem:
            return ""
        # 授权码/密码这类敏感项不注入提示词，需要时用 recall 工具取
        safe = [(k, v) for k, v in mem.items()
                if not any(x in k.lower() for x in ("授权码", "密码", "password", "token", "secret"))]
        return "；".join(f"{k}={v}" for k, v in safe[:20])
