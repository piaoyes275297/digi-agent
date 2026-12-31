"""自动更新：公开仓库发了新版本，老用户运行时自动检查、下载、重启安装。

流程
----
1. check_update(cfg)       查 GitHub 最新 Release（tag + zip 资产）或仓库里的 VERSION 文件，
                           和本机 app/version.py 里的 VERSION 比，得出有没有新版本
2. prepare_update(cfg)     有新版本就下载 zip → 校验路径/体积 → 解压到 data/updates/stage，
                           并写 data/updates/pending.json 标记「重启后生效」
3. apply_pending()         run.py 启动时（导入界面之前）调用：把 stage 里的程序文件拷回
                           程序目录；data/、output/、.git/ 等用户数据一律不碰；旧文件先备份到
                           data/updates/backup-<旧版本>/；全部成功才算完成，中途出错会回滚
4. restart_now()           写一个等待旧进程退出的助手脚本，退出后重新启动 run.py，新版本生效

配置（data/config.json）
------------------------
    "update": {
        "enabled": true,                       # 启动时自动检查
        "auto": true,                          # 自动下载安装并在空闲时重启；false 只提示
        "repo": "piaoyes275297/digi-agent",    # 公开仓库 owner/name
        "branch": "main",                      # 没有 Release 时从分支归档包更新
        "mirror": ""                           # 可选：GitHub 下载加速前缀，如 https://ghfast.top/
    }

发版做法：改 app/version.py 与根目录 VERSION 为同一个更大的版本号 → 提交推送即可；
（可选）在 GitHub 发 Release，tag 写 v0.3.0，资产里放一个 zip，客户端会优先用资产包。
"""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

from . import version as _app_version
from .logs import data_dir
from .version import VERSION

log = logging.getLogger("updater")

ROOT = Path(__file__).resolve().parent.parent
UPDATE_DIR = data_dir() / "updates"
STAGE_DIR = UPDATE_DIR / "stage"
PENDING_FILE = UPDATE_DIR / "pending.json"
LAST_FILE = UPDATE_DIR / "last.json"
LOG_FILE = UPDATE_DIR / "update.log"

GITHUB_API = "https://api.github.com"
GITHUB_RAW = "https://raw.githubusercontent.com"
GITHUB_WEB = "https://github.com"
JSDELIVR = "https://cdn.jsdelivr.net/gh"

DEFAULT_REPO = "piaoyes275297/digi-agent"
DEFAULT_BRANCH = "main"

MAX_DOWNLOAD = 80 * 1024 * 1024      # 更新包下载上限 80 MB
MAX_EXTRACT = 200 * 1024 * 1024      # 解压后总大小上限 200 MB
MAX_FILES = 1500                     # 更新包文件数上限
TIMEOUT = 8                          # 检查更新的网络超时（秒）
DOWNLOAD_TIMEOUT = 60                # 下载更新包的读取超时（秒）

# 更新时绝不覆盖的顶层目录 / 文件名（用户数据、版本库、运行环境）
SKIP_TOP = {"data", "output", ".git", ".venv", "venv", "__pycache__", ".idea", ".vscode", ".workbuddy"}
SKIP_FILE_PATTERNS = ("*.pyc", "*.pyo", ".DS_Store", "Thumbs.db", "desktop.ini")

# 旧版本留下、后来改名的文件：同目录里新名字的文件已经在了，就把旧名字的删掉
LEGACY_RENAMES = {"安装依赖.bat": "安装.bat"}


def cleanup_legacy(root: str | Path | None = None) -> list[str]:
    """清理改名前的旧文件（如 安装.bat → 安装依赖.bat）。
    只有新文件确实存在才删旧文件；删不掉（被占用等）也不影响启动，返回删掉的文件名列表。"""
    base = Path(root) if root else ROOT
    removed: list[str] = []
    for new_name, old_name in LEGACY_RENAMES.items():
        old = base / old_name
        try:
            if (base / new_name).is_file() and old.is_file():
                old.unlink()
                removed.append(old_name)
                _log(f"已清理改名前的旧文件：{old_name}（现名 {new_name}）")
        except Exception:  # noqa: BLE001
            pass
    return removed


HELPER_NAME = "_restart_update.py"


class UpdateError(Exception):
    """更新过程中的可读错误，message 直接给人看。"""


