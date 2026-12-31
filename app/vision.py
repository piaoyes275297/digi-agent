"""看图识图：把本地图片发给「视觉模型」，用中文说出画面内容（画面里有什么、在做什么、图里有哪些文字）。

配置（设置 → 看图识图（视觉模型））：
    vision.base_url / vision.api_key / vision.model
    三项都留空 = 沿用「大脑（OpenAI 兼容接口）」的地址 / Key / 模型（主模型本身支持看图时不用另配）。
    vision.timeout  请求超时秒数，默认 60；vision.prompt 可选，自定义默认提示词。

接口：POST {base_url}/chat/completions，messages 里的 content 为
    [{"type": "text", ...}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,..."}}]
主流 OpenAI 兼容视觉模型（通义千问 VL、智谱 GLM-4V、豆包视觉、硅基流动、OpenRouter、本地 Ollama 等）都支持这种格式。
"""
from __future__ import annotations

import base64
import json
import logging
import urllib.error
import urllib.request
from urllib.parse import urlparse
from pathlib import Path

log = logging.getLogger("vision")

DEFAULT_PROMPT = (
    "请看这张图片，用简洁、具体的中文回答：1) 画面里主要有什么（人物、物体、场景或软件界面）；"
    "2) 正在发生什么、人物在做什么（有几个人、大概什么样子、穿着或动作）；"
    "3) 图里如果有文字，把关键文字逐字读出来。只描述你确实看到的内容，看不清或不确定的地方直接说明，不要猜、不要编。"
)

MAX_SIDE = 1568            # 长边超过这个像素就等比缩小再上传，省流量也更快
MAX_BYTES = 5 * 1024 * 1024
MAX_SOURCE_BYTES = 30 * 1024 * 1024
DEFAULT_TIMEOUT = 60


class VisionError(RuntimeError):
    """看图失败（消息可直接展示给用户）。"""


def _get(cfg, key: str, default: str = "") -> str:
    if cfg is None:
        return default
    try:
        v = cfg.get(key, default)
    except Exception:  # noqa: BLE001
        v = default
    if v is None:
        return default
    return str(v)


