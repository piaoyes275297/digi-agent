"""程序目录：扫描这台电脑上「装了什么」，并支持按中文/英文名模糊启动。

来源：
  1. 开始菜单快捷方式（用户 + 全局），用 WScript.Shell 解析真实目标；
  2. Get-StartApps 得到的商店应用（UWP）；
  3. App Paths 注册表里的常见可执行程序；
  4. 内置系统工具（设置、任务管理器…）。

结果缓存到 data/apps.json，冷启动时后台重建。
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import subprocess
import time
import unicodedata
from pathlib import Path

from . import winapi
from .logs import data_dir

log = logging.getLogger("apps")

CACHE = data_dir() / "apps.json"
CACHE_TTL = 6 * 3600

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_PS_SHORTCUTS = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$ErrorActionPreference = "SilentlyContinue"
$shell = New-Object -ComObject WScript.Shell
$dirs = @(
  (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'),
  (Join-Path $env:ProgramData 'Microsoft\Windows\Start Menu\Programs')
)
$items = New-Object System.Collections.ArrayList
foreach ($d in $dirs) {
  if (Test-Path $d) {
    Get-ChildItem -Path $d -Filter *.lnk -Recurse -ErrorAction SilentlyContinue | ForEach-Object {
      try {
        $s = $shell.CreateShortcut($_.FullName)
        [void]$items.Add([pscustomobject]@{
          name = $_.BaseName
          lnk  = $_.FullName
          target = $s.TargetPath
          args = $s.Arguments
        })
      } catch { }
    }
  }
}
$items | ConvertTo-Json -Compress -Depth 4
"""

_PS_UWP = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$apps = Get-StartApps
if ($apps) { $apps | Select-Object Name, AppID | ConvertTo-Json -Compress -Depth 4 }
"""

_PS_APPPATHS = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$out = @()
'SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths',
'SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths' | ForEach-Object {
  $base = $_
  Get-ChildItem "Registry::HKEY_LOCAL_MACHINE\$base" -ErrorAction SilentlyContinue | ForEach-Object {
    $p = (Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue).'(default)'
    if ($p) { $out += [pscustomobject]@{ name = $_.PSChildName; target = $p } }
  }
}
$out | ConvertTo-Json -Compress -Depth 4
"""

BUILTIN: list[dict] = [
    {"name": "记事本", "aliases": ["notepad", "文本编辑器"], "cmd": ["notepad.exe"]},
    {"name": "计算器", "aliases": ["calc", "calculator"], "cmd": ["calc.exe"]},
    {"name": "画图", "aliases": ["mspaint", "paint"], "cmd": ["mspaint.exe"]},
    {"name": "命令提示符", "aliases": ["cmd", "黑框"], "cmd": ["cmd.exe", "/k", "cd /d %USERPROFILE%"]},
    {"name": "PowerShell", "aliases": ["powershell", "终端"], "cmd": ["powershell.exe", "-NoExit"]},
    {"name": "文件资源管理器", "aliases": ["explorer", "我的电脑", "文件夹"], "cmd": ["explorer.exe"]},
    {"name": "任务管理器", "aliases": ["taskmgr", "进程"], "cmd": ["taskmgr.exe"]},
    {"name": "控制面板", "aliases": ["control"], "cmd": ["control.exe"]},
    {"name": "设置", "aliases": ["settings", "系统设置"], "uri": "ms-settings:"},
    {"name": "显示设置", "aliases": ["屏幕", "分辨率"], "uri": "ms-settings:display"},
    {"name": "声音设置", "aliases": ["音量设备", "喇叭"], "uri": "ms-settings:sound"},
    {"name": "蓝牙设置", "aliases": ["蓝芽"], "uri": "ms-settings:bluetooth"},
    {"name": "网络设置", "aliases": ["wifi", "无线"], "uri": "ms-settings:network"},
    {"name": "打印机设置", "aliases": ["打印机"], "uri": "ms-settings:printers"},
    {"name": "截图工具", "aliases": ["snipping", "截屏"], "cmd": ["snippingtool.exe"]},
    {"name": "服务", "aliases": ["services"], "cmd": ["services.msc"]},
    {"name": "设备管理器", "aliases": ["driver", "驱动"], "cmd": ["devmgmt.msc"]},
    {"name": "磁盘管理", "aliases": ["分区"], "cmd": ["diskmgmt.msc"]},
    {"name": "系统信息", "aliases": ["msinfo"], "cmd": ["msinfo32.exe"]},
    {"name": "注册表编辑器", "aliases": ["regedit"], "cmd": ["regedit.exe"]},
    {"name": "Windows 终端", "aliases": ["terminal", "wt"], "cmd": ["wt.exe"]},
]