# ------------------------------------------------------------ 基础工具


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def current_version() -> str:
    return VERSION


def parse_version(text: str) -> tuple:
    """把 'v0.3.0'、'0.3'、'0.3.0-beta.1' 解析成可比较的元组。"""
    s = str(text or "").strip().lstrip("vV")
    m = re.match(r"^(\d+(?:\.\d+)*)(?:[-_.]?(alpha|beta|rc|a|b)(\d*))?", s, re.I)
    if not m:
        return (0, 0, 0, 0)
    nums = [int(x) for x in m.group(1).split(".")]
    while len(nums) < 3:
        nums.append(0)
    tag = (m.group(2) or "").lower()
    pre = {"alpha": -3, "a": -3, "beta": -2, "b": -2, "rc": -1}.get(tag, 0)
    return tuple(nums[:3]) + (pre,)


def is_newer(remote: str, local: str) -> bool:
    return parse_version(remote) > parse_version(local)


def settings(cfg) -> dict:
    """读 update.* 配置，容错 cfg 为 None / dict。"""
    if isinstance(cfg, dict):
        def getter(key, default=None):
            cur = cfg
            for part in key.split("."):
                if not isinstance(cur, dict) or part not in cur:
                    return default
                cur = cur[part]
            return cur
    else:
        getter = cfg.get if hasattr(cfg, "get") else (lambda k, d=None: d)
    repo = str(getter("update.repo", "") or DEFAULT_REPO).strip().strip("/")
    if repo.startswith("https://github.com/"):
        repo = repo[len("https://github.com/"):]
    if repo.endswith(".git"):
        repo = repo[:-4]
    branch = str(getter("update.branch", "") or DEFAULT_BRANCH).strip("/ ") or DEFAULT_BRANCH
    mirror = str(getter("update.mirror", "") or "").strip()
    return {
        "enabled": bool(getter("update.enabled", True)),
        "auto": bool(getter("update.auto", True)),
        "repo": repo,
        "branch": branch,
        "mirror": mirror,
    }


def _log(msg: str) -> None:
    log.info(msg)
    try:
        UPDATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{_now()} {msg}\n")
    except Exception:
        pass


def _mirrored(url: str, mirror: str) -> str:
    """mirror 只加在 GitHub 自家的地址前（github.com / raw.githubusercontent.com）。"""
    if mirror and (url.startswith(GITHUB_WEB + "/") or url.startswith(GITHUB_RAW + "/")):
        m = mirror.rstrip("/") + "/"
        if not url.startswith(m):
            return m + url
    return url


def _headers(extra: dict | None = None) -> dict:
    h = {"User-Agent": f"digi-agent-updater/{VERSION}", "Accept": "*/*"}
    if extra:
        h.update(extra)
    return h


def _fetch(url: str, timeout: float = TIMEOUT, max_bytes: int = 2 * 1024 * 1024,
           headers: dict | None = None) -> bytes:
    req = urllib.request.Request(url, headers=_headers(headers))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise UpdateError("更新源返回内容过大")
    return data


def download_file(url: str, dest: Path, timeout: float = DOWNLOAD_TIMEOUT, progress=None,
                  headers: dict | None = None) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers=_headers(headers))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as f:
            total = int(resp.headers.get("Content-Length") or 0)
            got = 0
            last = 0.0
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                got += len(chunk)
                if got > MAX_DOWNLOAD:
                    raise UpdateError(f"更新包超过上限（{MAX_DOWNLOAD // 1024 // 1024} MB）")
                f.write(chunk)
                if progress is not None:
                    now = time.time()
                    if now - last > 0.35:
                        last = now
                        try:
                            progress(got, total)
                        except Exception:
                            pass
        if tmp.stat().st_size < 64:
            raise UpdateError("下载到的更新包太小，不是有效的 zip")
        tmp.replace(dest)
        return dest
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass


# ------------------------------------------------------------ 检查新版本


def _remote_zip_url(repo: str, branch: str, mirror: str) -> str:
    return _mirrored(f"{GITHUB_WEB}/{repo}/archive/refs/heads/{branch}.zip", mirror)


