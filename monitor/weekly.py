"""Недельные сравнения масок воды, построение временных рядов и выделение сигналов отступления берега."""

from contextlib import ExitStack
from pathlib import Path

import numpy as np
import rasterio
from rasterio.features import shapes
from rasterio.warp import transform_geom
from shapely.geometry import shape

from .config import ALERT_HA, BASE_WATER_COVERAGE, COVERAGE, PIXEL_HA, data_file
from .raster import UNKNOWN, render_png


def aligned(rasters):
    """Проверить, что все растры имеют одинаковые размеры, проекцию и геопривязку."""
    a = rasters[0]
    return all((f.width, f.height, f.crs, f.transform) == (a.width, a.height, a.crs, a.transform)
               for f in rasters[1:])


def unavailable(reason):
    """Сформировать ответ об отказе в сравнении с понятным объяснением причины."""
    return {"ok": False, "reason": reason}


def enough(shared, total, base_shared, base_total):
    """Проверить достаточность общего покрытия зоны (≥85%) и видимости исходной воды (≥90%)."""
    if not total or shared / total < COVERAGE:
        return "Общее покрытие ниже 85%."
    if base_total and base_shared / base_total < BASE_WATER_COVERAGE:
        return "На общей площади видно менее 90% исходной воды."
    return None


def pair(before, after, *, overlay=None, bbox=None) -> dict:
    """Сравнить две недели на их общей безоблачной площади и при необходимости собрать PNG-карту изменений."""
    if not before or not after or not before.get("mask") or not after.get("mask"):
        return unavailable("Для обеих недель нужны пригодные наблюдения.")
    seen = old = lost = gained = 0
    with ExitStack() as stack:
        a = stack.enter_context(rasterio.open(data_file(before["mask"])))
        b = stack.enter_context(rasterio.open(data_file(after["mask"])))
        if not aligned([a, b]):
            return unavailable("Границы наблюдения изменились.")
        output = None
        if overlay:
            output = stack.enter_context(rasterio.open(overlay.with_suffix(".tif"), "w", **a.profile))
        # Считаем прирост и потерю воды блочно, чтобы не загружать крупные маски целиком в RAM.
        for _, window in a.block_windows(1):
            x, y = a.read(1, window=window), b.read(1, window=window)
            common = (x != UNKNOWN) & (y != UNKNOWN)
            loss, gain = common & (x > y), common & (y > x)
            seen += int(common.sum())
            old += int((common & (x == 1)).sum())
            lost += int(loss.sum())
            gained += int(gain.sum())
            if output:
                delta = np.full(x.shape, UNKNOWN, dtype=np.uint8)
                delta[common], delta[loss], delta[gain] = 0, 1, 2
                output.write(delta, 1, window=window)
    if overlay:
        intermediate = overlay.with_suffix(".tif")
        try:
            render_png(intermediate, bbox, overlay, "difference")
        finally:
            intermediate.unlink(missing_ok=True)
    reason = enough(seen, after["zone_pixels"], old, round((before.get("water_ha") or 0) / PIXEL_HA))
    result = {
        "ok": reason is None,
        "coverage": seen / after["zone_pixels"] if after["zone_pixels"] else 0,
        "common_ha": round(seen * PIXEL_HA, 2),
    }
    if reason:
        return result | {"reason": reason}
    return result | {
        "before_ha": round(old * PIXEL_HA, 2),
        "after_ha": round((old + gained - lost) * PIXEL_HA, 2),
        "lost_ha": round(lost * PIXEL_HA, 2), "gain_ha": round(gained * PIXEL_HA, 2),
        "delta_ha": round((gained-lost) * PIXEL_HA, 2),
        "delta_percent": round((gained-lost) / old * 100, 2) if old else None,
    }


def series(weeks: list) -> dict:
    """Построить сопоставимый временной ряд площади воды на пересечении валидных областей всех полных недель."""
    good = [item for item in weeks if item.get("mask") and item["coverage"] >= COVERAGE
            and not item.get("partial")]
    if len(good) < 2:
        return unavailable("Для тренда нужны как минимум две сопоставимые полные недели.")
    seen = 0
    counts = [0] * len(good)
    with ExitStack() as stack:
        rasters = [stack.enter_context(rasterio.open(data_file(item["mask"]))) for item in good]
        if not aligned(rasters):
            return unavailable("Границы наблюдения изменились.")
        for _, window in rasters[0].block_windows(1):
            layers = [file.read(1, window=window) for file in rasters]
            common = np.logical_and.reduce([layer != UNKNOWN for layer in layers])
            seen += int(common.sum())
            for i, layer in enumerate(layers):
                counts[i] += int((common & (layer == 1)).sum())
    reason = enough(seen, good[0]["zone_pixels"], counts[0], round(good[0]["water_ha"] / PIXEL_HA))
    if reason:
        return unavailable(reason)
    return {"ok": True, "common_ha": round(seen * PIXEL_HA, 2),
            "values": {row["week"]: round(count * PIXEL_HA, 2) for row, count in zip(good, counts, strict=True)}}


def signals(before, middle, after, temporary: Path):
    """Выделить связные участки устойчивого отступления воды (≥2 га) по тройке последовательных полных недель.

    Пиксель включается в сигнал, если он был водой в базовую неделю и сушей в обе последующие.
    """
    if any(not item or not item.get("mask") or item.get("partial") for item in (before, middle, after)):
        return []
    seen = old = 0
    profile = None
    try:
        with ExitStack() as stack:
            rasters = [stack.enter_context(rasterio.open(data_file(item["mask"])))
                       for item in (before, middle, after)]
            if not aligned(rasters):
                return []
            profile = rasters[0].profile
            output = stack.enter_context(rasterio.open(temporary, "w", **profile))
            for _, window in rasters[0].block_windows(1):
                a, b, c = [row.read(1, window=window) for row in rasters]
                common = (a != UNKNOWN) & (b != UNKNOWN) & (c != UNKNOWN)
                seen += int(common.sum())
                old += int((common & (a == 1)).sum())
                output.write(np.uint8(common & (a == 1) & (b == 0) & (c == 0)), 1, window=window)
        if enough(seen, after["zone_pixels"], old, round((before["water_ha"] or 0) / PIXEL_HA)):
            return []
        found = []
        # Векторизуем 4-связные полигоны потерь, фильтруем по порогу площади и переводим геометрию в WGS84.
        with rasterio.open(temporary) as src:
            for geometry, value in shapes(rasterio.band(src, 1), transform=src.transform, connectivity=4):
                if value != 1:
                    continue
                surface = shape(geometry)
                area = surface.area / 10_000
                if area < ALERT_HA:
                    continue
                lonlat = transform_geom(src.crs, "EPSG:4326", geometry, precision=6)
                point = shape(lonlat).representative_point()
                found.append({"area_ha": round(area, 2), "point": [point.y, point.x],
                              "geometry": lonlat, "weeks": [x["week"] for x in (before, middle, after)],
                              "coverage": seen / after["zone_pixels"], "days": [
                                  x["days"] for x in (before, middle, after)
                              ]})
        return sorted(found, key=lambda x: (-x["area_ha"], x["point"]))
    finally:
        temporary.unlink(missing_ok=True)
