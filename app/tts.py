"""发声：Edge 神经语音（中文女声）为主，Windows SAPI 兜底。

- 合成结果按文本+参数哈希缓存，重复的话不重复联网；
- 播放走 MCI，随时可被打断（用户插话/new message）；
- 全部在后台线程，不阻塞界面。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import queue
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from . import winapi
from .logs import data_dir

log = logging.getLogger("tts")

CACHE_DIR = data_dir() / "tts_cache"

# 可选音色（设置界面下拉）
EDGE_VOICES: list[tuple[str, str]] = [
    ("zh-CN-XiaoxiaoNeural", "知性女声 · 晓晓（默认，干练清爽）"),
    ("zh-CN-XiaoyiNeural", "元气女声 · 晓伊（活泼伶俐）"),
    ("zh-CN-XiaohanNeural", "沉稳女声 · 晓涵（叙事感）"),
    ("zh-CN-YunxiNeural", "青年男声 · 云希（科幻副驾感）"),
    ("zh-CN-YunjianNeural", "磁性男声 · 云健（播报感）"),
    ("zh-CN-liaoning-XiaobeiNeural", "东北女声 · 晓北（幽默）"),
    ("zh-CN-shaanxi-XiaoniNeural", "陕西女声 · 晓妮（爽利）"),
    ("zh-HK-HiuMaanNeural", "粤语女声 · 晓曼"),
    ("zh-TW-HsiaoChenNeural", "台湾女声 · 晓臻"),
]

# 火山引擎（豆包）音色：小智用的就是这套
# 名字里带 uranus 的走 2.0 接口（resource seed-tts-2.0），moon_bigtts 走 1.0（service_type.10029）
VOLC_VOICES: list[tuple[str, str]] = [
    # ---- 语音合成 2.0（seed-tts-2.0）----
    ("zh_female_xiaohe_uranus_bigtts", "2.0 · 小何（女声，最接近湾湾小何）"),
    ("zh_female_vv_uranus_bigtts", "2.0 · Vivi（女声，多语言/方言）"),
    ("zh_female_shuangkuaisisi_uranus_bigtts", "2.0 · 爽快思思"),
    ("zh_female_tianmeixiaoyuan_uranus_bigtts", "2.0 · 甜美小源"),
    ("zh_female_mengyatou_uranus_bigtts", "2.0 · 萌丫头"),
    ("zh_female_linjianvhai_uranus_bigtts", "2.0 · 邻家女孩"),
    ("zh_female_gaolengyujie_uranus_bigtts", "2.0 · 高冷御姐"),
    ("zh_male_m191_uranus_bigtts", "2.0 · 云舟（男声）"),
    # ---- 语音合成 1.0 大模型（volc.service_type.10029）----
    ("zh_female_wanwanxiaohe_moon_bigtts", "1.0 · 湾湾小何（台湾腔，小智招牌）"),
    ("zh_female_shuangkuaisisi_moon_bigtts", "1.0 · 爽快思思"),
    # ---- 普通版 ----
    ("BV001_streaming", "普通版 · 通用女声（便宜）"),
]

ENGINES: list[tuple[str, str]] = [
    ("edge", "Edge 神经语音（免费 · 要联网）"),
    ("volc", "火山引擎豆包（小智同款 · 要 AppID + Token）"),
    ("sapi", "Windows 本地语音（离线兜底）"),
]

VOLC_URL = "https://openspeech.bytedance.com/api/v1/tts"
VOLC_V3_URL = "https://openspeech.bytedance.com/api/v3/tts/unidirectional"
VOLC_V3_RESOURCE = "seed-tts-2.0"
VOLC_V1_RESOURCE = "volc.service_type.10029"


_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2190-\u21FF\u2300-\u27BF\u2B00-\u2BFF\uFE0F\u200D]"
)


def clean_for_speech(text: str, limit: int = 600) -> str:
    """把 markdown / 表情 / 链接清掉，只留能念的话。"""
    t = text or ""
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+", " 网址 ", t)
    t = re.sub(r"^[\s>*#\-+]*", "", t, flags=re.M)
    t = re.sub(r"[#*_>|~^]+", " ", t)
    t = _EMOJI_RE.sub("", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > limit:
        cut = t[:limit]
        for sep in ("。", "！", "？", "，", ".", "!", "?"):
            idx = cut.rfind(sep)
            if idx > limit * 0.5:
                cut = cut[: idx + 1]
                break
        t = cut
    return t


class Speaker:
    def __init__(self, config):
        self.cfg = config
        self.audio = winapi.MciAudio()
        self._q: queue.Queue[str] = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._busy = False
        self._muted = not config.get("voice.speak_replies", True)
        self.on_state = None  # callable("speaking"|"idle")
        self.on_error = None  # callable(str) —— 合成失败要让人知道，不能偷偷换嗓子
        self.last_error = ""
        self.last_engine = ""
        self._error_shown = ""
        CACHE_DIR.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- 控制

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="tts", daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        self.audio.stop()
        try:
            self._q.put_nowait("")
        except Exception:
            pass

    @property
    def muted(self) -> bool:
        return self._muted

    def set_muted(self, value: bool) -> None:
        self._muted = bool(value)
        self.cfg.set("voice.speak_replies", self._muted is False)
        if self._muted:
            self.stop()

    def say(self, text: str, interrupt: bool = True) -> None:
        """加入播报队列；interrupt=True 时打断当前这句。"""
        if self._muted:
            return
        clean = clean_for_speech(text)
        if not clean:
            return
        if interrupt:
            self.stop()
        self._q.put(clean)

    def stop(self) -> None:
        self.audio.stop()
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        self._emit("idle")

    def _emit(self, state: str) -> None:
        self._busy = state == "speaking"
        if self.on_state:
            try:
                self.on_state(state)
            except Exception:
                pass

    # ---------------------------------------------------------------- 线程

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                text = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            if not text or self._stop.is_set():
                continue
            try:
                self._emit("speaking")
                path = self.synthesize(text)
                note = self._error_note()
                if note and note != self._error_shown:
                    self._error_shown = note
                    log.warning("声音提示：%s", note)
                    if self.on_error:
                        try:
                            self.on_error(note)
                        except Exception:
                            pass
                if path:
                    self._play_blocking(path)
            except Exception as e:  # noqa: BLE001
                log.warning("播报失败: %s", e)
            finally:
                self._emit("idle")

    def _error_note(self) -> str:
        """把「为什么换嗓子 / 为什么没声」说成一句人话。"""
        if not self.last_error:
            return ""
        msg = re.sub(r"^[a-z]+:\s*", "", self.last_error)
        msg = re.sub(r"（\d{3,}：.*?）", "", msg).strip()
        low = msg.lower()
        if any(k in low for k in ("timeout", "timed out", "connect", "getaddrinfo", "ssl", "host")):
            msg = "神经语音服务暂时连不上"
        elif len(msg) > 46:
            msg = msg[:46] + "…"
        eng = self.last_engine
        label = {"edge": "Edge 语音", "volc": "豆包语音", "sapi": "系统本地语音"}.get(eng, "备用语音")
        if eng:
            return f"🔈 {msg}，先用{label}顶着"
        return f"🔈 发不出声音：{msg}"

    def _play_blocking(self, path: str) -> None:
        self.audio.play(path)
        deadline = time.time() + 120
        while time.time() < deadline and not self._stop.is_set():
            if not self.audio.is_playing():
                break
            time.sleep(0.05)
        self.audio.stop()

    # ---------------------------------------------------------------- 合成

    def _cache_key(self, text: str, engine: str) -> str:
        v = self.cfg.get("voice", {}) or {}
        volc = v.get("volc", {}) or {}
        raw = "|".join(str(x) for x in (
            text, engine, v.get("voice"), v.get("rate"), v.get("pitch"), v.get("volume"),
            volc.get("voice"), volc.get("cluster"),
        ))
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def synthesize(self, text: str) -> str | None:
        """按 主引擎 → Edge → 本地语音 的顺序尝试，尽量保证一定有声音。"""
        engine = self.cfg.get("voice.engine", "edge") or "edge"
        order = [engine] + [e for e in ("edge", "sapi") if e != engine]
        errors: list[str] = []
        for idx, eng in enumerate(order):
            try:
                path = self._synth_with(eng, text)
                if path:
                    self.last_engine = eng
                    # 只有主引擎失败、走了兜底时才提示
                    self.last_error = errors[0] if (idx > 0 and errors) else ""
                    return path
            except Exception as e:  # noqa: BLE001
                errors.append(f"{eng}: {e}")
                log.warning("%s 合成失败: %s", eng, e)
        self.last_error = errors[0] if errors else "所有语音引擎都失败了"
        self.last_engine = ""
        return None

    def _synth_with(self, engine: str, text: str) -> str | None:
        out = self._cache_path(text, engine)
        if out.exists() and out.stat().st_size > 1024:
            return str(out)
        if engine == "volc":
            return self._volc(text, out)
        if engine == "sapi":
            return self._sapi(text, out)
        return self._edge(text, out)

    def _cache_path(self, text: str, engine: str) -> Path:
        ext = ".wav" if engine == "sapi" else ".mp3"
        return CACHE_DIR / f"{self._cache_key(text, engine)}{ext}"

    def _edge(self, text: str, out: Path) -> str:
        import edge_tts

        voice = self.cfg.get("voice.voice", "zh-TW-HsiaoChenNeural")
        rate = self.cfg.get("voice.rate", "+8%")
        pitch = self.cfg.get("voice.pitch", "+12Hz")
        vol = self.cfg.get("voice.volume", "+0%")

        async def run() -> None:
            comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, volume=vol)
            await comm.save(str(out))

        asyncio.run(run())
        if not out.exists() or out.stat().st_size < 512:
            raise RuntimeError("合成结果为空")
        return str(out)

    # ---------------------------------------------------------------- 火山引擎（小智同款）

    @staticmethod
    def _ratio_from_rate(rate: str) -> float:
        try:
            pct = float(str(rate).replace("%", "").replace("+", "") or 0)
        except ValueError:
            pct = 0.0
        return max(0.2, min(3.0, 1.0 + pct / 100.0))

    @staticmethod
    def _pitch_ratio(pitch: str) -> float:
        try:
            hz = float(str(pitch).replace("Hz", "").replace("+", "") or 0)
        except ValueError:
            hz = 0.0
        return max(0.1, min(3.0, 1.0 + hz / 100.0))

    def _volc(self, text: str, out: Path) -> str:
        """按音色自动选接口：2.0 音色（uranus）走 v3，其余走 v1。"""
        v = self.cfg.get("voice.volc", {}) or {}
        appid = str(v.get("appid", "")).strip()
        token = str(v.get("access_token", "")).strip()
        voice_type = str(v.get("voice") or VOLC_VOICES[0][0]).strip()
        if not appid or not token:
            raise RuntimeError("火山引擎的 appid / access_token 还没填")
        resource = str(v.get("resource_id") or "").strip()
        if not resource:
            resource = VOLC_V3_RESOURCE if "uranus" in voice_type else VOLC_V1_RESOURCE
        if resource == VOLC_V3_RESOURCE:
            return self._volc_v3(text, out, appid, token, voice_type)
        return self._volc_v1(text, out, appid, token, voice_type)

    @staticmethod
    def _v3_msg(code, message: str, voice: str) -> str:
        if code == 55000000:
            return f"音色「{voice}」和 2.0 接口不匹配（2.0 音色一般以 _uranus_bigtts 结尾）"
        if code == 45000030:
            return "这个 appid 没被授权「语音合成 2.0」（seed-tts-2.0）"
        return f"火山引擎 2.0 报错 {code}：{message}"

    def _volc_v3(self, text: str, out: Path, appid: str, token: str, voice_type: str) -> str:
        """语音合成 2.0：HTTP 单向流式，返回若干行 JSON，音频在 data(base64)。"""
        try:
            rate_pct = int(float(str(self.cfg.get("voice.rate", "+0%"))
                                 .replace("%", "").replace("+", "") or 0))
        except ValueError:
            rate_pct = 0
        payload = {
            "user": {"uid": "fangfang"},
            "namespace": "BidirectionalTTS",
            "req_params": {
                "text": text,
                "speaker": voice_type,
                "audio_params": {
                    "format": "mp3",
                    "sample_rate": 24000,
                    "speech_rate": max(-50, min(100, rate_pct)),
                },
            },
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(VOLC_V3_URL, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Api-App-Id", appid)
        req.add_header("X-Api-Access-Key", token)
        req.add_header("X-Api-Resource-Id", VOLC_V3_RESOURCE)
        req.add_header("X-Api-Request-Id", str(uuid.uuid4()))

        audio = bytearray()
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                for raw in resp:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line.decode("utf-8", "replace"))
                    except Exception:
                        continue
                    code = obj.get("code", 0)
                    # 0 = 正常分片；20000000 = 流结束（message 就是 "OK"）
                    if code not in (0, None, 20000000):
                        raise RuntimeError(self._v3_msg(code, obj.get("message", ""), voice_type))
                    chunk = obj.get("data")
                    if chunk:
                        audio.extend(base64.b64decode(chunk))
                    if code == 20000000:
                        break
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                j = json.loads(e.read().decode("utf-8", "replace"))
                detail = (j.get("header") or {}).get("message") or j.get("message") or ""
            except Exception:
                pass
            if e.code == 403:
                raise RuntimeError(f"这个 appid 没被授权「语音合成 2.0」{detail}") from e
            if e.code == 401:
                raise RuntimeError("appid / access_token 不对") from e
            raise RuntimeError(f"火山引擎 2.0 HTTP {e.code}{detail}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(f"连不上火山引擎：{e.reason}") from e

        if len(audio) < 512:
            raise RuntimeError("火山引擎 2.0 没返回音频")
        out.write_bytes(bytes(audio))
        return str(out)

    def _volc_v1(self, text: str, out: Path, appid: str, token: str, voice_type: str) -> str:
        cluster = str((self.cfg.get("voice.volc", {}) or {}).get("cluster") or "volcano_tts").strip()

        payload = {
            "app": {"appid": appid, "token": token, "cluster": cluster},
            "user": {"uid": "fangfang"},
            "audio": {
                "voice_type": voice_type,
                "encoding": "mp3",
                "speed_ratio": round(self._ratio_from_rate(self.cfg.get("voice.rate", "+0%")), 2),
                "volume_ratio": 1.0,
                "pitch_ratio": round(self._pitch_ratio(self.cfg.get("voice.pitch", "+0Hz")), 2),
            },
            "request": {
                "reqid": str(uuid.uuid4()),
                "text": text,
                "text_type": "plain",
                "operation": "query",
                "with_frontend": 1,
                "frontend_type": "unitTson",
            },
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(VOLC_URL, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", f"Bearer;{token}")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                j = json.loads(e.read().decode("utf-8", "replace"))
                detail = f"（{j.get('code')}：{j.get('message') or j}）"
            except Exception:
                detail = ""
            if e.code == 401:
                raise RuntimeError(f"appid / access_token 不对{detail}") from e
            if e.code == 403:
                if "10029" in detail:
                    raise RuntimeError(
                        "appid 没被授权「语音合成大模型」（去控制台开通，"
                        "或把音色换成 BV001_streaming）") from e
                raise RuntimeError("appid 没被授权语音合成（去控制台开通并勾选应用）") from e
            raise RuntimeError(f"火山引擎 HTTP {e.code}{detail}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(f"连不上火山引擎：{e.reason}") from e
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise RuntimeError(f"火山引擎返回了看不懂的内容：{raw[:200]!r}")
        if not data.get("data"):
            raise RuntimeError(
                f"火山引擎报错 {data.get('code')}：{data.get('message') or data}")
        out.write_bytes(base64.b64decode(data["data"]))
        if out.stat().st_size < 512:
            raise RuntimeError("火山引擎返回的音频是空的")
        return str(out)

    def volc_check(self) -> str:
        """设置页用：合成一小段，把成功/失败原因说清楚。"""
        try:
            path = self.synthesize("这是小智的声音，测试一下。")
            return f"可以了｜{path}"
        except Exception as e:  # noqa: BLE001
            return f"不行｜{e}"


    def _sapi(self, text: str, out: Path | None = None) -> str:
        """离线兜底：Windows 自带语音（很多精简版系统缺中文引擎，会直接报错）。"""
        voice = self.cfg.get("voice.sapi_voice", "") or ""
        if out is None:
            key = hashlib.sha1((text + "|sapi|" + voice).encode("utf-8")).hexdigest()
            out = CACHE_DIR / f"{key}.wav"
        if out.exists() and out.stat().st_size > 1024:
            return str(out)
        script = data_dir() / "sapi.ps1"
        if not script.exists():
            script.write_text(_SAPI_PS1, encoding="utf-8")
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as fh:
            fh.write(text)
            tf = fh.name
        try:
            args = [
                "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(script), "-TextFile", tf, "-OutFile", str(out),
            ]
            if voice:
                args += ["-Voice", voice]
            proc = subprocess.run(
                args, capture_output=True, timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0 or not out.exists() or out.stat().st_size < 1024:
                msg = proc.stderr.decode("utf-8", "ignore").strip().splitlines()
                tip = msg[-1][:160] if msg else "未知原因"
                raise RuntimeError(f"系统语音不可用（这台机器缺中文语音引擎）：{tip}")
            return str(out)
        finally:
            try:
                Path(tf).unlink()
            except Exception:
                pass

    def test_voice(self, text: str = "哈啰，我是数字员工，听得到吗？") -> None:
        self.say(text)


_SAPI_PS1 = r"""
param([string]$TextFile, [string]$OutFile, [string]$Voice = "")
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
  if ($Voice) { $s.SelectVoice($Voice) }
  else {
    $zh = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'zh*' -and $_.VoiceInfo.Gender -eq 'Female' } | Select-Object -First 1
    if ($zh) { $s.SelectVoice($zh.VoiceInfo.Name) }
  }
} catch { }
$s.Rate = 2
$s.Volume = 100
$text = [IO.File]::ReadAllText($TextFile, [Text.Encoding]::UTF8)
$s.SetOutputToWaveFile($OutFile)
$s.Speak($text)
$s.Dispose()
"""