def check_update(cfg, timeout: float = TIMEOUT) -> dict:
    """查询公开仓库有没有比本机更新的版本。不抛异常，失败放在 ok/error 里。"""
    cur = VERSION
    s = settings(cfg)
    repo, branch, mirror = s["repo"], s["branch"], s["mirror"]
    out = {"ok": False, "current": cur, "latest": cur, "has_update": False,
           "notes": "", "url": "", "api_url": "", "source": "", "error": "", "repo": repo}
    errors: list[str] = []
    candidates: list[dict] = []

    # 1) GitHub Releases：tag + 更新说明 +（可选）zip 资产
    try:
        api = f"{GITHUB_API}/repos/{repo}/releases/latest"
        data = json.loads(_fetch(api, timeout, headers={"Accept": "application/vnd.github+json"}).decode("utf-8"))
        tag = str(data.get("tag_name") or "").strip()
        if tag.lower() != "latest" and parse_version(tag) > (0, 0, 0, 0):
            asset = ""
            api_asset = ""
            for a in data.get("assets") or []:
                name = str(a.get("name") or "")
                if name.lower().endswith(".zip") and a.get("browser_download_url"):
                    asset = str(a["browser_download_url"])
                    api_asset = str(a.get("url") or "")
                    break
            candidates.append({
                "latest": tag.lstrip("vV"),
                "notes": str(data.get("body") or "")[:1500],
                "url": _mirrored(asset, mirror) if asset else _remote_zip_url(repo, branch, mirror),
                "api_url": api_asset,
                "source": "release" if asset else "release-archive",
            })
    except Exception as e:  # noqa: BLE001
        errors.append(f"release: {e}")

    # 2) 仓库里的 VERSION 文件（raw.githubusercontent 优先，jsDelivr 兜底）
    file_ver = ""
    for src_name, url in (("raw", _mirrored(f"{GITHUB_RAW}/{repo}/{branch}/VERSION", mirror)),
                          ("jsdelivr", f"{JSDELIVR}/{repo}@{branch}/VERSION")):
        try:
            txt = _fetch(url, timeout, max_bytes=4096).decode("utf-8", "replace")
            m = re.search(r"\d+(?:\.\d+)+", txt)
            if m:
                file_ver = m.group(0)
                break
        except Exception as e:  # noqa: BLE001
            errors.append(f"{src_name}: {e}")
    if file_ver:
        candidates.append({
            "latest": file_ver,
            "notes": "",
            "url": _remote_zip_url(repo, branch, mirror),
            "source": "version-file",
        })

    if not candidates:
        out["error"] = "；".join(errors)[:300] or "连不上更新源"
        return out

    # 版本号大的优先；一样大时优先 Release（有说明、有资产包）
    pick = max(candidates, key=lambda c: parse_version(c["latest"]))
    out.update(ok=True, latest=pick["latest"], notes=pick["notes"], url=pick["url"],
               api_url=pick.get("api_url", ""), source=pick["source"])
    out["has_update"] = is_newer(pick["latest"], cur)
    return out


# ------------------------------------------------------------ 下载与暂存


def _validate_zip(zpath: Path) -> None:
    if not zipfile.is_zipfile(zpath):
        raise UpdateError("下载到的不是有效的 zip 更新包")
    try:
        with zipfile.ZipFile(zpath) as z:
            infos = z.infolist()
            if len(infos) > MAX_FILES:
                raise UpdateError(f"更新包文件数过多（{len(infos)} > {MAX_FILES}）")
            total = 0
            for info in infos:
                name = info.filename.replace("\\", "/")
                if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                    raise UpdateError(f"更新包包含非法路径：{name}")
                parts = [p for p in name.split("/") if p not in ("", ".")]
                if any(p == ".." for p in parts):
                    raise UpdateError(f"更新包包含非法路径：{name}")
                total += info.file_size
                if total > MAX_EXTRACT:
                    raise UpdateError("更新包解压后超出大小上限")
    except UpdateError:
        raise
    except Exception as e:  # noqa: BLE001
        raise UpdateError(f"更新包损坏：{e}") from e


def _find_content_root(base: Path) -> Path | None:
    if (base / "app" / "main.py").is_file() and (base / "run.py").is_file():
        return base
    kids = [p for p in base.iterdir() if p.is_dir() and not p.name.startswith("__MACOSX")]
    if len(kids) == 1 and (kids[0] / "app" / "main.py").is_file() and (kids[0] / "run.py").is_file():
        return kids[0]
    return None


