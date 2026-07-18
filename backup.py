import datetime
import shutil
from pathlib import Path

BASE_DIR = Path(__file__).parent
BACKUP_DIR = BASE_DIR / "backups"
FILES_TO_BACKUP = ["news_bot.db", "userbot.session"]
KEEP_DAYS = 14


def main() -> None:
    today = datetime.date.today().isoformat()
    dest = BACKUP_DIR / today
    dest.mkdir(parents=True, exist_ok=True)

    for name in FILES_TO_BACKUP:
        src = BASE_DIR / name
        if src.exists():
            shutil.copy2(src, dest / name)

    cutoff = datetime.date.today() - datetime.timedelta(days=KEEP_DAYS)
    if BACKUP_DIR.exists():
        for entry in BACKUP_DIR.iterdir():
            if not entry.is_dir():
                continue
            try:
                entry_date = datetime.date.fromisoformat(entry.name)
            except ValueError:
                continue
            if entry_date < cutoff:
                shutil.rmtree(entry)


if __name__ == "__main__":
    main()
