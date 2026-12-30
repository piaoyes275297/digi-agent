"""摄像头抓拍：调用本机摄像头（内置 / USB / 虚拟摄像头）拍一张照片保存成 JPG。

给「拍张照」「用摄像头看看」「打开摄像头拍一张」这类任务用。
依赖 opencv-python-headless（requirements.txt 里已列）；没装时给出中文提示，
不影响其他功能。
"""
from __future__ import annotations

import logging
import sys
import time
from datetime import datetime
from pathlib import Path

from .logs import data_dir

log = logging.getLogger("camera")

SNAP_DIR = data_dir() / "snapshots"

_DEFAULT_W = 1280
_DEFAULT_H = 720


class CameraError(RuntimeError):
    """摄像头相关错误（消息可直接展示给用户）。"""


def _cv2():
    try:
        import cv2  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        raise CameraError(
            "还没安装摄像头组件（opencv）。请双击程序目录里的 安装依赖.bat 安装依赖，"
            "或在命令行执行：pip install opencv-python-headless"
        ) from e
    return cv2


def _backends(cv2):
    """Windows 上 DIRECTSHOW 打开最快、兼容性最好；失败再试 MediaFoundation / 默认。"""
    out = []
    if sys.platform.startswith("win"):
        for nm in ("CAP_DSHOW", "CAP_MSMF"):
            if hasattr(cv2, nm):
                out.append((nm, getattr(cv2, nm)))
    out.append(("CAP_ANY", getattr(cv2, "CAP_ANY", 0)))
    return out


def snapshot(camera: int = 0, width: int = _DEFAULT_W, height: int = _DEFAULT_H,
             out_dir: Path | str | None = None, warmup: int = 6) -> dict:
    """打开摄像头抓一帧，保存为 JPG，返回 {"path", "width", "height", "camera"}。

    - camera：摄像头编号，默认 0（第一个）；有多个摄像头时可传 1、2…
    - width/height：期望分辨率，摄像头不支持时会自动用实际抓到的尺寸。
    """
    cv2 = _cv2()
    try:
        cam = max(0, int(camera or 0))
    except (TypeError, ValueError):
        cam = 0
    try:
        w = max(320, min(3840, int(width or _DEFAULT_W)))
        h = max(240, min(2160, int(height or _DEFAULT_H)))
    except (TypeError, ValueError):
        w, h = _DEFAULT_W, _DEFAULT_H

    last_err = ""
    cap = None
    for bname, backend in _backends(cv2):
        try:
            c = cv2.VideoCapture(cam, backend)
        except Exception as e:  # noqa: BLE001
            last_err = f"{bname}: {e}"
            continue
        if not c.isOpened():
            try:
                c.release()
            except Exception:  # noqa: BLE001
                pass
            last_err = f"{bname}: 打不开摄像头 {cam}"
            continue
        cap = c
        break
    if cap is None:
        raise CameraError(
            f"没找到或打不开摄像头（编号 {cam}，{last_err or '无设备'}）。"
            "请确认摄像头已连好、没被别的程序占用；"
            "笔记本还要到「设置 → 隐私和安全性 → 相机」里允许桌面应用访问。"
        )

    try:
        try:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
        except Exception:  # noqa: BLE001
            pass
        frame = None
        # 摄像头刚打开的几帧常常偏暗、曝光和白平衡还没稳，先丢弃几帧再取最新一帧
        deadline = time.time() + 3.0
        for _ in range(max(2, int(warmup or 6))):
            if time.time() > deadline:
                break
            try:
                ok, frm = cap.read()
            except Exception:  # noqa: BLE001
                ok, frm = False, None
            if ok and frm is not None:
                frame = frm
            else:
                time.sleep(0.1)
        if frame is None:
            raise CameraError(
                "摄像头打开了但抓不到画面（可能被占用、被遮挡，或摄像头还在初始化），稍后再试一次。"
            )
    finally:
        try:
            cap.release()
        except Exception:  # noqa: BLE001
            pass

    folder = Path(out_dir) if out_dir else SNAP_DIR
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = folder / f"camera-{stamp}.jpg"
    n = 1
    while out.exists():
        n += 1
        out = folder / f"camera-{stamp}-{n}.jpg"
    # 注意：cv2.imwrite 在 Windows 上遇到中文路径会静默失败，这里先编码成内存缓冲再用 Python 写文件
    try:
        ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    except Exception as e:  # noqa: BLE001
        raise CameraError(f"照片编码失败：{e}") from e
    if not ok or buf is None:
        raise CameraError("照片编码失败（JPEG）。")
    try:
        out.write_bytes(buf.tobytes())
    except Exception as e:  # noqa: BLE001
        raise CameraError(f"照片保存失败：{e}") from e
    if not out.is_file() or out.stat().st_size <= 0:
        raise CameraError(f"照片保存失败：{out}")

    hh, ww = frame.shape[:2]
    log.info("camera snapshot: %s (%dx%d) camera=%s", out, ww, hh, cam)
    return {"path": out, "width": int(ww), "height": int(hh), "camera": cam}