def _version_in_stage() -> str:
    vp = STAGE_DIR / "app" / "version.py"
    if vp.is_file():
        m = re.search(r'VERSION\s*=\s*["\']([^"\']+)["\']', vp.read_text(encoding="utf-8", errors="replace"))
        if m:
            return m.group(1).strip()
    vf = STAGE_DIR / "VERSION"
    if vf.is_file():
        m = re.search(r"\d+(?:\.\d+)+", vf.read_text(encoding="utf-8", errors="replace"))
        if m:
            return m.group(0)
    return ""


def _extract_update(zpath: Path, work: Path) -> None:
    """解压到 work/raw，找到内容根，再把内容根整个挪到 STAGE_DIR。"""
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    raw = work / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(zpath) as z:
            z.extractall(raw)
    except Exception as e:  # noqa: BLE001
        raise UpdateError(f"解压更新包失败：{e}") from e
    root = _find_content_root(raw)
    if root is None:
        raise UpdateError("更新包里找不到程序（需要包含 app/main.py 与 run.py）")
    if STAGE_DIR.exists():
        shutil.rmtree(STAGE_DIR, ignore_errors=True)
    target = STAGE_DIR
    if root == raw:
        shutil.move(str(raw), str(target))
    else:
        shutil.move(str(root), str(target))
    shutil.rmtree(work, ignore_errors=True)


def _cleanup_old_zips(keep: str = "") -> None:
    try:
        for p in UPDATE_DIR.glob("digi-agent-*.zip"):
            if p.name != keep:
                p.unlink(missing_ok=True)
    except Exception:
        pass


def prepare_update(cfg, info: dict | None = None) -> dict:
    """下载并暂存新版本；成功后 pending.json 就绪，重启（或下次启动）自动生效。"""
    info = info or check_update(cfg)
    if not info.get("ok"):
        raise UpdateError(info.get("error") or "检查更新失败")
    if not info.get("has_update"):
        return {"prepared": False, "latest": info.get("latest") or VERSION, "error": "", "notes": ""}
    url = str(info.get("url") or "")
    if not url:
        raise UpdateError("没有可用的下载地址")
    UPDATE_DIR.mkdir(parents=True, exist_ok=True)
    declared = str(info.get("latest") or "").strip()
    zpath = UPDATE_DIR / f"digi-agent-{declared}.zip"
    _log(f"发现新版本 v{declared}（来源 {info.get('source') or '?'}），开始下载：{url}")
    api_url = str(info.get("api_url") or "")
    try:
        download_file(url, zpath, timeout=20)
    except Exception as e1:  # noqa: BLE001
        if api_url and api_url != url:
            # github.com 直链连不上（国内常见）时，改走 api.github.com 的资产接口
            _log(f"直链下载失败（{e1}），改用 API 资产地址重试：{api_url}")
            try:
                download_file(api_url, zpath, headers={"Accept": "application/octet-stream"})
            except Exception as e2:  # noqa: BLE001
                raise UpdateError(f"下载更新包失败：{e1}；改用 API 地址也失败：{e2}") from e2
        else:
            raise UpdateError(f"下载更新包失败：{e1}") from e1
    _validate_zip(zpath)
    _extract_update(zpath, UPDATE_DIR / "_work")
    new_ver = _version_in_stage()
    if not new_ver:
        shutil.rmtree(STAGE_DIR, ignore_errors=True)
        raise UpdateError("更新包里没有版本信息（app/version.py）")
    if not is_newer(new_ver, VERSION):
        shutil.rmtree(STAGE_DIR, ignore_errors=True)
        raise UpdateError(f"更新包里的版本 v{new_ver} 并不比当前 v{VERSION} 新")
    marker = {
        "version": new_ver,
        "from": VERSION,
        "source": info.get("source") or "",
        "download_url": url,
        "notes": str(info.get("notes") or "")[:1000],
        "prepared_at": _now(),
    }
    PENDING_FILE.write_text(json.dumps(marker, ensure_ascii=False, indent=2), encoding="utf-8")
    _cleanup_old_zips(keep=zpath.name)
    _log(f"新版本 v{new_ver} 已下载并暂存（当前 v{VERSION}），重启后生效")
    return {"prepared": True, "latest": new_ver, "error": "", "notes": marker["notes"]}


