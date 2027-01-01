"""命令行建资料索引：python tools/build_kb.py [--force] [--lib all|work|personal]

按「设置 → 资料库（工作 / 个人）」里配置的文件夹（data/config.json 的 kb.root / kb.personal_root）
重建索引，与界面右键「重建资料索引（工作 + 个人）」走同一套逻辑：
- 工作资料库、已配置的个人资料库各建各的索引（data/kb、data/kb_personal），互不混库；
- 默认增量（按 mtime/size 只重解析有变化的文件），--force 全量重抽正文；
- 文件夹没配置或不存在时不动现有索引，并明确报出来（退出码非 0）。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.config import Config  # noqa: E402
from app.kb import KB  # noqa: E402

_last = [0.0]


def prog(msg):
    now = time.time()
    if now - _last[0] > 1.0:
        _last[0] = now
        print(msg, flush=True)


def build_one(cfg, lib, force=False):
    """建一个库的索引。返回 (rc, 统计)：0 成功；1 未配置（个人库留空）；2 配置了但文件夹不存在。"""
    kb = KB(cfg, lib)
    root = str(kb.root or "").strip()
    print(f"== {kb.label}：{root or '（未配置）'}", flush=True)
    if not root:
        print("   未配置（个人资料文件夹留空 = 暂不启用），跳过。", flush=True)
        return 1, {}
    if not kb.available:
        print(f"   跳过：文件夹不存在：{root}（现有索引未改动；请检查路径 / 盘符 / 网络）", flush=True)
        return 2, {}
    st = kb.build(progress=prog, force=force)
    print(f"   完成：{st.get('files', 0)} 份文件，正文 {st.get('docs_indexed', 0)} 篇 / 文档 {st.get('docs_total', 0)} 篇，"
          f"{st.get('chunks', 0)} 个段落，{st.get('size_gb', 0)} GB，用时 {st.get('seconds', 0)} 秒", flush=True)
    print(f"   索引：{kb._stats_path}", flush=True)
    return 0, st


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    force = "--force" in argv
    lib = "all"
    for i, a in enumerate(argv):
        if a == "--lib" and i + 1 < len(argv):
            lib = argv[i + 1].strip().lower()
    if lib not in ("all", "work", "personal"):
        print("用法：python tools/build_kb.py [--force] [--lib all|work|personal]")
        return 64
    cfg = Config()
    print(f"配置文件：{cfg.path}", flush=True)
    libs = ["work", "personal"] if lib == "all" else [lib]
    bad = 0
    for name in libs:
        rc, _st = build_one(cfg, name, force=force)
        if rc == 2 or (rc == 1 and (name == "work" or lib == "personal")):
            bad = 1
    if bad:
        print("BUILD FAILED：有资料文件夹未配置或不存在，没有按它重建（见上）。", flush=True)
        return 2
    print("BUILD DONE：已按设置里的资料文件夹重建索引。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
