"""Скрипт воспроизводимой сборки встроенного демонстрационного архива (demo/) по реальным снимкам Sentinel-2."""

import argparse
import json
import shutil
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from .catalog import fingerprint, query, session
from .config import DATA, DEMO, now
from .model import WaterModel
from .raster import build_week
from .worker import blank


def write(path, content):
    """Атомарно записать JSON-файл через временный файл."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def snapshot(areas, path):
    """Зафиксировать в demo/sources.json подборку наименее облачных дат каталога для каждой демо-зоны."""
    manifest = {}
    with session() as client:
        for zone in areas["zones"]:
            for week in areas["weeks"]:
                start = date.fromisoformat(week)
                response = query(client, zone["bbox"], start, start + timedelta(days=7))
                by_day = defaultdict(list)
                for scene in response["scenes"]:
                    by_day[scene["time"][:10]].append(scene)
                w, s, e, n = zone["bbox"]
                # Отдаём приоритет датам, где одна плитка полностью покрывает зону, и минимальной облачности.
                complete = {day: [
                    item for item in scenes if item["bbox"][0] <= w and item["bbox"][1] <= s
                    and item["bbox"][2] >= e and item["bbox"][3] >= n
                ] for day, scenes in by_day.items()}
                days = sorted(by_day, key=lambda day: (
                    not complete[day], min(item["cloud"] for item in complete[day] or by_day[day]), day,
                ))
                keep = days[:areas["max_dates_per_week"]]
                manifest[f"{zone['key']}/{week}"] = {"scenes": [
                    scene for day in sorted(keep) for scene in (
                        sorted(complete[day], key=lambda item: (item["cloud"], item["id"]))[:1] or by_day[day]
                    )
                ], "missing": response["missing"], "catalog_candidates": len(response["scenes"])}
                print(zone["key"], week, "catalogue", len(response["scenes"]), "dates", keep, flush=True)
    write(path, manifest)


def compute_zone(zone, weeks, selected, model):
    """Посчитать все недели одной демонстрационной зоны и скопировать готовые слои в demo/."""
    items = []
    for week in weeks:
        started = time.perf_counter()
        label = f"{zone['key']}/{week}"
        source = selected[label]
        asset_dir = DEMO / label
        scratch = DATA / "replay" / label
        marker = scratch / "complete.json"
        version = fingerprint(source)
        # Повторный запуск пропускает недели с неизменившимся отпечатком и готовыми файлами.
        if marker.is_file():
            saved = json.loads(marker.read_text(encoding="utf-8"))
            complete = saved["fingerprint"] == version and all(
                (DEMO / saved[key][5:]).is_file() for key in ("rgb", "overlay", "mask") if key in saved
            )
            if complete:
                items.append(saved)
                print(label, "cached", flush=True)
                continue
        item = build_week(zone, source["scenes"], scratch, model) if source["scenes"] else blank()
        if source["scenes"]:
            asset_dir.mkdir(parents=True, exist_ok=True)
            for key in ("rgb", "overlay", "mask"):
                filename = (DATA / item[key]).name
                shutil.copyfile(DATA / item[key], asset_dir / filename)
                item[key] = f"demo/{label}/{filename}"
        item |= {"week": week, "fingerprint": version, "processed_at": now().isoformat(),
                 "partial": False, "catalog_candidates": source["catalog_candidates"],
                 "seconds": round(time.perf_counter() - started, 2)}
        scratch.mkdir(parents=True, exist_ok=True)
        write(marker, item)
        items.append(item)
        print(label, f"{item['coverage']:.1%}", item["water_ha"], f"{item['seconds']}s", flush=True)
    return zone | {"start_date": weeks[0], "weeks": items}


def main():
    """Точка входа CLI для пересборки демонстрационного архива demo/manifest.json."""
    parser = argparse.ArgumentParser(description="Воспроизвести реальный спутниковый архив")
    parser.add_argument("--refresh-manifest", action="store_true")
    args = parser.parse_args()
    areas = json.loads((DEMO / "areas.json").read_text(encoding="utf-8"))
    inputs = DEMO / "sources.json"
    if args.refresh_manifest or not inputs.exists():
        snapshot(areas, inputs)
    selected = json.loads(inputs.read_text(encoding="utf-8"))
    model = WaterModel()
    with ThreadPoolExecutor(max_workers=3) as pool:
        runs = [pool.submit(compute_zone, zone, areas["weeks"], selected, model) for zone in areas["zones"]]
        write(DEMO / "manifest.json", {"zones": [run.result() for run in runs]})


if __name__ == "__main__":
    main()
