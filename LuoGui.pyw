"""洛龟 —— 双击启动入口（无控制台窗口）。

Windows 下双击本文件会用 pythonw 运行，不会出现黑色命令行窗口。
若需要看启动日志，请改用 python desktop.py。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from desktop import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())