def resolve(cfg) -> tuple[str, str, str, int, bool]:
    """返回 (base_url, api_key, model, timeout, dedicated)。dedicated＝是否单独配过视觉模型。"""
    vb = _get(cfg, "vision.base_url").strip()
    vk = _get(cfg, "vision.api_key").strip()
    vm = _get(cfg, "vision.model").strip()
    dedicated = bool(vb or vk or vm)
    base = (vb or _get(cfg, "llm.base_url").strip()).rstrip("/")
    key = vk or _get(cfg, "llm.api_key").strip()
    model = vm or _get(cfg, "llm.model", "deepseek-chat").strip()
    try:
        timeout = int(_get(cfg, "vision.timeout", "") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    return base, key, model, max(5, timeout), dedicated


def available(cfg) -> bool:
    base, _key, model, _timeout, _dedicated = resolve(cfg)
    return bool(base and model)


def _clip(text: str, n: int = 200) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def image_data_uri(path: str | Path, max_side: int = MAX_SIDE) -> str:
    """把图片读成 data URI（能缩就缩、能转 JPG 就转 JPG，减小上传体积）。"""
    p = Path(str(path)).expanduser()
    if not p.is_file():
        raise VisionError(f"找不到图片：{p}")
    try:
        size = p.stat().st_size
    except OSError as e:
        raise VisionError(f"读不了图片：{e}") from e
    if size <= 0:
        raise VisionError("图片文件是空的（0 字节）")
    if size > MAX_SOURCE_BYTES:
        raise VisionError(f"图片太大（{size / 1024 / 1024:.1f} MB），超过 30 MB 上限；换一张小一点的图或截个图再试")
    try:
        raw = p.read_bytes()
    except OSError as e:
        raise VisionError(f"读不了图片：{e}") from e

    mime = "image/jpeg"
    try:
        import cv2  # noqa: PLC0415
        import numpy as np  # noqa: PLC0415

        arr = np.frombuffer(raw, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is not None:
            h, w = img.shape[:2]
            scale = min(1.0, float(max_side) / float(max(h, w) or 1))
            if scale < 1.0:
                img = cv2.resize(img, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
            if ok:
                raw = buf.tobytes()
                mime = "image/jpeg"
        else:
            mime = {".png": "image/png", ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}.get(
                p.suffix.lower(), "image/jpeg")
    except Exception:  # noqa: BLE001  # 没装 opencv 或图片解不开：按原文件传
        mime = {".png": "image/png", ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}.get(
            p.suffix.lower(), "image/jpeg")

    if len(raw) > MAX_BYTES:
        raise VisionError(f"图片太大（处理后有 {len(raw) / 1024 / 1024:.1f} MB），换一张小一点的图再试")
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def _extract_text(data: dict) -> str:
    """从 chat/completions 返回里取出文字（content 可能是字符串，也可能是若干段）。"""
    try:
        msg = data["choices"][0]["message"]
    except Exception:  # noqa: BLE001
        msg = {}
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for it in content:
            if isinstance(it, dict) and it.get("type") in (None, "text", "output_text"):
                t = it.get("text")
                if isinstance(t, str):
                    parts.append(t)
            elif isinstance(it, str):
                parts.append(it)
        return "\n".join(parts).strip()
    return ""


def describe(cfg, path: str | Path, question: str = "", prompt: str = "") -> str:
    """识别一张图片的内容，返回中文描述；失败抛 VisionError（消息可直接给用户看）。"""
    p = Path(str(path)).expanduser()
    if not p.is_file():
        raise VisionError(f"找不到图片：{p}")
    base, key, model, timeout, dedicated = resolve(cfg)
    if not base or not model:
        raise VisionError("还没配置视觉模型：请到 设置 → 看图识图（视觉模型）填接口地址、API Key 和模型名。")

    text = (prompt or _get(cfg, "vision.prompt").strip() or DEFAULT_PROMPT)
    q = (question or "").strip()
    if q:
        text += f"\n用户特别想知道：{q}"
    uri = image_data_uri(p)

    payload = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {"type": "image_url", "image_url": {"url": uri}},
            ],
        }],
        "temperature": 0.3,
        "max_tokens": 800,
        "stream": False,
    }
    url = base + "/chat/completions"
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), method="POST")
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("Authorization", f"Bearer {key}")

    try:
        host = (urlparse(url).hostname or "").lower()
        if host in ("localhost", "::1") or host.startswith("127."):
            # 本机模型（如 Ollama）不走系统代理，免得被代理环境变量带偏
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            resp_cm = opener.open(req, timeout=timeout)
        else:
            resp_cm = urllib.request.urlopen(req, timeout=timeout)
        with resp_cm as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        low = detail.lower()
        looks_no_vision = any(k in low for k in (
            "image_url", "unknown variant", "vision", "multimodal", "multi-modal",
            "not support", "unsupported", "invalid content", "content type", "image input",
        ))
        if not dedicated and (e.code in (400, 404, 405, 415, 422) or looks_no_vision):
            hint = (
                f"当前「大脑」模型（{model}）看不了图片。请到 设置 → 看图识图（视觉模型）单独填一个支持图片的模型"
                "（接口地址 / API Key / 模型名，例如通义千问 VL、智谱 GLM-4V、豆包视觉、硅基流动或 OpenRouter 上的视觉模型）。"
            )
        elif looks_no_vision:
            hint = (f"视觉模型「{model}」好像不支持看图（HTTP {e.code}）。"
                    "请到 设置 → 看图识图（视觉模型）换成支持图片的模型名。")
        elif e.code in (401, 403):
            hint = f"视觉模型的 API Key 没通过验证（HTTP {e.code}）。请检查 设置 → 看图识图（视觉模型）里的 API Key。"
        elif e.code == 404:
            hint = f"视觉模型接口地址或模型名不对（HTTP 404）。请检查 设置 → 看图识图（视觉模型）的接口地址（一般以 /v1 或 /api/v3 结尾）和模型名。"
        elif e.code == 429:
            hint = "视觉模型接口限流或额度用完了（HTTP 429），过一会儿再试。"
        else:
            hint = f"视觉模型调用失败（HTTP {e.code}），请检查 设置 → 看图识图（视觉模型）的接口地址、Key 和模型名。"
        raise VisionError(hint + f"（接口返回：{_clip(detail, 220)}）") from e
    except urllib.error.URLError as e:
        raise VisionError(
            f"连不上视觉模型接口（{_clip(str(getattr(e, 'reason', e)), 120)}）：请检查网络，"
            "或 设置 → 看图识图（视觉模型）里的接口地址是否正确。"
        ) from e
    except Exception as e:  # noqa: BLE001
        raise VisionError(f"看图请求失败：{_clip(str(e), 160)}") from e

    try:
        data = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        raise VisionError(f"视觉模型返回的不是 JSON：{_clip(raw, 160)}") from e
    content = _extract_text(data)
    if not content:
        raise VisionError(f"视觉模型没有返回文字内容（{_clip(raw, 200)}）")
    log.info("vision ok: %s -> %d chars", p.name, len(content))
    return content
