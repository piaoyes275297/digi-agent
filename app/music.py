"""音乐：联网搜索网易云音乐免费曲库，下载缓存后用 Windows MCI 后台播放。

只播免费可播的歌曲（fee = 0 免费 / 8 免费低品质），VIP、付费专辑不碰；
搜出来原版要 VIP 时，会自动换成搜到的免费版本/翻唱，并如实报出歌名和歌手。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import logging
import os
import queue
import random
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

from . import winapi
from .logs import data_dir

log = logging.getLogger("music")

CACHE_DIR = data_dir() / "music_cache"
CACHE_MAX_FILES = 40
OUTER = "https://music.163.com/song/media/outer/url?id={sid}.mp3"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Referer": "https://music.163.com/",
    "Cookie": "os=pc; appver=8.10.90",
}
FREE_FEES = (0, 8)
DEFAULT_QUERIES = ["轻音乐", "治愈系纯音乐", "钢琴纯音乐", "安静的轻音乐"]


class MusicError(Exception):
    """带中文说明的音乐错误，可直接回给模型/用户。"""


# ------------------------------------------------------------ 网络搜索

def _short_err(e: Exception, limit: int = 120) -> str:
    s = re.sub(r"\s+", " ", str(e)).strip()
    return s[:limit]


def _get_json(url: str, timeout: float = 12) -> dict:
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(4 * 1024 * 1024)
    except (urllib.error.HTTPError, urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
        raise MusicError(f"联不上音乐搜索服务（网易云音乐）：{_short_err(e)}。请检查网络后再试。") from e
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception as e:
        raise MusicError("音乐搜索服务返回的数据看不懂，可能接口临时变了，稍后再试。") from e
    if not isinstance(data, dict):
        raise MusicError("音乐搜索服务返回格式异常，稍后再试。")
    return data


def _parse_songs(songs: list, limit: int) -> list[dict]:
    out: list[dict] = []
    seen: set[int] = set()
    for s in songs or []:
        if not isinstance(s, dict):
            continue
        try:
            sid = int(s.get("id") or 0)
        except Exception:
            sid = 0
        if not sid or sid in seen:
            continue
        seen.add(sid)
        ar = s.get("ar") or s.get("artists") or []
        artists = " / ".join(
            str(a.get("name") or "").strip() for a in ar
            if isinstance(a, dict) and a.get("name")
        ) or "未知歌手"
        al = s.get("al") or s.get("album") or {}
        album = str(al.get("name") or "").strip() if isinstance(al, dict) else ""
        dur_ms = s.get("dt") or s.get("duration") or 0
        try:
            duration = max(0, int(round(int(dur_ms) / 1000)))
        except Exception:
            duration = 0
        try:
            fee = int(s.get("fee") or 0)
        except Exception:
            fee = 0
        out.append({
            "id": sid,
            "name": str(s.get("name") or "（无标题）").strip(),
            "artists": artists,
            "album": album,
            "duration": duration,
            "fee": fee,
            "free": fee in FREE_FEES,
        })
        if len(out) >= limit:
            break
    return out


def search_songs(keyword: str, limit: int = 10) -> list[dict]:
    """搜索歌曲并标注是否免费（free=True 才能直接播放）。"""
    kw = (keyword or "").strip()
    if not kw:
        raise MusicError("还没说要搜什么歌。给我个歌名、歌手或风格，比如「轻音乐」「周杰伦」。")
    limit = max(1, min(int(limit or 10), 20))
    endpoints = [
        "https://music.163.com/api/cloudsearch/pc?" + urllib.parse.urlencode(
            {"s": kw, "type": 1, "limit": limit, "offset": 0, "total": "true"}),
        "https://music.163.com/api/search/get/web?" + urllib.parse.urlencode(
            {"s": kw, "type": 1, "limit": limit, "offset": 0}),
    ]
    last_err: Exception | None = None
    for url in endpoints:
        try:
            data = _get_json(url)
        except MusicError as e:
            last_err = e
            continue
        result = data.get("result") or {}
        songs = result.get("songs") or []
        if songs:
            return _parse_songs(songs, limit)
    if last_err is not None:
        raise last_err
    return []


def search_text(keyword: str, limit: int = 8) -> str:
    kw = (keyword or "").strip()
    songs = search_songs(kw, limit)
    if not songs:
        return f"没搜到和「{kw}」相关的歌曲。换个歌名、歌手或风格试试。"
    lines = [f"「{kw}」搜到 {len(songs)} 首（[免费] 可以直接放，[VIP/付费] 不能免费播放）："]
    for i, s in enumerate(songs, 1):
        tag = "免费" if s["free"] else "VIP/付费"
        dur = _fmt_dur(s["duration"])
        lines.append(f"{i}. 《{s['name']}》— {s['artists']}（{dur}）[{tag}]")
    lines.append("要听的话直接说「放这首歌」或「放<歌名>」，我会自动挑免费能播的版本。")
    return "\n".join(lines)


# ------------------------------------------------------------ 下载缓存

def _fmt_dur(seconds: int | float) -> str:
    try:
        sec = max(0, int(seconds or 0))
    except Exception:
        return "0:00"
    return f"{sec // 60}:{sec % 60:02d}"


def _prune_cache() -> None:
    try:
        files = sorted(CACHE_DIR.glob("*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[CACHE_MAX_FILES:]:
            try:
                old.unlink()
            except Exception:
                pass
        for old in CACHE_DIR.glob("*.part"):
            try:
                if time.time() - old.stat().st_mtime > 3600:
                    old.unlink()
            except Exception:
                pass
    except Exception:
        pass


def download_song(song: dict) -> Path:
    """把免费歌曲下载到本地缓存；付费/拿不到音频时抛 MusicError。"""
    sid = str(song.get("id"))
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    dest = CACHE_DIR / f"{sid}.mp3"
    try:
        if dest.exists() and dest.stat().st_size > 20_000:
            return dest
    except Exception:
        pass
    url = OUTER.format(sid=sid)
    tmp = CACHE_DIR / f"{sid}.part"
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=25) as r:
            ctype = (r.headers.get("Content-Type") or "").lower()
            if "text/" in ctype or "html" in ctype or "json" in ctype:
                raise MusicError("这首歌要 VIP/付费，拿不到免费音频")
            first = r.read(2048)
            if first.lstrip()[:1] == b"<" or b"<html" in first[:200].lower():
                raise MusicError("这首歌要 VIP/付费，拿不到免费音频")
            total = len(first)
            with open(tmp, "wb") as f:
                f.write(first)
                shutil.copyfileobj(r, f, 256 * 1024)
                total = tmp.stat().st_size
        if total < 20_000:
            raise MusicError("下载到的音频不完整")
        tmp.replace(dest)
        _prune_cache()
        return dest
    except MusicError:
        try:
            tmp.unlink()
        except Exception:
            pass
        raise
    except (urllib.error.HTTPError, urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
        try:
            tmp.unlink()
        except Exception:
            pass
        raise MusicError(f"下载歌曲音频失败：{_short_err(e)}") from e


# ------------------------------------------------------------ MCI 播放

_MCI_SEQ = 0


class MusicPlayer:
    """独立于语音播报的 MCI 播放器（别名 fangfang_music_N，和 TTS 互不干扰）。

    MCI 设备有线程归属：谁 open 的设备只能由同一个线程操作。这里用一个专属后台
    线程执行全部 MCI 命令，其他线程（工具、自动下一首监控、退出清理）都排队调用。
    """

    def __init__(self) -> None:
        self._q: "queue.Queue" = queue.Queue()
        self.alias = ""
        self._open = False
        self.seen_playing = False
        threading.Thread(target=self._loop, daemon=True, name="fangfang-mci").start()

    # ---- 专属线程里实际执行的命令 ----

    @staticmethod
    def _bind() -> None:
        winapi.winmm.mciSendStringW.argtypes = [wt.LPCWSTR, wt.LPWSTR, wt.UINT, wt.HWND]
        winapi.winmm.mciSendStringW.restype = wt.UINT

    def _send(self, cmd: str) -> None:
        self._bind()
        rc = winapi.winmm.mciSendStringW(cmd, None, 0, None)
        if rc:
            buf = ctypes.create_unicode_buffer(260)
            winapi.winmm.mciGetErrorStringW(rc, buf, 260)
            raise OSError(f"MCI {rc}: {buf.value}")

    def _query(self, cmd: str) -> str:
        self._bind()
        buf = ctypes.create_unicode_buffer(128)
        rc = winapi.winmm.mciSendStringW(cmd, buf, 128, None)
        return buf.value.strip() if rc == 0 else ""

    def _close_mci(self) -> None:
        if self._open and self.alias:
            try:
                self._send(f"stop {self.alias}")
            except Exception:
                pass
            try:
                self._send(f"close {self.alias}")
            except Exception:
                pass
        self._open = False
        self.seen_playing = False

    def _loop(self) -> None:
        while True:
            method, args, ev, box = self._q.get()
            try:
                box["result"] = getattr(self, f"_cmd_{method}")(*args)
            except Exception as e:  # noqa: BLE001
                box["error"] = e
            finally:
                ev.set()

    def _call(self, method: str, *args, timeout: float = 20.0):
        ev = threading.Event()
        box: dict = {}
        self._q.put((method, args, ev, box))
        if not ev.wait(timeout):
            raise OSError("音乐播放器响应超时")
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def _cmd_is_open(self) -> bool:
        return self._open

    def _cmd_mode(self) -> str:
        if not self._open or not self.alias:
            return ""
        try:
            return self._query(f"status {self.alias} mode").lower()
        except Exception:
            return ""

    def _cmd_position(self) -> int:
        if not self._open:
            return 0
        try:
            return int(float(self._query(f"status {self.alias} position") or 0) / 1000)
        except Exception:
            return 0

    def _cmd_length(self) -> int:
        if not self._open:
            return 0
        try:
            return int(float(self._query(f"status {self.alias} length") or 0) / 1000)
        except Exception:
            return 0

    def _cmd_stop(self) -> None:
        self._close_mci()

    def _cmd_play_file(self, path: str) -> None:
        global _MCI_SEQ
        self._close_mci()
        _MCI_SEQ += 1
        alias = f"fangfang_music_{_MCI_SEQ}"
        p = os.path.abspath(path)
        try:
            self._send(f'open "{p}" type mpegvideo alias {alias}')
        except OSError as e:
            if "289" not in str(e):
                raise
            # 别名偶尔没收干净：只清理 music 前缀的旧别名，不动 TTS 的别名
            try:
                self._send("close all")
            except Exception:
                pass
            alias = f"fangfang_music_r{_MCI_SEQ}"
            self._send(f'open "{p}" type mpegvideo alias {alias}')
        self.alias = alias
        self._open = True
        self.seen_playing = False
        self._send(f"play {alias}")

    def _cmd_pause(self) -> None:
        if self._open:
            self._send(f"pause {self.alias}")

    def _cmd_resume(self) -> None:
        if self._open:
            self._send(f"resume {self.alias}")

    # ---- 对外接口（任意线程可调） ----

    def is_open(self) -> bool:
        return bool(self._call("is_open"))

    def mode(self) -> str:
        return self._call("mode") or ""

    def position(self) -> int:
        return int(self._call("position") or 0)

    def length(self) -> int:
        return int(self._call("length") or 0)

    def play_file(self, path: str) -> None:
        self._call("play_file", path)

    def pause(self) -> None:
        self._call("pause")

    def resume(self) -> None:
        self._call("resume")

    def stop(self) -> None:
        self._call("stop")

    def close(self) -> None:
        self._call("stop")


# ------------------------------------------------------------ 播放服务（按需连播）

_LOCK = threading.RLock()
_PLAYER: MusicPlayer | None = None
_QUEUE: list[dict] = []
_IDX = -1
_QUERY = ""
_MODE = "single"          # single 只放一首 / list 顺序连播一遍 / loop 循环连播 / one 单曲循环
_CURRENT: dict | None = None
_CURRENT_PATH = ""
_FINISHED = False
_RECENT: deque = deque(maxlen=24)
_MONITOR_STARTED = False

MODE_LABEL = {
    "single": "只放一首，播完自动停",
    "list": "顺序连播，放完这一轮自动停",
    "loop": "循环连播",
    "one": "单曲循环",
}


def _player() -> MusicPlayer:
    global _PLAYER
    if _PLAYER is None:
        _PLAYER = MusicPlayer()
    return _PLAYER


def _ensure_monitor() -> None:
    global _MONITOR_STARTED
    if _MONITOR_STARTED:
        return
    _MONITOR_STARTED = True
    threading.Thread(target=_monitor, daemon=True, name="fangfang-music").start()


def _monitor() -> None:
    """一首结束后按播放模式决定：默认停下；只有明确要求连播/循环才继续。"""
    while True:
        time.sleep(0.8)
        try:
            with _LOCK:
                p = _PLAYER
                if p is None or not _CURRENT or _FINISHED or not p.is_open():
                    continue
                m = p.mode()
                if m == "playing":
                    p.seen_playing = True
                elif m == "stopped" and p.seen_playing:
                    p.seen_playing = False
                    try:
                        _on_finished_locked()
                    except MusicError as e:
                        log.warning("播完后续播失败：%s", e)
                        _finish_locked()
        except Exception as e:  # noqa: BLE001
            log.warning("音乐监控异常：%s", e)


def _clear_current_locked() -> None:
    """彻底清空播放状态（停止/重启用）。"""
    global _CURRENT, _CURRENT_PATH, _QUEUE, _IDX, _QUERY, _MODE, _FINISHED
    _CURRENT = None
    _CURRENT_PATH = ""
    _QUEUE = []
    _IDX = -1
    _QUERY = ""
    _MODE = "single"
    _FINISHED = False


def _finish_locked() -> None:
    """自然播完：关掉 MCI 设备，清空待播队列；保留刚播完的曲目信息供查看/重播。"""
    global _QUEUE, _IDX, _QUERY, _FINISHED
    try:
        _player().stop()
    except Exception:
        pass
    _QUEUE = []
    _IDX = -1
    _QUERY = ""
    _FINISHED = True


def _on_finished_locked() -> None:
    if not _CURRENT:
        return
    if _MODE == "single":
        _finish_locked()
        return
    if _MODE == "one":
        if _CURRENT_PATH and Path(_CURRENT_PATH).exists():
            _player().play_file(_CURRENT_PATH)
            return
        _finish_locked()
        return
    n = len(_QUEUE)
    if not n:
        _finish_locked()
        return
    if _MODE == "list":
        if _IDX + 1 >= n:
            _finish_locked()
            return
        _play_index_locked(_IDX + 1, wrap=False)
    else:  # loop
        _play_index_locked((_IDX + 1) % n, wrap=True)


def _play_index_locked(start: int, wrap: bool) -> str:
    """从 start 开始找第一首放得出来的歌；wrap=False 时不绕回队首。"""
    global _IDX, _CURRENT, _CURRENT_PATH, _FINISHED
    n = len(_QUEUE)
    if not n:
        raise MusicError("播放列表是空的，先说要听什么歌。")
    if wrap:
        order = [(start + k) % n for k in range(n)]
    else:
        order = list(range(start, n))
    last_err = ""
    for i in order:
        song = _QUEUE[i]
        try:
            path = download_song(song)
            _player().play_file(str(path))
        except MusicError as e:
            last_err = str(e)
            continue
        except OSError as e:
            last_err = f"播放器打不开音频：{_short_err(e)}"
            continue
        _IDX = i
        _CURRENT = song
        _CURRENT_PATH = str(path)
        _FINISHED = False
        _RECENT.append(song["id"])
        dur = song.get("duration") or _player().length()
        tag = "免费" if song.get("free") else "可播"
        if _MODE == "single":
            tail = "只放这一首，播完自动停。"
        elif _MODE == "list":
            tail = f"顺序连播第 {i + 1}/{n} 首，放完这一轮停。"
        elif _MODE == "loop":
            tail = f"循环连播第 {i + 1}/{n} 首。"
        else:
            tail = "单曲循环。"
        return f"正在播放：《{song['name']}》— {song['artists']}（{_fmt_dur(dur)}，{tag}）。{tail}"
    raise MusicError(f"这几首都放不了（{last_err or '可能都受版权限制'}）。换首歌试试，比如「放点轻音乐」。")


_MODE_WORDS = [
    (re.compile(r"单曲循环|循环放这一首|一直重复(?:这|一)首"), "one"),
    (re.compile(r"循环播放|循环放|无限循环|重复播放|一直放(?:音乐|歌)?"), "loop"),
    (re.compile(r"连续播放|连播|连续放|顺序播放|整张歌单|整个歌单|放完歌单"), "list"),
    (re.compile(r"只放一首|播完就停|放一首就停"), "single"),
]
_MODE_ALIAS = {"single": "single", "once": "single", "一首": "single",
               "list": "list", "顺序": "list", "连播": "list",
               "loop": "loop", "循环": "loop",
               "one": "one", "单曲循环": "one", "repeat-one": "one"}


def play_music(query: str = "", mode: str = "") -> str:
    """联网搜索并播放免费歌曲。默认只放一首、播完自动停；mode 可为 single/list/loop/one。"""
    global _QUEUE, _IDX, _QUERY, _MODE, _CURRENT, _CURRENT_PATH, _FINISHED
    q = (query or "").strip()
    want = _MODE_ALIAS.get((mode or "").strip().lower(), "")
    if not want:
        for pat, m in _MODE_WORDS:
            if pat.search(q):
                want = m
                q = pat.sub("", q).strip()
                break
    want = want or "single"
    q = q.strip().strip("《》「」\"'“”").strip()
    q = re.sub(r"^(?:帮我|给我)?(?:播放|放|听|来点|来一首|来首)\s*", "", q).strip()
    q = re.sub(r"^的\s*", "", q)
    generic = {"", "音乐", "歌", "歌曲", "点音乐", "来点音乐", "随便", "随便来点", "随便放点",
               "随便放点音乐", "点什么", "什么歌", "好听", "好听的", "音乐吧", "music", "bgm", "BGM"}
    if q in generic or (len(q) == 1 and q in "歌乐曲"):
        q = random.choice(DEFAULT_QUERIES)
    elif q.endswith("的歌") and len(q) > 2:
        q = q[:-2]
    elif q.endswith("歌曲") and len(q) > 2:
        q = q[:-2]

    with _LOCK:
        songs = search_songs(q, limit=12)
        free = [s for s in songs if s.get("free")]
        if not free:
            if songs:
                names = "、".join(f"《{s['name']}》" for s in songs[:3])
                raise MusicError(
                    f"没搜到「{q}」的免费歌曲（搜到的 {names} 都是 VIP/付费，不能免费播放）。"
                    "换首歌、换个歌手或改放纯音乐试试。")
            raise MusicError(f"没搜到「{q}」相关的歌曲。换个关键词试试，比如「轻音乐」「周杰伦」。")

        recent = set(_RECENT)
        ordered = [s for s in free if s["id"] not in recent] + [s for s in free if s["id"] in recent]
        # 停掉上一首再开新队列
        try:
            _player().stop()
        except Exception:
            pass
        _CURRENT = None
        _CURRENT_PATH = ""
        _FINISHED = False
        _QUEUE = ordered
        _IDX = -1
        _QUERY = q
        _MODE = want
        _ensure_monitor()
        try:
            return _play_index_locked(0, wrap=False)
        except MusicError:
            _clear_current_locked()
            raise


def _status_locked() -> str:
    if _FINISHED and _CURRENT:
        return (f"刚播完：《{_CURRENT['name']}》— {_CURRENT['artists']}，已经自动停了。"
                "想再听就说「继续放」，或者说歌名换一首。")
    if not _CURRENT:
        return "现在没在放音乐。要听什么？说「放首歌」「放点轻音乐」或者直接说歌名。"
    p = _player()
    mode = p.mode()
    pos, total = p.position(), p.length()
    info = f"《{_CURRENT['name']}》— {_CURRENT['artists']}"
    if total <= 0:
        total = int(_CURRENT.get("duration") or 0)
    state = {"playing": "正在播放", "paused": "已暂停", "stopped": "已播完"}.get(mode, "当前曲目")
    extra = "" if _MODE == "single" else f"｜{MODE_LABEL.get(_MODE, _MODE)}"
    return f"{state}：{info}（{_fmt_dur(pos)} / {_fmt_dur(total)}）{extra}。"


def music_control(action: str = "status") -> str:
    """pause / resume / stop / next / status；single / list / loop / one 切换播放模式。"""
    global _MODE, _FINISHED
    act = (action or "status").strip().lower()
    alias = {
        "暂停": "pause", "停": "pause", "停一下": "pause",
        "继续": "resume", "继续播放": "resume", "恢复": "resume",
        "停止": "stop", "关掉": "stop", "关了": "stop", "停止播放": "stop",
        "下一首": "next", "换一首": "next", "切歌": "next",
        "状态": "status", "在放什么": "status",
        "单曲循环": "one", "循环播放": "loop", "循环": "loop",
        "连续播放": "list", "顺序播放": "list",
        "只放一首": "single", "播完就停": "single",
    }
    act = alias.get(act, act)
    with _LOCK:
        p = _player()
        if act == "status":
            return _status_locked()
        if act in MODE_LABEL:
            if _CURRENT is None or _FINISHED:
                base = play_music("", mode=act)
                return f"{base}（播放模式：{MODE_LABEL[act]}）"
            _MODE = act
            return f"好，改成{MODE_LABEL[act]}：正在放《{_CURRENT['name']}》。"
        if act == "pause":
            if _FINISHED and _CURRENT:
                return f"《{_CURRENT['name']}》已经播完了，没有在放的音乐。"
            if not _CURRENT or not p.is_open() or p.mode() != "playing":
                return "现在没有正在播放的音乐可暂停。"
            p.pause()
            return f"暂停了：《{_CURRENT['name']}》— {_CURRENT['artists']}。说「继续放」接着听。"
        if act == "resume":
            if _CURRENT and p.is_open() and p.mode() == "paused":
                p.resume()
                return f"继续播放：《{_CURRENT['name']}》— {_CURRENT['artists']}。"
            if _CURRENT and p.is_open() and p.mode() == "playing":
                return f"已经在放着了：《{_CURRENT['name']}》— {_CURRENT['artists']}。"
            if _CURRENT and _CURRENT_PATH and Path(_CURRENT_PATH).exists():
                p.play_file(_CURRENT_PATH)
                _FINISHED = False
                return f"重新播放：《{_CURRENT['name']}》— {_CURRENT['artists']}。（{MODE_LABEL.get(_MODE, '')}）"
            if _CURRENT and _FINISHED:
                return f"《{_CURRENT['name']}》已经播完，音频缓存不在了，换一首吧。"
            return "没有暂停的音乐。想听什么直接说，比如「放首周杰伦的歌」。"
        if act == "stop":
            if _CURRENT is None:
                return "本来就没在放音乐。"
            if _FINISHED:
                return f"《{_CURRENT['name']}》已经播完了，音乐是停着的。"
            p.stop()
            _clear_current_locked()
            return "音乐停了。"
        if act == "next":
            if not _QUEUE:
                if _FINISHED and _CURRENT:
                    return f"《{_CURRENT['name']}》已经播完，没有下一首了。想听什么直接说歌名。"
                return "还没有播放列表。先告诉我放什么歌，比如「放点轻音乐」。"
            return _play_index_locked(_IDX + 1, wrap=True)
        return "音乐指令只认：pause（暂停）、resume（继续）、stop（停止）、next（下一首）、status（状态）、single/list/loop/one（播放模式）。"


def shutdown() -> None:
    with _LOCK:
        try:
            if _PLAYER is not None:
                _PLAYER.stop()
        except Exception:
            pass
        _clear_current_locked()