def pending_info() -> dict | None:
    if not PENDING_FILE.is_file() or not STAGE_DIR.is_dir():
        return None
    try:
        data = json.loads(PENDING_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("version"):
        return None
    data["stage"] = str(STAGE_DIR)
    return data


def _discard_stage() -> None:
    shutil.rmtree(STAGE_DIR, ignore_errors=True)
    try:
        if PENDING_FILE.exists():
            PENDING_FILE.unlink()
    except Exception:
        pass


def check_and_prepare(cfg, auto: bool = False) -> dict:
    """检查 +（需要时）下载暂存。auto=True 表示启动时的自动检查：用户关了自动更新就只提示不下载。"""
    s = settings(cfg)
    res = check_update(cfg)
    res["prepared"] = False
    res["auto"] = s["auto"]
    res["auto_prepare"] = True
    if not res.get("ok") or not res.get("has_update"):
        return res
    pend = pending_info()
    if pend and parse_version(str(pend.get("version"))) == parse_version(str(res.get("latest"))):
        res["prepared"] = True
        res["notes"] = res.get("notes") or pend.get("notes") or ""
        return res
    if auto and not s["auto"]:
        res["auto_prepare"] = False
        return res
    try:
        out = prepare_update(cfg, res)
        res["prepared"] = bool(out.get("prepared"))
        if out.get("latest"):
            res["latest"] = out["latest"]
        if out.get("notes"):
            res["notes"] = out["notes"]
        if out.get("error"):
            res["error"] = out["error"]
    except Exception as e:  # noqa: BLE001
        res["error"] = str(e)
        _log(f"准备更新失败：{e}")
    return res


# ------------------------------------------------------------ 应用更新


def _should_skip(rel: Path) -> bool:
    parts = rel.parts
    if not parts:
        return True
    if parts[0].lower() in SKIP_TOP:
        return True
    if any(p.lower() == "__pycache__" for p in parts):
        return True
    if any(fnmatch.fnmatch(parts[-1], pat) for pat in SKIP_FILE_PATTERNS):
        return True
    return False


def _apply_to(root: Path) -> dict:
    """把 STAGE_DIR 里的文件拷进 root；全成功才算数，中途出错回滚。"""
    stage_r = STAGE_DIR.resolve()
    root_r = root.resolve()
    backup = UPDATE_DIR / f"backup-{VERSION}"
    done: list[tuple[Path, Path | None]] = []
    updated = added = 0
    errors: list[str] = []

    def rollback() -> list[str]:
        roll_errors: list[str] = []
        for dest, bak in reversed(done):
            try:
                if bak is not None and bak.exists():
                    shutil.copy2(bak, dest)
                elif dest.exists():
                    dest.unlink()
            except Exception as e:  # noqa: BLE001
                roll_errors.append(f"{dest.name}: {e}")
        return roll_errors

    for src in sorted(stage_r.rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(stage_r)
        if _should_skip(rel):
            continue
        dest = root_r / rel
        try:
            dest.resolve().relative_to(root_r)
        except ValueError:
            errors.append(f"{rel}: 路径越界")
            break
        tmp = dest.with_name(dest.name + ".new")
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            bak: Path | None = None
            if dest.exists():
                bak = backup / rel
                bak.parent.mkdir(parents=True, exist_ok=True)
                if not bak.exists():
                    shutil.copy2(dest, bak)
            shutil.copy2(src, tmp)
            os.replace(tmp, dest)
            done.append((dest, bak))
            if bak is not None:
                updated += 1
            else:
                added += 1
        except Exception as e:  # noqa: BLE001
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
            errors.append(f"{rel}: {e}")
            break

    if errors:
        roll_errors = rollback()
        _log(f"应用 v{pending_info().get('version') if pending_info() else '?'} 失败，"
             + ("已回滚" if not roll_errors else "回滚也有异常")
             + "：" + "；".join(errors[:6]) + ("｜回滚异常：" + "；".join(roll_errors[:4]) if roll_errors else ""))
        return {"applied": False, "reason": "failed", "errors": errors, "rolled_back": not roll_errors}

    return {"applied": True, "updated": updated, "added": added, "errors": []}


def apply_pending(root: str | Path | None = None) -> dict:
    """run.py 启动时调用：静默应用暂存好的新版本。任何异常都不该拦住程序启动。

    成功后会把本进程里的版本号同步成新版本（app.version.VERSION 与 updater.VERSION），
    这样启动检查、界面显示都不会把刚装好的新版本当成旧版本再升级一次。
    """
    global VERSION
    target = Path(root) if root else ROOT
    cleanup_legacy(target)  # 改名前的旧文件（安装.bat）顺手清掉，无论这次有没有待应用的更新
    info = pending_info()
    if not info:
        return {"applied": False, "reason": "none"}
    ver = str(info.get("version") or "")
    from_ver = VERSION
    try:
        if not is_newer(ver, from_ver):
            _discard_stage()
            _log(f"忽略过期暂存 v{ver}（当前已是 v{from_ver}）")
            return {"applied": False, "reason": "stale", "version": ver}
        res = _apply_to(target)
        if res.get("applied"):
            _discard_stage()
            VERSION = ver
            try:
                _app_version.VERSION = ver
            except Exception:
                pass
            last = {"version": ver, "from": from_ver, "at": _now(),
                    "updated": res.get("updated", 0), "added": res.get("added", 0), "ok": True}
            try:
                LAST_FILE.write_text(json.dumps(last, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
            _log(f"更新完成：v{from_ver} → v{ver}（覆盖 {res.get('updated', 0)} 个文件，新增 {res.get('added', 0)} 个）")
            cleanup_legacy(target)
            return {"applied": True, "version": ver, "from": from_ver,
                    "updated": res.get("updated", 0), "added": res.get("added", 0)}
        # 失败：丢掉这次暂存，下次启动重新检查下载，避免反复重启
        _discard_stage()
        try:
            LAST_FILE.write_text(json.dumps(
                {"version": ver, "from": from_ver, "at": _now(), "ok": False, "errors": res.get("errors", [])[:8]},
                ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        return {"applied": False, "reason": "failed", "version": ver, "errors": res.get("errors", []),
                "rolled_back": bool(res.get("rolled_back", False))}
    except Exception as e:  # noqa: BLE001
        _log(f"应用更新异常：{e}")
        return {"applied": False, "reason": "error", "version": ver, "errors": [str(e)]}


# ------------------------------------------------------------ 重启完成更新


HELPER_CODE = '''# -*- coding: utf-8 -*-
"""自动更新助手：等旧进程退出后重新启动程序（run.py 启动时会应用暂存的新版本）。"""
import os
import subprocess
import sys
import time


def _wait_pid(pid, timeout_ms=30000):
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
        if h:
            k32.WaitForSingleObject(h, int(timeout_ms))
            k32.CloseHandle(h)
            return
    except Exception:
        pass
    time.sleep(2.0)


def main():
    pid = int(sys.argv[1])
    root = sys.argv[2]
    py = sys.argv[3]
    _wait_pid(pid)
    time.sleep(0.5)
    flags = 0
    if os.name == "nt":
        flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([py, os.path.join(root, "run.py")], cwd=root, creationflags=flags,
                     close_fds=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
'''


def restart_helper_path() -> Path:
    return UPDATE_DIR / HELPER_NAME


def restart_now() -> bool:
    """拉起重启助手后由调用方退出进程；助手会等本进程结束再打开新版本。"""
    if getattr(sys, "frozen", False):  # 打包成 exe 的场景不走这套源码重启
        _log("当前为打包运行，无法用源码助手重启")
        return False
    try:
        UPDATE_DIR.mkdir(parents=True, exist_ok=True)
        helper = restart_helper_path()
        helper.write_text(HELPER_CODE, encoding="utf-8")
        exe = sys.executable or "python"
        pyw = Path(exe).with_name("pythonw.exe")
        if pyw.exists() and "pythonw" not in Path(exe).name.lower():
            exe = str(pyw)
        flags = 0
        if os.name == "nt":
            flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        subprocess.Popen([exe, str(helper), str(os.getpid()), str(ROOT), sys.executable or "python"],
                         cwd=str(ROOT), creationflags=flags, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:  # noqa: BLE001
        _log(f"启动重启助手失败：{e}")
        return False
    _log("已启动重启助手，等旧进程退出后重新打开程序应用更新")
    return True


def state_text() -> str:
    pend = pending_info()
    if pend:
        return f"v{VERSION}（已就绪 v{pend.get('version')}，重启后生效）"
    return f"v{VERSION}"
