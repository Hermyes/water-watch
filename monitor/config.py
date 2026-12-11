"""Общие настройки проекта, пороги расчёта и вспомогательные функции для дат и путей."""

import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

# Корневая директория репозитория, каталог локальных данных и встроенного демо-архива.
ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("WATERWATCH_DATA", ROOT / ".data")).resolve()
DEMO = ROOT / "demo"

# Зафиксированная ревизия и контрольная сумма SHA-256 весов предобученной модели на Hugging Face.
MODEL_REVISION = "efb6f636480188f48779b41f2a94bb941fd7b900"
MODEL_HASH = "fb8ae300b8b8e929fa764d72ac476a419e8eb9f121e52cce6c0c8816a48d487e"
VERSION = f"1:{MODEL_REVISION[:8]}"

# Шесть спектральных каналов Sentinel-2 L2A в порядке входов модели (B02, B03, B04, B08, B11, B12).
CHANNELS = ("blue", "green", "red", "nir", "swir16", "swir22")

# Пространственное разрешение сетки (10 м) и площадь одного пикселя в гектарах (0,01 га).
PIXEL_METERS = 10
PIXEL_HA = PIXEL_METERS**2 / 10_000

# Ограничения размеров пользовательской зоны мониторинга (в км²).
STANDARD_KM2 = 1200
MAX_KM2 = 100_000
MIN_KM2 = 0.01

# Пороги сопоставимости недель: доля валидных пикселей зоны, доля видимой базовой воды и минимальная площадь сигнала (га).
COVERAGE = 0.85
BASE_WATER_COVERAGE = 0.90
ALERT_HA = 2.0

# Период опроса каталога воркером (в минутах) и дата старта открытого архива Sentinel-2.
POLL_MINUTES = 30
ARCHIVE_START = date(2015, 6, 23)


def now() -> datetime:
    """Вернуть текущее время в часовом поясе UTC."""
    return datetime.now(UTC)


def monday(day: date) -> date:
    """Вернуть понедельник ISO-недели для указанной даты."""
    return day - timedelta(days=day.weekday())


def data_file(reference: str) -> Path:
    """Разрешить относительный путь к продукту (демо или рабочие данные) с защитой от выхода за пределы каталога."""
    root, name = (DEMO, reference[5:]) if reference.startswith("demo/") else (DATA, reference)
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("Недопустимый путь к результату.")
    return path
