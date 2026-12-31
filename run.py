"""启动入口（pythonw run.py 即可，无黑框）。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:  # 上次下载好的新版本：进界面之前静默换上
    from app import updater

    updater.apply_pending()
    updater.cleanup_legacy()  # 改名前的旧文件（安装.bat）有新文件在就删掉
except Exception:
    pass

from app.main import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
