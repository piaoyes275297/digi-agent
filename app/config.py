"""配置：data/config.json，缺失项用默认值补齐后写回。"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

from .logs import data_dir

CONFIG_PATH = data_dir() / "config.json"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_AGENT_NAME = "小信"
DEFAULT_ORG = "示例区教师发展中心信息部"
DEFAULT_SIGN = "示例区教师发展中心"
DEFAULT_KB_ROOT = str(PROJECT_ROOT / "工作资料库")
DEFAULT_PERSONAL_KB_ROOT = str(PROJECT_ROOT / "个人资料库")

DEFAULTS: dict[str, Any] = {
    "agent_name": DEFAULT_AGENT_NAME,
    "user_name": "",
    "work": {
        "org": DEFAULT_ORG,
        "email": "",
        "email_auth_code": "",
    },
    "llm": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "api_key": "",
        "temperature": 0.55,
        "max_rounds": 28,
        "max_tool_calls": 40,
        "timeout": 180,
    },
    "vision": {
        "base_url": "",        # 看图识图（视觉模型）：三项留空 = 沿用上面 llm 的地址 / Key / 模型
        "api_key": "",
        "model": "",
        "timeout": 60,
        "prompt": "",          # 可选：自定义默认看图提示词
    },
    "voice": {
        "engine": "volc",
        "voice": "zh-TW-HsiaoChenNeural",
        "rate": "+5%",
        "pitch": "+0Hz",
        "volume": "+0%",
        "sapi_voice": "",
        "speak_replies": True,
        "interrupt": True,
        "volc": {
            "api_key": "",           # 新版控制台（豆包语音）API Key：只需这一个，不再用 AppID + Access Token
            "voice": "zh_female_xiaohe_uranus_bigtts",
            "resource_id": "",       # 可选：留空按音色自动选（2.0 音色 seed-tts-2.0，1.0 音色 seed-tts-1.0）
        },
    },
    "stt": {
        "enabled": True,
        "culture": "zh-CN",
        "timeout": 9,
    },
    "behavior": {
        "confirm_dangerous": True,
        "max_history": 18,
        "web_search_engine": "https://www.bing.com/search?q={q}",
    },
    "awakening": {
        "enabled": True,
        "done": False,
        "every_time": True,
    },
    "kb": {
        "root": DEFAULT_KB_ROOT,
        "personal_root": DEFAULT_PERSONAL_KB_ROOT,   # 个人资料库；留空=不启用
    },
    "mail": {
        "imap_host": "",
        "smtp_host": "",
        "imap_port": 993,
        "smtp_port": 465,
    },
    "ui": {
        "always_on_top": False,
        "geometry": "",
        "orb_low_power": False,
        "mode": "hud",
    },
    "update": {
        "enabled": True,       # 启动时检查公开仓库的新版本
        "auto": True,          # 自动下载安装并在空闲时重启；false 只提示不升级
        "repo": "piaoyes275297/digi-agent",
        "branch": "main",
        "mirror": "",          # 可选：GitHub 下载加速前缀，如 https://ghfast.top/
    },
    "wechat": {
        "enabled": True,       # 监听电脑端微信「文件传输助手」的唤醒词指令
        "wake": "",            # 唤醒词，多个用 | 分隔；留空 = 名字重复两遍（如 小信小信）
        "interval": 2.0,       # 轮询间隔（秒）
        "ack": True,           # 收到指令先回一句「收到，正在处理」
        "chunk": 1200,         # 回发长文本时每条最多字数
        "max_reply": 4000,     # 回发内容总字数上限，超出截断并注明
        "hot_gate": True,      # 发现控件树没打开时，热写 Weixin.dll 里 1 字节无障碍门控（当场生效，不注入代码）
        "auto_marker": True,   # 热激活没成功时的兜底：自动写「讲述人运行标记」（需重启微信一次才生效）
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    def __init__(self, path: Path = CONFIG_PATH):
        self.path = path
        self.data = copy.deepcopy(DEFAULTS)
        self.load()

    def load(self) -> None:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self.data = _deep_merge(DEFAULTS, raw)
            except Exception:
                self.data = copy.deepcopy(DEFAULTS)
        env_key = os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("OPENAI_API_KEY")
        if env_key and not self.data["llm"]["api_key"]:
            self.data["llm"]["api_key"] = env_key

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def set(self, dotted: str, value: Any) -> None:
        parts = dotted.split(".")
        cur = self.data
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = value

    @property
    def has_llm(self) -> bool:
        return bool(self.get("llm.api_key", "").strip())
