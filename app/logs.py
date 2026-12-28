"""日志：全部写进 data/agent.log，gui 模式下没有控制台也不会丢信息。"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def data_dir() -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR


def setup_logging(verbose: bool = False) -> None:
    data_dir()
    root = logging.getLogger()
    if root.handlers:
        return
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    path = DATA_DIR / "agent.log"
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root.addHandler(fh)
    # 有控制台就顺便输出（python.exe 启动时）
    try:
        if sys.stderr is not None and sys.stderr.isatty():
            sh = logging.StreamHandler(sys.stderr)
            sh.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
            root.addHandler(sh)
    except Exception:
        pass