def _run_ps(script: str, timeout: int = 60) -> str:
    try:
        p = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, timeout=timeout, creationflags=_NO_WINDOW,
        )
        return p.stdout.decode("utf-8", "replace").strip()
    except Exception as e:  # noqa: BLE001
        log.warning("PowerShell 读取失败: %s", e)
        return ""


def _json_list(raw: str) -> list[dict]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    if isinstance(data, dict):
        return [data]
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower()
    return re.sub(r"[\s\-_·・()（）\[\]【】.,，。:：]+", "", s)


# 常用简称 -> 程序名里的片段（都是 _norm 之后的写法）
ALIASES: dict[str, list[str]] = {
    "vscode": ["visualstudiocode"], "code": ["visualstudiocode"], "vs": ["visualstudio"],
    "word": ["winword", "word"], "excel": ["excel"], "ppt": ["powerpoint", "powerpnt"],
    "ps": ["photoshop"], "pr": ["premiere"], "ae": ["aftereffects"], "ai": ["illustrator"],
    "谷歌浏览器": ["chrome"], "浏览器": ["chrome", "edge", "firefox", "browser"],
    "chrome": ["chrome"], "edge": ["msedge"], "火狐": ["firefox"],
    "vx": ["wechat", "微信"], "wx": ["wechat", "微信"], "weixin": ["微信", "wechat"],
    "qq": ["qq"], "钉钉": ["dingtalk"], "飞书": ["feishu", "lark"], "企业微信": ["wxwork"],
    "网易云": ["cloudmusic"], "音乐": ["cloudmusic", "spotify", "music"],
    "视频": ["potplayer", "vlc", "player"], "播放器": ["potplayer", "vlc"],
    "剪映": ["jianying", "capcut"], "pr剪": ["premiere"],
    "tg": ["telegram"], "telegram": ["telegram"], "obs": ["obs"],
    "idea": ["intellij", "idea"], "pycharm": ["pycharm"], "sublime": ["sublime"],
    "cmd": ["命令提示符"], "终端": ["terminal", "powershell", "wt"],
    "相机": ["camera"], "照片": ["photos"], "日历": ["calendar"], "邮件": ["mail", "outlook"],
    "office": ["winword", "excel", "powerpnt"], "wps": ["wps"],
    "steam": ["steam"], "微信": ["微信"], "输入法": ["ime", "sogou"],
}


def _subsequence(q: str, n: str) -> bool:
    it = iter(n)
    return all(ch in it for ch in q)


# 这些名字多半是卸载器、控件、说明书，不是用户想开的那个程序
JUNK_WORDS = ("卸载", "uninstall", "企业应用", "帮助", "readme", "说明", "升级",
              "update", "setup", "安装程序", "unins")



