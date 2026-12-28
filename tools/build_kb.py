"""命令行建资料索引：python tools/build_kb.py [--force]"""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.kb import KB

if __name__ == "__main__":
    force = "--force" in sys.argv
    kb = KB()
    last = [0]
    def prog(msg):
        now = time.time()
        if now - last[0] > 1.0:
            last[0] = now
            print(msg, flush=True)
    st = kb.build(progress=prog, force=force)
    print("BUILD DONE:", {k: st[k] for k in ("files","docs_total","docs_indexed","chunks","size_gb","seconds")})
    print("by_year:", st["by_year"])
