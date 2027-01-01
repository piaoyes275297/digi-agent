"""资料库：把资料库目录的全部资料变成可检索、可引用的知识底座。

设计要点：
- 全量文件元数据（含照片/视频/压缩包）进 meta.json，任何文件都找得到；
- 文档类（docx/pdf/xlsx/xls/pptx/txt/csv/html）抽取正文切成 chunk，进 chunks.jsonl；
- 纯标准库 + 环境里已有的解析库（python-docx/PyMuPDF/openpyxl/xlrd/python-pptx），缺哪个就跳过哪个，不阻塞；
- 检索用 BM25（中文按 bigram + 单字，英文按词），标题/文件名命中加权；
- 增量重建：按 mtime/size 只重抽变化的文件。
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path

from .config import DEFAULT_KB_ROOT, DEFAULT_PERSONAL_KB_ROOT
from .logs import data_dir

log = logging.getLogger("kb")

KB_DIR = data_dir() / "kb"
META_PATH = KB_DIR / "meta.json"
CHUNK_PATH = KB_DIR / "chunks.jsonl"
STATS_PATH = KB_DIR / "stats.json"
TEXT_CACHE = KB_DIR / "text_cache.json"

LIB_LABELS = {"work": "工作资料库", "personal": "个人资料库"}


def lib_dir(name: str) -> Path:
    """每个资料库各自一套索引：工作资料库=data/kb，个人资料库=data/kb_personal，互不混库。"""
    return KB_DIR if (name or "work") == "work" else KB_DIR.parent / f"kb_{name}"

TEXT_EXTS = {".txt", ".md", ".csv", ".docx", ".pdf", ".xlsx", ".xls", ".pptx", ".html", ".htm"}
MEDIA_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".mp4", ".mp3", ".avi", ".mov", ".wav", ".swf", ".webp"}
SKIP_DIRS = {"$RECYCLE.BIN", "System Volume Information", ".git", "__pycache__", "node_modules"}
MAX_READ = 160  # 单个文件最多抽多少 KB 的原始字节（安全阀）

YEAR_RE = re.compile(r"(20[12]\d)\s*年")


def _norm_text(s: str) -> str:
    s = s.replace("\u3000", " ").replace("\xa0", " ").replace("\ufeff", "")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def xml_text(xml: str) -> str:
    xml = re.sub(r"</w:p>|</a:p>|</w:tr>", "\n", xml)
    xml = re.sub(r"</w:tc>|</a:tc>", " | ", xml)
    xml = re.sub(r"<w:tab[^>]*/>", " ", xml)
    xml = re.sub(r"<[^>]+>", "", xml)
    return _norm_text(xml)


def _read_docx(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as z:
            parts = [n for n in z.namelist()
                     if n == "word/document.xml" or n.startswith("word/header") or n.startswith("word/footer")]
            out = []
            for n in parts[:4]:
                out.append(xml_text(z.read(n).decode("utf-8", "replace")))
            return _norm_text("\n".join(out))
    except Exception as e:  # noqa: BLE001
        log.debug("docx fail %s: %s", path, e)
        return ""


def _read_pdf(path: Path) -> str:
    try:
        import fitz  # type: ignore
        if path.stat().st_size > 120 * 1024 * 1024:
            return ""
        doc = fitz.open(str(path))
        parts = []
        for i, page in enumerate(doc):
            if i >= 25 or sum(len(p) for p in parts) > 9000:
                break
            parts.append(page.get_text("text") or "")
        doc.close()
        return _norm_text("\n".join(parts))
    except Exception as e:  # noqa: BLE001
        log.debug("pdf fail %s: %s", path, e)
        return ""


def _read_xlsx(path: Path) -> str:
    try:
        import openpyxl  # type: ignore
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        out = []
        for ws in wb.worksheets[:6]:
            out.append(f"【工作表：{ws.title}】")
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= 45:
                    break
                cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
                if cells:
                    out.append(" | ".join(cells)[:400])
        wb.close()
        return _norm_text("\n".join(out))
    except Exception as e:  # noqa: BLE001
        log.debug("xlsx fail %s: %s", path, e)
        return ""


def _read_xls(path: Path) -> str:
    try:
        import xlrd  # type: ignore
        book = xlrd.open_workbook(str(path), on_demand=True)
        out = []
        for sh in book.sheets()[:6]:
            out.append(f"【工作表：{sh.name}】")
            for r in range(min(sh.nrows, 45)):
                cells = [str(c).strip() for c in sh.row_values(r) if str(c).strip()]
                if cells:
                    out.append(" | ".join(cells)[:400])
        return _norm_text("\n".join(out))
    except Exception as e:  # noqa: BLE001
        log.debug("xls fail %s: %s", path, e)
        return ""


def _read_pptx(path: Path) -> str:
    try:
        from pptx import Presentation  # type: ignore
        prs = Presentation(str(path))
        out = []
        for i, slide in enumerate(prs.slides):
            if i >= 20:
                break
            for shape in slide.shapes:
                if getattr(shape, "has_text_frame", False) and shape.text_frame.text.strip():
                    out.append(shape.text_frame.text.strip())
        return _norm_text("\n".join(out))
    except Exception as e:  # noqa: BLE001
        log.debug("pptx fail %s: %s", path, e)
        return ""


def _read_plain(path: Path) -> str:
    raw = path.read_bytes()[: MAX_READ * 1024]
    for enc in ("utf-8", "gb18030", "utf-16", "latin-1"):
        try:
            txt = raw.decode(enc)
            if enc == "utf-16" and "\x00" in txt:
                continue
            if enc == "latin-1" and sum(1 for c in txt[:400] if "\u4e00" <= c <= "\u9fff") == 0:
                continue
            return _norm_text(txt)
        except Exception:
            continue
    return ""


def _read_html(path: Path) -> str:
    raw = _read_plain(path)
    raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    return _norm_text(re.sub(r"<[^>]+>", " ", raw))


def extract_text(path: Path) -> str:
    ext = path.suffix.lower()
    try:
        if ext == ".docx":
            t = _read_docx(path)
        elif ext == ".pdf":
            t = _read_pdf(path)
        elif ext == ".xlsx":
            t = _read_xlsx(path)
        elif ext == ".xls":
            t = _read_xls(path)
        elif ext == ".pptx":
            t = _read_pptx(path)
        elif ext in (".html", ".htm"):
            t = _read_html(path)
        elif ext in (".txt", ".md", ".csv"):
            t = _read_plain(path)
        else:
            t = ""
    except Exception as e:  # noqa: BLE001
        log.debug("extract fail %s: %s", path, e)
        t = ""
    return _norm_text(t)[:14000]


def _year_of(rel: str) -> str:
    m = YEAR_RE.search(rel)
    if m:
        return m.group(1)
    m = re.match(r"(20[12]\d)", rel)
    if m:
        return m.group(1)
    return "其他"


def _cat_of(rel: str) -> str:
    parts = [p for p in rel.replace("\\", "/").split("/") if p]
    if len(parts) <= 1:
        return "根目录"
    top = re.sub(r"^20[12]\d\s*年?\s*", "", parts[0]).strip() or parts[0]
    if top != parts[0]:
        top = top[:12]
    else:
        top = parts[0][:14]
    if len(parts) >= 3:
        return f"{top}/{parts[1]}"[:40]
    return top[:24]


def _chunk_text(text: str, size: int = 460, overlap: int = 70) -> list[str]:
    text = _norm_text(text)
    if not text:
        return []
    paras = [p.strip() for p in text.split("\n") if p.strip()]
    chunks: list[str] = []
    cur = ""
    for p in paras:
        if len(p) > size:
            if cur:
                chunks.append(cur)
                cur = ""
            for i in range(0, len(p), size - overlap):
                chunks.append(p[i:i + size])
            continue
        if len(cur) + len(p) + 1 > size:
            chunks.append(cur)
            cur = cur[-overlap:] + "\n" + p if overlap and len(cur) > overlap else p
        else:
            cur = (cur + "\n" + p) if cur else p
    if cur:
        chunks.append(cur)
    return [c.strip() for c in chunks if len(c.strip()) >= 8]


# ---------------------------------------------------------------- 分词 / BM25

_ASCII_RE = re.compile(r"[a-zA-Z0-9_]+")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")


def tokenize(text: str) -> list[str]:
    """中文 bigram + 单字（单字权重靠 tf 自然体现），英文/数字整词小写。"""
    low = (text or "").lower()
    toks: list[str] = []
    for w in _ASCII_RE.findall(low):
        if len(w) >= 2:
            toks.append(w)
    for run in _CJK_RUN.findall(low):
        n = len(run)
        if n == 1:
            toks.append(run)
            continue
        for i in range(n - 1):
            toks.append(run[i:i + 2])
    return toks


def query_terms(query: str) -> list[str]:
    """查询词：bigram 为主，去掉纯虚词单字；同时保留英文词。"""
    stop = set("的了在是我你他她它们这那和与及或及等有请帮我把一下了吗呢吧啊么什么怎样如何哪些能可以关于一个这个那个进行开展有关")
    q = (query or "").lower()
    terms: list[str] = []
    for w in _ASCII_RE.findall(q):
        if len(w) >= 2:
            terms.append(w)
    for run in _CJK_RUN.findall(q):
        n = len(run)
        # 先按停用词切出实词片段
        segs = re.split("[" + "".join(stop) + "]", run)
        for seg in segs:
            if not seg:
                continue
            if len(seg) == 1:
                terms.append(seg)
            else:
                for i in range(len(seg) - 1):
                    terms.append(seg[i:i + 2])
    # 去重保序
    seen, out = set(), []
    for t in terms:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out[:24]


class KB:
    def __init__(self, config=None, name: str = "work"):
        if config is None:
            # 没传配置时读 data/config.json，保证默认根目录与「设置」里一致（不再硬编码默认盘符路径）
            try:
                from .config import Config
                config = Config()
            except Exception:
                config = None
        self.cfg = config
        self.name = name or "work"
        self.label = LIB_LABELS.get(self.name, self.name)
        self.is_personal = self.name != "work"
        if self.is_personal:
            raw = (config.get("kb.personal_root", DEFAULT_PERSONAL_KB_ROOT) if config else DEFAULT_PERSONAL_KB_ROOT) or ""
            raw = str(raw).strip().strip('"')
            self.root = Path(raw) if raw else None
        else:
            self.root = Path((config.get("kb.root", DEFAULT_KB_ROOT) if config else DEFAULT_KB_ROOT))
        d = lib_dir(self.name)
        self._meta_path = d / "meta.json"
        self._chunk_path = d / "chunks.jsonl"
        self._stats_path = d / "stats.json"
        self._cache_path = d / "text_cache.json"
        self.lock = threading.RLock()
        self.meta: list[dict] = []
        self.chunks: list[dict] = []
        self.stats_data: dict = {}
        self._postings: dict[str, list[int]] | None = None
        self._df: dict[str, int] = {}
        self._len: list[int] = []
        self._avg_len = 1.0
        self._loaded = False
        self.load()

    @property
    def available(self) -> bool:
        try:
            return bool(self.root is not None and str(self.root) and Path(self.root).exists())
        except Exception:
            return False

    # ------------------------------------------------------------ 持久化

    def load(self) -> None:
        with self.lock:
            if self._meta_path.exists():
                try:
                    self.meta = json.loads(self._meta_path.read_text(encoding="utf-8")).get("files", [])
                except Exception:
                    self.meta = []
            if self._stats_path.exists():
                try:
                    self.stats_data = json.loads(self._stats_path.read_text(encoding="utf-8"))
                except Exception:
                    self.stats_data = {}
            self.chunks = []
            if self._chunk_path.exists():
                try:
                    with self._chunk_path.open(encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if line:
                                self.chunks.append(json.loads(line))
                except Exception as e:  # noqa: BLE001
                    log.warning("chunks load fail: %s", e)
            self._postings = None
            self._loaded = True

    def _write(self, meta: list[dict], chunks: list[dict], stats: dict) -> None:
        self._meta_path.parent.mkdir(parents=True, exist_ok=True)
        self._meta_path.write_text(json.dumps({"files": meta}, ensure_ascii=False), encoding="utf-8")
        with self._chunk_path.open("w", encoding="utf-8") as f:
            for c in chunks:
                f.write(json.dumps(c, ensure_ascii=False) + "\n")
        self._stats_path.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
        self.meta, self.chunks, self.stats_data = meta, chunks, stats
        self._postings = None
        self._loaded = True

    # ------------------------------------------------------------ 建索引

    def scan_files(self, progress=None) -> list[dict]:
        root = self.root
        files: list[dict] = []
        if root is None or not root.exists():
            return files
        n = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            for fn in filenames:
                if fn.lower() in ("thumbs.db", "desktop.ini"):
                    continue
                p = Path(dirpath) / fn
                try:
                    st = p.stat()
                except Exception:
                    continue
                rel = str(p.relative_to(root)).replace("\\", "/")
                ext = p.suffix.lower()
                item = {
                    "rel": rel, "name": fn, "ext": ext, "size": st.st_size,
                    "mtime": int(st.st_mtime), "year": _year_of(rel), "cat": _cat_of(rel),
                }
                files.append(item)
                n += 1
                if progress and n % 400 == 0:
                    progress(f"已扫描 {n} 个文件…")
        files.sort(key=lambda x: x["rel"])
        return files

    def build(self, progress=None, force: bool = False) -> dict:
        """全量/增量重建。返回统计。"""
        t0 = time.time()
        if not self.available:
            # 根目录未配置或暂时打不开：不覆盖旧索引，只如实返回
            old = dict(self.stats_data or {})
            old.update({"lib": self.name, "label": self.label, "root": str(self.root or ""),
                        "available": False, "missing": True, "seconds": 0})
            if not old.get("files"):
                old.update({"files": 0, "docs_total": 0, "docs_indexed": 0, "chunks": 0, "size_gb": 0,
                            "by_year": {}, "by_ext": {}, "built_at": ""})
            return old
        files = self.scan_files(progress)
        for i, f in enumerate(files):
            f["id"] = i

        cache: dict = {}
        if self._cache_path.exists() and not force:
            try:
                cache = json.loads(self._cache_path.read_text(encoding="utf-8"))
            except Exception:
                cache = {}
        # 资料根目录换了 → 旧目录的文本缓存作废（rel 路径可能重名）
        if cache.get("__root__") != str(self.root):
            cache = {}

        chunks: list[dict] = []
        new_cache: dict = {}
        indexed = 0
        failed = 0
        total_docs = 0
        for i, f in enumerate(files):
            ext = f["ext"]
            if ext not in TEXT_EXTS:
                continue
            total_docs += 1
            key = f["rel"]
            sig = f"{f['size']}:{f['mtime']}"
            hit = cache.get(key)
            if hit and hit.get("sig") == sig:
                text, title = hit.get("text", ""), hit.get("title", "")
            else:
                p = self.root / key
                text = extract_text(p)
                title = ""
                # 标题：正文第一行（短）或文件名
                first = text.split("\n")[0].strip() if text else ""
                title = first[:60] if 4 <= len(first) <= 60 else Path(f["name"]).stem
                title = re.sub(r"\s+", " ", title)
            new_cache[key] = {"sig": sig, "text": text, "title": title}
            f["title"] = title
            f["chars"] = len(text)
            if len(text) >= 8:
                indexed += 1
                parts = _chunk_text(text)
                for j, ch in enumerate(parts):
                    chunks.append({
                        "doc": i, "rel": key, "name": f["name"], "year": f["year"],
                        "cat": f["cat"], "title": title, "c": j, "text": ch,
                    })
            if progress and (i + 1) % 60 == 0:
                progress(f"解析文档 {i + 1}/{len(files)} · 已入库 {indexed} 篇")

        try:
            self._meta_path.parent.mkdir(parents=True, exist_ok=True)
            new_cache["__root__"] = str(self.root)
            self._cache_path.write_text(json.dumps(new_cache, ensure_ascii=False), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            log.warning("text cache write fail: %s", e)

        by_year: Counter = Counter(f["year"] for f in files)
        by_ext: Counter = Counter(f["ext"] or "无后缀" for f in files)
        total_size = sum(f["size"] for f in files)
        stats = {
            "lib": self.name, "label": self.label,
            "root": str(self.root), "built_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "files": len(files), "docs_total": total_docs, "docs_indexed": indexed,
            "chunks": len(chunks), "size_gb": round(total_size / 2 ** 30, 1),
            "by_year": dict(by_year.most_common()), "by_ext": dict(by_ext.most_common(12)),
            "seconds": round(time.time() - t0, 1),
        }
        with self.lock:
            self._write(files, chunks, stats)
        return stats

    # ------------------------------------------------------------ 检索

    def _ensure_index(self) -> None:
        if self._postings is not None:
            return
        with self.lock:
            if self._postings is not None:
                return
            postings: dict[str, list[int]] = {}
            df: dict[str, int] = {}
            lens: list[int] = []
            for idx, c in enumerate(self.chunks):
                toks = tokenize((c.get("title", "") + " ") * 2 + c.get("text", ""))
                lens.append(max(1, len(toks)))
                tf = Counter(toks)
                for t, n in tf.items():
                    postings.setdefault(t, []).append(idx)
                    df[t] = df.get(t, 0) + 1
            self._postings, self._df, self._len = postings, df, lens
            self._avg_len = (sum(lens) / len(lens)) if lens else 1.0

    def search(self, query: str, year: str | None = None, cat: str | None = None,
               ext: str | None = None, top_k: int = 8,
               name_any: tuple[str, ...] | list[str] | None = None) -> list[dict]:
        self._ensure_index()
        terms = query_terms(query)
        if not terms or not self.chunks:
            return []
        N = len(self.chunks)
        k1, b = 1.5, 0.75
        postings, df, lens = self._postings, self._df, self._len
        qyear = None
        ym = YEAR_RE.search(query or "")
        if ym:
            qyear = ym.group(1)
        # 候选集：按词取并集再打分（比全量扫快得多）
        scores: dict[int, float] = {}
        for t in terms:
            plist = postings.get(t)
            if not plist:
                continue
            idf = math.log(1 + (N - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5))
            for idx in plist:
                c = self.chunks[idx]
                if year and c.get("year") != year:
                    continue
                if cat and cat not in (c.get("cat") or ""):
                    continue
                if ext and not (c.get("name") or "").lower().endswith(ext.lower()):
                    continue
                if name_any and not any(k in (c.get("name") or "") for k in name_any):
                    continue
                tf = 1.0
                # 出现次数（近似：按长度和词长估，真实 tf 影响有限）
                # 用 text.count 精确算更公平
                tf = (c.get("title", "") + " " + c.get("text", "")).lower().count(t)
                if not tf:
                    continue
                dl = lens[idx]
                s = idf * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * dl / self._avg_len))
                if t in (c.get("title") or "").lower() or t in (c.get("name") or "").lower():
                    s *= 1.7
                if qyear and c.get("year") == qyear:
                    s *= 1.45
                scores[idx] = scores.get(idx, 0.0) + s
        if not scores:
            return []
        # 文档级去重：同一文档最多 2 段；完全相同的段落只留一次
        hits: list[dict] = []
        per_doc: Counter = Counter()
        seen_text: set = set()
        for idx, s in sorted(scores.items(), key=lambda kv: -kv[1]):
            c = self.chunks[idx]
            sig = c["text"][:120]
            if sig in seen_text:
                continue
            if per_doc[c["rel"]] >= 2:
                continue
            seen_text.add(sig)
            per_doc[c["rel"]] += 1
            hits.append({
                "rel": c["rel"], "name": c["name"], "lib": self.name,
                "path": str(self.root / c["rel"]) if self.root is not None else c["rel"],
                "year": c.get("year", ""), "cat": c.get("cat", ""), "title": c.get("title", ""),
                "score": round(s, 3), "text": c["text"], "snippet": self._snippet(c["text"], terms),
            })
            if len(hits) >= top_k:
                break
        return hits

    @staticmethod
    def _snippet(text: str, terms: list[str], width: int = 150) -> str:
        low = text.lower()
        pos = -1
        for t in terms:
            p = low.find(t)
            if p >= 0 and (pos < 0 or p < pos):
                pos = p
        if pos < 0:
            return text[:width].replace("\n", " ") + ("…" if len(text) > width else "")
        start = max(0, pos - 36)
        end = min(len(text), start + width)
        return ("…" if start > 0 else "") + text[start:end].replace("\n", " ") + ("…" if end < len(text) else "")

    def find_files(self, keyword: str, year: str | None = None, limit: int = 30) -> list[dict]:
        """按文件名/路径找任意文件（含照片、视频、压缩包）。"""
        kw = (keyword or "").strip().lower()
        if not kw:
            return []
        parts = [p for p in re.split(r"[\s/\\]+", kw) if p]
        out = []
        for f in self.meta:
            if year and f.get("year") != year:
                continue
            hay = f["rel"].lower()
            if all(p in hay for p in parts):
                out.append(f)
                if len(out) >= limit:
                    break
        return out

    def doc_text(self, rel: str, max_chars: int = 9000) -> str:
        parts = [c["text"] for c in self.chunks if c["rel"] == rel]
        if parts:
            return "\n".join(parts)[:max_chars]
        if self.root is None:
            return ""
        p = self.root / rel
        if p.exists() and p.suffix.lower() in TEXT_EXTS:
            return extract_text(p)[:max_chars]
        return ""

    def recent(self, limit: int = 8) -> list[dict]:
        files = [f for f in self.meta if f["ext"] not in (".lnk",)]
        files.sort(key=lambda f: f["mtime"], reverse=True)
        return files[:limit]

    def stats(self) -> dict:
        base = {"lib": self.name, "label": self.label, "root": str(self.root or ""), "available": self.available}
        if not self.stats_data:
            out = {"files": len(self.meta), "docs_indexed": len({c["rel"] for c in self.chunks}),
                   "chunks": len(self.chunks), "by_year": {}}
            out.update(base)
            return out
        out = dict(self.stats_data)
        out.update(base)
        return out

    # ------------------------------------------------------------ 问答（离线抽取式）

    def context_block(self, query: str, top_k: int = 5, max_chars: int = 3200) -> tuple[str, list[dict]]:
        hits = self.search(query, top_k=top_k)
        if not hits:
            return "", []
        blocks = []
        used = 0
        tag = "个人资料" if self.is_personal else "资料"
        for i, h in enumerate(hits):
            body = h["text"].strip().replace("\n", " ")
            block = f"[{tag}{i + 1}]《{h['name']}》（{h['year']} · {h['cat']}）\n{body[:680]}"
            if used + len(block) > max_chars:
                break
            blocks.append(block)
            used += len(block)
        return "\n\n".join(blocks), hits

    def answer(self, question: str, top_k: int = 5) -> tuple[str, list[dict]]:
        """没有大模型时的本地问答：检索 → 抽取关键句 → 附来源。"""
        hits = self.search(question, top_k=top_k)
        if not hits:
            kw = re.sub(r"(请问|帮我|查一下|查查|找一下|资料|关于|有哪些|是什么|怎么样)", "", question).strip()
            files = self.find_files(kw, limit=8) if kw else []
            if files:
                lines = [f"{self.label}里没有直接讲到这个的正文，但找到了这些相关文件："]
                for f in files:
                    lines.append(f"• {f['name']}（{f['year']} · {f['cat']}）")
                return "\n".join(lines), []
            return f"{self.label}里没找到相关的内容。换个关键词，或者告诉我年份/部门/活动名，我再翻一遍。", []
        terms = query_terms(question)
        result_intent = any(k in question for k in ("情况", "怎么样", "多少", "进展", "成果", "成绩", "做了", "完成", "总结", "亮点", "数据"))
        duty_intent = any(k in question for k in ("职责", "分工", "谁负责", "人员", "谁"))
        if not hits:
            return f"{self.label}里没找到相关的内容。换个关键词，或者告诉我年份/部门/活动名，我再翻一遍。", []
        if result_intent:
            extra = self.search(question, top_k=6, name_any=("总结", "报告", "汇总", "名单", "统计", "流水", "情况", "计划"))
            if extra:
                seen_rel = {h["rel"] for h in extra}
                hits = extra + [h for h in hits if h["rel"] not in seen_rel]
        if duty_intent:
            extra = self.search(question, top_k=4, name_any=("职责", "分工", "一览表"))
            if extra:
                seen_rel = {h["rel"] for h in extra}
                hits = extra + [h for h in hits if h["rel"] not in seen_rel]
        ym = YEAR_RE.search(question or "")
        qyear = ym.group(1) if ym else None
        cands: list[tuple[float, str, str]] = []
        seen: set = set()
        result_intent = any(k in question for k in ("情况", "怎么样", "多少", "进展", "成果", "成绩", "做了", "完成", "总结", "亮点", "数据"))
        duty_intent = any(k in question for k in ("职责", "分工", "谁负责", "人员", "谁"))
        for h in hits[:8]:
            prior = 0.0
            nm = h["name"]
            if result_intent:
                if any(k in nm for k in ("总结", "报告", "汇总", "名单", "统计", "流水", "纪要", "情况")):
                    prior += 3.0
                if any(k in nm for k in ("通知", "函", "指南", "模板", "模版", "方案", "标准", "评价指标")):
                    prior -= 1.8
            if duty_intent and any(k in nm for k in ("职责", "分工", "一览表")):
                prior += 4.0
            for sent in re.split(r"(?<=[。！？!?；;])", h["text"].replace("\n", " ")):
                s = sent.strip()
                if len(s) < 12 or len(s) > 160 or s in seen:
                    continue
                if s.startswith(("附件", "目录", "附表", "序号", "姓名", "说明：", "注：")):
                    continue
                covered = sum(1 for t in terms if t in s)
                if covered < 1:
                    continue
                score = covered / max(3.0, len(terms)) * 10
                if any(ch.isdigit() for ch in s):
                    score += 1.2
                if qyear and qyear in s:
                    score += 1.5
                if 18 <= len(s) <= 110:
                    score += 0.8
                if s.endswith(("。", "；", "！", "？")):
                    score += 0.4
                score += min(h["score"], 40) / 40.0 + prior
                seen.add(s)
                cands.append((score, s, h["name"]))
        cands.sort(key=lambda x: -x[0])
        lines = []
        if cands:
            lines.append(f"根据{self.label}，相关情况如下：")
            for _, s, src in cands[:4]:
                lines.append(f"• {s}（来源：{src}）")
        else:
            top = hits[0]
            lines.append(f"{self.label}里最相关的是《{top['name']}》，内容提到：{top['snippet']}")
        lines.append("")
        lines.append("参考来源：")
        for i, h in enumerate(hits[:3]):
            lines.append(f"[{i + 1}] {h['name']} · {h['year']} · {h['cat']}")
        return "\n".join(lines), hits


def default_kb(config=None) -> KB:
    return KB(config)


def default_personal_kb(config=None) -> KB:
    return KB(config, "personal")
