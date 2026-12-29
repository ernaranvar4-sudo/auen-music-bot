"""Settings, read from the environment or from the .env file next to the code."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load_env(path: Path) -> None:
    """Put the values of .env into os.environ without overriding what is already set."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_env(ROOT / ".env")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)

# How long one run works. GitHub Actions allows six hours per job, so one run takes
# almost all of them and the next one starts right away — the bot stays online.
MAX_RUNTIME_MIN = float(os.environ.get("MAX_RUNTIME_MIN", "330"))
POLL_TIMEOUT = int(os.environ.get("POLL_TIMEOUT", "25"))

DATA_DIR = Path(os.environ.get("DATA_DIR", ROOT / "data"))
CACHE_DIR = DATA_DIR / "cache"
DB_PATH = DATA_DIR / "state.db"

# Telegram takes an upload up to 50 MB; above that the bitrate is lowered.
MAX_AUDIO_BYTES = 48 * 1024 * 1024

PAGE_SIZE = 6