def build_catalog() -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()

    def add(entry: dict) -> None:
        key = _norm(entry["name"])
        if not key or key in seen:
            return
        seen.add(key)
        items.append(entry)

    # 1) 开始菜单快捷方式
    for s in _json_list(_run_ps(_PS_SHORTCUTS, 90)):
        name = (s.get("name") or "").strip()
        lnk = (s.get("lnk") or "").strip()
        if not name or not lnk:
            continue
        target = (s.get("target") or "").strip()
        add({
            "name": name,
            "kind": "shortcut",
            "path": lnk,
            "target": target,
            "exe": os.path.basename(target).lower() if target else "",
            "args": (s.get("args") or "").strip(),
        })

    # 2) 商店应用
    for s in _json_list(_run_ps(_PS_UWP, 60)):
        name = (s.get("Name") or "").strip()
        appid = (s.get("AppID") or "").strip()
        if not name or not appid:
            continue
        add({"name": name, "kind": "uwp", "aumid": appid, "exe": ""})

    # 3) App Paths（补上没建快捷方式的程序）
    for s in _json_list(_run_ps(_PS_APPPATHS, 45)):
        exe_name = (s.get("name") or "").strip()
        target = (s.get("target") or "").strip().strip('"')
        if not exe_name or not target:
            continue
        pretty = os.path.splitext(exe_name)[0]
        add({"name": pretty, "kind": "exe", "path": target, "exe": exe_name.lower()})

    # 4) 内置工具
    for b in BUILTIN:
        add({
            "name": b["name"],
            "kind": "builtin",
            "cmd": b.get("cmd"),
            "uri": b.get("uri"),
            "aliases": list(b.get("aliases", [])),
            "exe": "",
        })

    items.sort(key=lambda x: x["name"])
    return items


