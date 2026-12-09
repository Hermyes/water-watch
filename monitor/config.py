import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("WATERWATCH_DATA", ROOT / ".data")).resolve()
DEMO = ROOT / "demo"
MODEL_REVISION = "efb6f636480188f48779b41f2a94bb941fd7b900"
MODEL_HASH = "fb8ae300b8b8e929fa764d72ac476a419e8eb9f121e52cce6c0c8816a48d487e"
VERSION = f"1:{MODEL_REVISION[:8]}"
CHANNELS = ("blue", "green", "red", "nir", "swir16", "swir22")
PIXEL_METERS = 10
PIXEL_HA = PIXEL_METERS**2 / 10_000
STANDARD_KM2 = 1200
MAX_KM2 = 100_000
MIN_KM2 = 0.01
COVERAGE = 0.85
BASE_WATER_COVERAGE = 0.90
ALERT_HA = 2.0
POLL_MINUTES = 30
ARCHIVE_START = date(2015, 6, 23)


def now() -> datetime:
    return datetime.now(UTC)


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def data_file(reference: str) -> Path:
    root, name = (DEMO, reference[5:]) if reference.startswith("demo/") else (DATA, reference)
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("Недопустимый путь к результату.")
    return path
