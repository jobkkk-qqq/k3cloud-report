import sys
from pathlib import Path

if getattr(sys, "frozen", False):
    # PyInstaller 打包运行：数据目录放在可执行程序同目录，静态资源从打包临时目录读取
    BASE_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    STATIC_DIR = RESOURCE_DIR / "app" / "static"
else:
    BASE_DIR = Path(__file__).resolve().parent.parent
    STATIC_DIR = Path(__file__).resolve().parent / "static"

DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "app.db"
KEY_PATH = DATA_DIR / "secret.key"


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