def load_catalog(force: bool = False) -> list[dict]:
    if not force and CACHE.exists():
        try:
            data = json.loads(CACHE.read_text(encoding="utf-8"))
            if time.time() - data.get("built_at", 0) < CACHE_TTL and data.get("items"):
                return data["items"]
        except Exception:
            pass
    items = build_catalog()
    try:
        CACHE.write_text(
            json.dumps({"built_at": time.time(), "items": items}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as e:  # noqa: BLE001
        log.warning("写入程序缓存失败: %s", e)
    log.info("程序目录已更新：%d 项", len(items))
    return items


def search(catalog: list[dict], query: str, limit: int = 8) -> list[dict]:
    q = _norm(query)
    if not q:
        return []
    alt = ALIASES.get(q, [])
    scored: list[tuple[float, dict]] = []
    for e in catalog:
        cands = [e["name"], e.get("exe", ""), *_norm_aliases(e)]
        best = 0.0
        for c in cands:
            if not c:
                continue
            nc = _norm(c)
            if not nc:
                continue
            if nc == q:
                s = 1000
            elif nc.startswith(q):
                s = 850 - len(nc) * 0.5
            elif q in nc:
                s = 720 - (len(nc) - len(q))
            else:
                ratio = difflib.SequenceMatcher(None, q, nc).ratio()
                s = ratio * 620
                if len(q) >= 4 and ratio > 0.4 and _subsequence(q, nc):
                    s = max(s, 560)
            # 简称命中（vscode -> visualstudiocode）
            if alt and any(a in nc for a in alt):
                s = max(s, 780)
            best = max(best, s)
        # 卸载程序、企业控件、帮助文档之类，别让它们抢正主的位置
        low = e["name"].lower()
        if any(j in low for j in JUNK_WORDS):
            best -= 300
        if best >= 430:
            scored.append((best, e))
    scored.sort(key=lambda x: -x[0])
    return [e for _, e in scored[:limit]]



def _norm_aliases(e: dict) -> list[str]:
    return [a for a in (e.get("aliases") or [])]


def launch(entry: dict) -> str:
    """启动一项，返回给人看的说明。注意：这里的「没抛异常」不等于「真的开了」。"""
    kind = entry.get("kind")
    if kind == "uwp":
        aumid = entry.get("aumid", "")
        # 形如 {GUID}\mspaint.exe 是 Win32 注册进开始菜单的形式，
        # explorer shell:AppsFolder 对它无效（静默失败），直接起 exe 才靠谱
        if "\\" in aumid:
            os.startfile(aumid.rsplit("\\", 1)[1])
            return f"已打开 {entry['name']}"
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{aumid}"])
        return f"已打开 {entry['name']}"
    if kind == "shortcut":
        os.startfile(entry["path"])
        return f"已打开 {entry['name']}"
    if kind == "exe":
        os.startfile(entry["path"])
        return f"已启动 {entry['name']}"
    if kind == "builtin":
        if entry.get("uri"):
            os.startfile(entry["uri"])
        else:
            cmd = entry.get("cmd") or []
            if not cmd:
                raise RuntimeError("没有可用的启动命令")
            subprocess.Popen(cmd, shell=False)
        return f"已打开 {entry['name']}"
    raise RuntimeError(f"不支持的启动类型：{kind}")


def _snapshot() -> tuple[set[str], set[str]]:
    try:
        wins = {w["title"] for w in winapi.list_windows()}
    except Exception:
        wins = set()
    try:
        procs = winapi.process_names()
    except Exception:
        procs = set()
    return wins, procs


def _wait_new_window(before: tuple[set[str], set[str]], timeout: float = 3.0) -> bool:
    """等一个新窗口或新进程冒出来，判断这次到底有没有真的启动。"""
    bw, bp = before
    end = time.time() + timeout
    while time.time() < end:
        time.sleep(0.25)
        w, p = _snapshot()
        if (w - bw) or (p - bp):
            return True
    return False


def _launch_direct(entry: dict) -> bool:
    """绕过 .lnk，直接起它的目标 exe（有的快捷方式带了奇怪的启动参数）。"""
    target = (entry.get("target") or entry.get("path") or "").strip().strip('"')
    if not target.lower().endswith(".exe"):
        return False
    if not os.path.exists(target):
        return False
    try:
        subprocess.Popen([target], cwd=os.path.dirname(target))
        return True
    except Exception:
        return False


def _title_matches(name: str, titles: set[str]) -> bool:
    """窗口标题里出现程序名，就当它已经开着了（浏览器新标签页不会换标题）。"""
    key = _norm(name)
    if len(key) < 2:
        return False
    return any(key in _norm(t) for t in titles)


def open_app(catalog: list[dict], name: str) -> tuple[bool, str, dict | None]:
    """返回 (是否成功, 说明, 命中项)。会真的验证窗口有没有起来。"""
    hits = search(catalog, name, limit=4)

    if not hits:
        before = _snapshot()
        try:
            os.startfile(name)
        except Exception:
            return False, f"找不到叫「{name}」的程序，要不要先跟我说一遍它的名字？", None
        if _wait_new_window(before, 2.0):
            return True, f"直接用系统打开：{name}", None
        return False, f"系统没认出来「{name}」是什么。", None

    tried: list[str] = []
    before = _snapshot()
    initial = before
    for idx, entry in enumerate(hits):
        ename = entry["name"]
        # 已经开着了就别再起一个
        exe = (entry.get("exe") or "").lower()
        if (exe and exe in before[1]) or _title_matches(ename, before[0]):
            return True, f"{ename} 已经开着了", entry
        try:
            launch(entry)
        except Exception as e:  # noqa: BLE001
            tried.append(f"{ename}（{e}）")
            continue
        if _wait_new_window(before, 3.0 if idx == 0 else 1.8):
            return True, f"已打开 {ename}", entry
        # 快捷方式可能坏在参数上：直接起目标 exe 再试一次
        if entry.get("kind") == "shortcut" and _launch_direct(entry):
            if _wait_new_window(before, 2.0):
                return True, f"已打开 {ename}", entry
        # 新标签页不换窗口标题，但标题里会有程序名
        if _title_matches(ename, _snapshot()[0]):
            return True, f"已打开 {ename}", entry
        tried.append(ename)
        before = _snapshot()
        if idx >= 1:
            break

    # 有的程序启动慢，窗口晚几秒才出来，最后再宽限一次
    if _wait_new_window(initial, 3.0):
        return True, f"{hits[0]['name']} 起来了", hits[0]

    detail = "、".join(tried[:3])
    return False, f"试了 {detail} 都没起来，可能是快捷方式坏了或者被拦了。", None

    detail = "、".join(tried[:3])
    return False, f"试了 {detail} 都没起来，可能是快捷方式坏了或者被拦了。", None
