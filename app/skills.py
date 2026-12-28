"""技能（Skills）：让数字员工「学会」新活儿的可安装技能包。

一个技能就是一个文件夹，里面至少有一份 SKILL.md：

    my-skill/
      SKILL.md            # 必需：开头可用 --- 包住 name / description / version / author
      references/...      # 可选：模板、参考文档
      scripts/...         # 可选：脚本，按技能步骤用 run_command 执行

安装后的副本放在 data/skills/<id>/，启用状态记在 data/skills.json。
启用技能的「名称 + 说明」会注入系统提示词；任务命中某个技能时，
数字员工先用 read_skill 读完整步骤，再照做（配套文件用 read_skill_file 读）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

from .logs import data_dir

SKILLS_DIR = data_dir() / "skills"
STATE_FILE = data_dir() / "skills.json"

MAX_DOWNLOAD = 40 * 1024 * 1024      # 下载上限 40 MB
MAX_EXTRACT = 120 * 1024 * 1024      # 解压后上限 120 MB
MAX_FILES = 800                      # 单个技能包文件数上限
MAX_SKILL_MD = 400_000               # SKILL.md 读取上限
MAX_DESC = 160                       # 注入提示词的说明截断长度
MAX_BODY = 9000                      # read_skill 返回上限
MAX_FILE_CHARS = 8000                # read_skill_file 返回上限
MAX_PROMPT_SKILLS = 30               # 注入提示词的技能数上限
MAX_PROMPT_CHARS = 2400              # 注入提示词的技能块总长度上限

_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".git", ".svn", ".DS_Store",
                                 "Thumbs.db", "desktop.ini", ".idea", ".vscode")
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
             *(f"LPT{i}" for i in range(1, 10))}
_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


class SkillError(Exception):
    """装不上 / 读不了；message 直接拿给人看。"""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_dir() -> Path:
    SKILLS_DIR.mkdir(parents=True, exist_ok=True)
    return SKILLS_DIR


def _decode(raw: bytes) -> str:
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8", "replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", "replace")


def _read_text(p: Path, limit: int = MAX_SKILL_MD) -> str:
    try:
        raw = p.read_bytes()[:limit]
    except OSError as e:
        raise SkillError(f"读不了 {p.name}：{e}") from e
    return _decode(raw)


def _clean_source(source: str) -> str:
    s = (source or "").strip().strip('"').strip("'")
    if s.lower().startswith("file:///"):
        s = s[8:]
    elif s.lower().startswith("file://"):
        s = s[7:]
    return s


def parse_front_matter(text: str) -> tuple[dict, str]:
    """解析 SKILL.md 开头简单的 YAML front matter（只支持 key: value 单行）。"""
    meta: dict[str, str] = {}
    s = text.lstrip("\ufeff")
    lines = s.splitlines()
    if lines and lines[0].strip() == "---":
        end = None
        for i in range(1, min(len(lines), 120)):
            if lines[i].strip() in ("---", "..."):
                end = i
                break
        if end is not None:
            for line in lines[1:end]:
                if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
                    continue
                k, v = line.split(":", 1)
                k = k.strip().lower()
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                meta[k] = v
            return meta, "\n".join(lines[end + 1:]).strip()
    return meta, s.strip()


def _first_line(text: str) -> str:
    for line in text.splitlines():
        t = line.strip().lstrip("#").strip()
        if t:
            return t
    return ""


def _make_id(name: str, fallback: str = "skill") -> str:
    s = _BAD_CHARS.sub("-", (name or "").strip())
    s = re.sub(r"\s+", "-", s).strip(" .-")
    if not s:
        s = fallback or "skill"
    s = s[:48].rstrip(" .-") or "skill"
    if s.upper() in _RESERVED:
        s += "-skill"
    return s


def _read_meta(skill_dir: Path) -> dict:
    md = skill_dir / "SKILL.md"
    if not md.is_file():
        raise SkillError("技能目录里没有 SKILL.md。")
    meta, body = parse_front_matter(_read_text(md))
    name = (meta.get("name") or "").strip() or skill_dir.name
    desc = (meta.get("description") or "").strip() or _first_line(body)
    if not body:
        raise SkillError("SKILL.md 只有标题没有正文，至少要写清楚这个技能要怎么做。")
    return {
        "name": name,
        "description": " ".join(desc.split())[:400],
        "version": (meta.get("version") or "").strip(),
        "author": (meta.get("author") or "").strip(),
        "body": body,
        "meta": meta,
    }


def _skill_files(root: Path, limit: int = 80) -> list[str]:
    out: list[str] = []
    for dp, dns, fns in os.walk(root, followlinks=False):
        dns[:] = sorted(d for d in dns if not d.startswith(".") and d != "__pycache__")
        for fn in sorted(fns):
            if fn.startswith("."):
                continue
            out.append((Path(dp) / fn).relative_to(root).as_posix())
            if len(out) >= limit:
                return out
    return out


# ---------------------------------------------------------------- 状态文件

def _load_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("skills"), dict):
            return data["skills"]
    except Exception:
        pass
    return {}


def _save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "updated_at": _now(), "skills": state}
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


# ---------------------------------------------------------------- 查询

def scan() -> list[dict]:
    """扫描 data/skills 下所有技能（含停用的）。SKILL.md 坏了的也会列出来并带 error。"""
    state = _load_state()
    items: list[dict] = []
    if not SKILLS_DIR.is_dir():
        return items
    for d in sorted(SKILLS_DIR.iterdir(), key=lambda x: x.name.lower()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        if not (d / "SKILL.md").is_file():
            continue
        err = ""
        try:
            meta = _read_meta(d)
        except Exception as e:  # noqa: BLE001
            meta = {"name": d.name, "description": "", "version": "", "author": "", "body": "", "meta": {}}
            err = str(e)
        st = state.get(d.name) or {}
        items.append({
            "id": d.name,
            "name": meta["name"],
            "description": meta["description"],
            "version": meta["version"],
            "author": meta["author"],
            "path": d,
            "enabled": bool(st.get("enabled", True)),
            "installed_at": st.get("installed_at", ""),
            "updated_at": st.get("updated_at", ""),
            "source": st.get("source", ""),
            "error": err,
        })
    return items


def find(name: str) -> dict | None:
    key = (name or "").strip().strip("「」\"'“”《》").strip()
    if not key:
        return None
    items = scan()
    kl = key.casefold()
    for s in items:
        if s["id"].casefold() == kl or s["name"].casefold() == kl:
            return s
    for s in items:
        if kl in s["name"].casefold() or kl in s["id"].casefold():
            return s
    return None


def _require(name: str) -> dict:
    s = find(name)
    if s is None:
        have = "、".join(x["name"] for x in scan()) or "（暂无）"
        raise SkillError(f"没找到技能「{(name or '').strip()}」。已安装的技能：{have}。")
    return s


def summary_text(include_disabled: bool = True) -> str:
    items = scan()
    if not items:
        return ("还没有安装技能。可以在「设置 → 技能」里安装 zip 或文件夹，"
                "或者对我说「安装技能 D:\\路径\\xxx.zip」。")
    shown = items if include_disabled else [s for s in items if s["enabled"]]
    if not shown:
        return f"装了 {len(items)} 个技能，但目前都停用了。可以让我「启用技能 名称」。"
    off = len(items) - sum(1 for s in items if s["enabled"])
    head = f"已安装 {len(items)} 个技能" + (f"（{off} 个已停用）" if off else "") + "："
    lines = [head]
    for i, s in enumerate(shown, 1):
        flags = []
        if not s["enabled"]:
            flags.append("已停用")
        if s.get("version"):
            flags.append("v" + s["version"])
        if s.get("error"):
            flags.append("SKILL.md 有问题")
        tail = f"［{'，'.join(flags)}］" if flags else ""
        desc = s.get("description") or ""
        fm = f" — {desc[:140]}" if desc else ""
        lines.append(f"{i}. {s['name']}（id: {s['id']}）{tail}{fm}")
    lines.append("读步骤用 read_skill(name)，配套文件用 read_skill_file(name, path)；"
                 "启用/停用 set_skill_enabled，卸载 uninstall_skill。")
    return "\n".join(lines)


def prompt_block(max_skills: int = MAX_PROMPT_SKILLS, max_total: int = MAX_PROMPT_CHARS) -> str:
    """给系统提示词用的技能清单（只含已启用且 SKILL.md 正常的）。"""
    items = [s for s in scan() if s["enabled"] and not s.get("error")]
    if not items:
        return ""
    lines = [
        "【已安装技能（Skills）】",
        "用户的任务命中下面某个技能时，先调用 read_skill 读取它的完整步骤，再严格按步骤执行；"
        "配套模板/文档用 read_skill_file 读，需要跑脚本时按技能目录里的路径用 run_command。"
        "不要凭空猜技能内容；没装对口技能就按平常的方式做。",
    ]
    used = 0
    for s in items[:max_skills]:
        desc = " ".join((s["description"] or "").split())[:MAX_DESC]
        line = f"- {s['name']}（id: {s['id']}）" + (f"：{desc}" if desc else "")
        if used + len(line) > max_total:
            lines.append("…（技能较多，其余请用 list_skills 查看）")
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines)


def read_skill(name: str, max_chars: int = MAX_BODY) -> str:
    s = _require(name)
    d = Path(s["path"])
    meta, body = parse_front_matter(_read_text(d / "SKILL.md"))
    files = _skill_files(d)
    lines = [f"技能：{s['name']}（id: {s['id']}）"]
    if s.get("version"):
        lines.append(f"版本：{s['version']}")
    if s.get("description"):
        lines.append(f"说明：{s['description']}")
    lines.append(f"目录：{d}")
    if files:
        lines.append("配套文件（用 read_skill_file(name, path) 读；脚本可按步骤用 run_command 在技能目录里执行）：")
        lines.extend(f"- {f}" for f in files)
    else:
        lines.append("配套文件：无")
    lines.extend(["", "--- SKILL.md 正文 ---", body or "（没有正文）"])
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = out[:max_chars] + "\n…（技能说明太长已截断，剩余部分可用 read_skill_file 读 SKILL.md）"
    return out


def read_skill_file(name: str, relpath: str, max_chars: int = MAX_FILE_CHARS) -> str:
    s = _require(name)
    root = Path(s["path"]).resolve()
    rel = (relpath or "").strip().strip('"').replace("\\", "/").lstrip("/")
    if not rel:
        raise SkillError("要读哪个文件？path 填 read_skill 里列出的相对路径，比如 references/模板.md。")
    p = (root / rel).resolve()
    if root not in p.parents:
        raise SkillError("只能读技能目录里面的文件。")
    if not p.is_file():
        files = _skill_files(root)
        more = "现有文件：" + "、".join(files[:20]) if files else ""
        raise SkillError(f"技能里没有这个文件：{rel}。" + more)
    try:
        raw = p.read_bytes()[:400_000]
    except OSError as e:
        raise SkillError(f"读不了 {rel}：{e}") from e
    if b"\x00" in raw[:2048]:
        raise SkillError("这是二进制文件，读不了文本；可以让数字员工按技能步骤用 run_command 调用它。")
    text = _decode(raw)
    note = ""
    if len(text) > max_chars:
        text = text[:max_chars]
        note = f"\n…（已截断，只显示前 {max_chars} 字）"
    return f"[{s['id']}/{rel}]\n{text}{note}"


# ---------------------------------------------------------------- 安装 / 卸载 / 启停

def _extract_zip(zpath: Path, dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    try:
        zf = zipfile.ZipFile(zpath)
    except (zipfile.BadZipFile, OSError) as e:
        raise SkillError("这个 zip 打不开，可能不是有效的压缩包。") from e
    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if not infos:
            raise SkillError("压缩包是空的。")
        if len(infos) > MAX_FILES:
            raise SkillError(f"压缩包里的文件太多（{len(infos)} 个），最多 {MAX_FILES} 个。")
        total = sum(i.file_size for i in infos)
        if total > MAX_EXTRACT:
            raise SkillError(f"解压后太大了（约 {total / 1048576:.0f} MB），最多 {MAX_EXTRACT // 1048576} MB。")
        dest_r = dest.resolve()
        for info in infos:
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise SkillError("压缩包里有非法路径（绝对路径），拒绝安装。")
            parts = [x for x in name.split("/") if x not in ("", ".")]
            if any(x == ".." for x in parts):
                raise SkillError("压缩包里有非法路径（../），拒绝安装。")
            if not parts or parts[0] == "__MACOSX" or parts[-1] == ".DS_Store":
                continue
            target = (dest / Path(*parts)).resolve()
            if dest_r not in target.parents:
                raise SkillError("压缩包里有非法路径，拒绝安装。")
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with zf.open(info) as srcf, open(target, "wb") as outf:
                    shutil.copyfileobj(srcf, outf, length=256 * 1024)
            except Exception as e:  # noqa: BLE001
                raise SkillError(f"解压 {name} 失败：{e}") from e
    return dest


def _download(url: str, tmp_root: Path) -> Path:
    out = tmp_root / "download.zip"
    req = urllib.request.Request(url, headers={"User-Agent": "digi-skills/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            total = 0
            with open(out, "wb") as f:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_DOWNLOAD:
                        raise SkillError(f"技能包太大（超过 {MAX_DOWNLOAD // 1048576} MB），不下载了。")
                    f.write(chunk)
    except SkillError:
        raise
    except Exception as e:  # noqa: BLE001
        raise SkillError(f"下载失败：{e}") from e
    if out.stat().st_size == 0:
        raise SkillError("下载回来是空文件，检查一下网址。")
    if not zipfile.is_zipfile(out):
        raise SkillError("下载回来的不是 zip 压缩包。请给 zip 的直链，例如 GitHub 仓库的 /archive/refs/heads/main.zip。")
    return out


def _locate_skill_root(stage: Path) -> Path:
    """在解压/选择的文件夹里找技能根目录（含 SKILL.md 的那层，最多往下 3 层）。"""
    if (stage / "SKILL.md").is_file():
        return stage
    found: list[tuple[int, Path]] = []
    for dp, dns, fns in os.walk(stage, followlinks=False):
        dns[:] = sorted(d for d in dns if not d.startswith(".") and d not in ("__MACOSX", "node_modules"))
        if "SKILL.md" in fns:
            rel = Path(dp).relative_to(stage)
            if len(rel.parts) <= 3:
                found.append((len(rel.parts), Path(dp)))
    if not found:
        raise SkillError("没找到 SKILL.md。技能包根目录（或里面一层文件夹）必须有 SKILL.md，写明技能名称、说明和步骤。")
    found.sort(key=lambda x: (x[0], str(x[1])))
    depth = found[0][0]
    best = [p for d, p in found if d == depth]
    if len(best) > 1:
        names = "、".join(p.relative_to(stage).as_posix() for p in best[:5])
        raise SkillError(f"技能包里找到了多份 SKILL.md（{names}），一个包只能装一个技能，请分开打包。")
    return best[0]


def install(source: str, enabled: bool = True) -> dict:
    """安装技能：source 支持本地 zip、本地文件夹、http(s) 的 zip 直链；同名技能会被更新。"""
    src = _clean_source(source)
    if not src:
        raise SkillError("要装哪个技能？告诉我 zip 路径、技能文件夹路径，或者 zip 的下载网址。")
    is_url = bool(re.match(r"^https?://", src, re.I))
    tmp_root = Path(tempfile.mkdtemp(prefix="skill_install_"))
    try:
        if is_url:
            zpath = _download(src, tmp_root)
            stage = _extract_zip(zpath, tmp_root / "unpacked")
            origin = src
        else:
            p = Path(os.path.expandvars(os.path.expanduser(src)))
            if not p.exists():
                raise SkillError(f"找不到这个路径：{src}")
            if p.is_dir():
                stage = p.resolve()
                origin = str(stage)
            elif p.is_file():
                if p.suffix.lower() != ".zip":
                    raise SkillError("只支持 .zip 技能包或技能文件夹（文件夹里要有 SKILL.md）。")
                stage = _extract_zip(p, tmp_root / "unpacked")
                origin = str(p.resolve())
            else:
                raise SkillError("只能安装 zip 文件或技能文件夹。")

        skill_root = _locate_skill_root(stage)
        meta = _read_meta(skill_root)
        sid = _make_id(meta["name"] or skill_root.name, fallback=skill_root.name)

        ensure_dir()
        dest = SKILLS_DIR / sid
        replaced = False
        for d in SKILLS_DIR.iterdir():
            if d.is_dir() and not d.name.startswith(".") and d.name.casefold() == sid.casefold():
                dest = d
                replaced = True
                break
        if dest.exists() and not dest.is_dir():
            raise SkillError(f"data/skills 下已有同名文件「{dest.name}」，装不了。")

        # 先拷到隐藏的临时目录，再替换，避免装到一半把旧版本弄坏
        staging = SKILLS_DIR / f".installing-{sid}"
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        try:
            shutil.copytree(skill_root, staging, ignore=_IGNORE)
        except Exception as e:  # noqa: BLE001
            shutil.rmtree(staging, ignore_errors=True)
            raise SkillError(f"复制技能文件失败：{e}") from e
        if dest.exists():
            try:
                shutil.rmtree(dest)
            except Exception as e:  # noqa: BLE001
                shutil.rmtree(staging, ignore_errors=True)
                raise SkillError(f"旧版本删不掉（可能被占用）：{e}") from e
        try:
            os.replace(staging, dest)
        except Exception as e:  # noqa: BLE001
            shutil.rmtree(staging, ignore_errors=True)
            raise SkillError(f"写入技能目录失败：{e}") from e

        state = _load_state()
        # 清理已不存在的技能状态
        for k in [k for k in state if not (SKILLS_DIR / k).is_dir()]:
            state.pop(k, None)
        prev = state.get(dest.name) or {}
        ent = {
            "enabled": bool(prev.get("enabled", True)) if replaced else bool(enabled),
            "installed_at": prev.get("installed_at") or _now(),
            "updated_at": _now(),
            "source": origin,
            "name": meta["name"],
            "version": meta["version"],
        }
        state[dest.name] = ent
        _save_state(state)
        return {
            "id": dest.name,
            "name": meta["name"],
            "description": meta["description"],
            "version": meta["version"],
            "path": str(dest),
            "replaced": replaced,
            "enabled": ent["enabled"],
            "files": len(_skill_files(dest)),
        }
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def uninstall(name: str) -> dict:
    s = _require(name)
    root = SKILLS_DIR.resolve()
    target = Path(s["path"]).resolve()
    if root not in target.parents:
        raise SkillError("技能目录不在 data/skills 下，拒绝删除（安全保护）。")
    try:
        shutil.rmtree(target)
    except Exception as e:  # noqa: BLE001
        raise SkillError(f"删除失败（文件被占用？）：{e}") from e
    state = _load_state()
    state.pop(s["id"], None)
    _save_state(state)
    return s


def set_enabled(name: str, enabled: bool) -> dict:
    s = _require(name)
    state = _load_state()
    ent = state.get(s["id"]) or {
        "installed_at": s.get("installed_at", ""),
        "source": s.get("source", ""),
    }
    ent["enabled"] = bool(enabled)
    ent["updated_at"] = _now()
    ent.setdefault("name", s["name"])
    state[s["id"]] = ent
    _save_state(state)
    return {**s, "enabled": bool(enabled)}
