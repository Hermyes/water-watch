"""Воспроизводимая оценка предобученной модели UNet++ и базового индекса MNDWI на 31 валидационной сцене."""

import argparse
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import rasterio

from .catalog import fetch, session
from .config import DATA, MODEL_HASH, MODEL_REVISION
from .model import WaterModel

# Зафиксированная ревизия валидационного датасета Earth Surface Water Dataset на Hugging Face.
DATASET = "giswqs/s2-water-dataset"
REVISION = "4b21c17e86f2ea67fbb927817e194631d05b51c9"
ROOT = f"https://huggingface.co/datasets/{DATASET}/resolve/{REVISION}"


def metrics(tp, fp, fn, tn) -> dict:
    """Рассчитать IoU, Precision, Recall и F1 по элементам матрицы ошибок."""
    def divide(a, b):
        return round(a / b, 5) if b else None
    return {
        "tp": tp, "fp": fp, "fn": fn, "tn": tn, "pixels": tp + fp + fn + tn,
        "iou": divide(tp, tp + fp + fn), "precision": divide(tp, tp + fp),
        "recall": divide(tp, tp + fn), "f1": divide(2 * tp, 2 * tp + fp + fn),
    }


def confusion(actual, prediction, valid) -> tuple:
    """Посчитать число пикселей TP, FP, FN и TN в пределах валидной маски."""
    water, predicted = actual[valid] == 1, prediction[valid] == 1
    return tuple(int(np.count_nonzero(mask)) for mask in (
        water & predicted, ~water & predicted, water & ~predicted, ~water & ~predicted,
    ))


def download(pair):
    """Скачать и закэшировать пару файлов валидации: 6-канальный снимок и эталонную разметку."""
    with session() as client:
        return tuple(fetch(client, f"{ROOT}/{path}", DATA / "cache/benchmark" / path) for path in pair)


def main():
    """Прогнать нейросеть и MNDWI > 0 на валидационных сценах и сохранить отчёт в JSON."""
    parser = argparse.ArgumentParser(description="Оценка готовой модели и MNDWI на авторской валидации.")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--output", type=Path, default=Path("results/validation.json"))
    args = parser.parse_args()
    with session() as client:
        response = client.get(
            f"https://huggingface.co/api/datasets/{DATASET}/revision/{REVISION}", timeout=30
        )
        response.raise_for_status()
        names = {item["rfilename"] for item in response.json()["siblings"]}

    # Сопоставляем каждый снимок val_scene/ с его эталонной маской val_truth/.
    pairs = []
    for path in sorted(name for name in names if name.startswith("val_scene/") and name.endswith(".tif")):
        truth = path.replace("val_scene/", "val_truth/").replace("_6Bands", "").replace(".tif", "_Truth.tif")
        if truth not in names:
            raise RuntimeError(f"Метка не найдена: {truth}")
        pairs.append((path, truth))
    if len(pairs) != 31:
        raise RuntimeError(f"Ожидалась 31 сцена, получено {len(pairs)}.")
    pairs = pairs[:args.limit]

    model = WaterModel()
    rows = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(download, pair) for pair in pairs]
        for i, future in enumerate(futures):
            image, truth = future.result()
            started = time.perf_counter()
            with rasterio.open(image) as raster, rasterio.open(truth) as labels:
                values, actual = raster.read(out_dtype="float32"), labels.read(1)
                valid = (raster.read_masks() > 0).all(axis=0) & np.isin(actual, (0, 1))
            prediction = model.water(values, valid)
            # Бейзлайн MNDWI = (Green - SWIR16) / (Green + SWIR16) > 0 эквивалентен Green > SWIR16 при положительной сумме.
            green, swir = values[1], values[4]
            fair = valid & (green + swir > 0)
            elapsed = time.perf_counter() - started
            row = {
                "source": pairs[i][0], "label": pairs[i][1], "seconds": round(elapsed, 3),
                "model": metrics(*confusion(actual, prediction, fair)),
                "mndwi": metrics(*confusion(actual, green > swir, fair)),
                "excluded": int(fair.size - np.count_nonzero(fair)),
            }
            rows.append(row)
            print(f"{i + 1}/{len(pairs)} {image.name} IoU={row['model']['iou']} ({elapsed:.1f}s)", flush=True)

    # Агрегируем суммарные TP/FP/FN/TN по всем пикселям, а также медиану и P90 времени инференса.
    summary = {
        key: metrics(*(sum(row[key][count] for row in rows) for count in ("tp", "fp", "fn", "tn")))
        for key in ("model", "mndwi")
    }
    durations = sorted(row["seconds"] for row in rows)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({
        "dataset_revision": REVISION, "model_revision": MODEL_REVISION, "model_sha256": MODEL_HASH,
        "device": str(model.device), "scenes": len(rows), "scores": summary,
        "inference_seconds": {"p50": durations[math.ceil(len(rows)*.5)-1],
                              "p90": durations[math.ceil(len(rows)*.9)-1]},
        "results": rows,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(summary)


if __name__ == "__main__":
    main()
