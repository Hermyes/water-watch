"""Растровая обработка Sentinel-2: равновеликая сетка, отсев облаков по SCL, мозаика недели и рендер PNG."""

import hashlib
import json
from collections import OrderedDict, defaultdict
from contextlib import ExitStack
from dataclasses import dataclass
from math import ceil, floor
from pathlib import Path

import numpy as np
import rasterio
from PIL import Image
from rasterio.crs import CRS
from rasterio.enums import Resampling
from rasterio.features import geometry_mask
from rasterio.transform import from_bounds, from_origin
from rasterio.vrt import WarpedVRT
from rasterio.warp import reproject, transform_bounds, transform_geom
from rasterio.windows import Window, bounds as window_bounds

from .catalog import COGOpener, session

from .config import CHANNELS, DATA, PIXEL_HA, PIXEL_METERS, VERSION
from .model import WaterModel, reflectance

# Значение NoData в выходных масках, полупрозрачные цвета слоёв и параметры блочной обработки.
UNKNOWN = 255
WATER_RGBA = (31, 120, 241, 134)
UNKNOWN_RGBA = (100, 116, 139, 94)
CHUNK = 512
HALO = 128


def intersects(a, b):
    """Проверить пересечение двух прямоугольников (west, south, east, north)."""
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def polygon(bbox):
    """Построить GeoJSON-полигон прямоугольника с уплотнением рёбер для точного перепроецирования."""
    x1, y1, x2, y2 = bbox
    edge = list(zip(np.linspace(x1, x2, 33), [y1] * 33))
    edge += list(zip([x2] * 32, np.linspace(y1, y2, 33)[1:]))
    edge += list(zip(np.linspace(x2, x1, 33)[1:], [y2] * 32))
    edge += list(zip([x1] * 32, np.linspace(y2, y1, 33)[1:]))
    return {"type": "Polygon", "coordinates": [edge]}


@dataclass(frozen=True)
class Grid:
    """Локальная равновеликая метрическая сетка (LAEA, шаг 10 м) с центром в прямоугольнике зоны."""

    bbox: list

    @property
    def crs(self):
        """Создать локальную равновеликую проекцию Ламберта (LAEA) для точного подсчёта гектаров."""
        x1, y1, x2, y2 = self.bbox
        return CRS.from_string(f"+proj=laea +lat_0={(y1+y2)/2} +lon_0={(x1+x2)/2} +datum=WGS84 +units=m")

    @property
    def extent(self):
        """Выровнять границы зоны в метрах по шагу пикселя."""
        w, s, e, n = transform_bounds("EPSG:4326", self.crs, *self.bbox, densify_pts=32)
        p = PIXEL_METERS
        return floor(w/p)*p, floor(s/p)*p, ceil(e/p)*p, ceil(n/p)*p

    def profile(self, count=1):
        """Вернуть профиль GeoTIFF для записи масок и промежуточного RGB."""
        w, s, e, n = self.extent
        p = PIXEL_METERS
        return {"driver": "GTiff", "crs": self.crs, "transform": from_origin(w, n, p, p),
                "width": int((e-w)/p), "height": int((n-s)/p), "count": count,
                "dtype": "uint8", "tiled": True, "blockxsize": 256, "blockysize": 256,
                "compress": "deflate", "BIGTIFF": "IF_SAFER"}


class TileReaders:
    """LRU-пул открытых виртуальных растров (WarpedVRT) для выборочного чтения удалённых COG."""

    def __init__(self, profile):
        self.profile = profile
        self.opened = OrderedDict()
        self.client = session()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        for stack, _ in self.opened.values():
            stack.close()
        self.client.close()

    def read(self, asset, window, categorical=False):
        """Прочитать заданное окно канала на сетке зоны (ближайший сосед для SCL, билинейно для оптики)."""
        url = asset["href"]
        if url not in self.opened:
            # Ограничиваем число одновременно открытых удалённых файлов, чтобы не исчерпать дескрипторы.
            if len(self.opened) >= 28:
                self.opened.popitem(last=False)[1][0].close()
            with ExitStack() as stack:
                opener = COGOpener(self.client, url)
                dataset = stack.enter_context(rasterio.open(opener.name, opener=opener))
                vrt = stack.enter_context(WarpedVRT(
                    dataset, crs=self.profile["crs"], transform=self.profile["transform"],
                    width=self.profile["width"], height=self.profile["height"],
                    src_nodata=asset.get("nodata", 0), nodata=0,
                    resampling=Resampling.nearest if categorical else Resampling.bilinear,
                ))
                self.opened[url] = (stack.pop_all(), vrt)
        self.opened.move_to_end(url)
        return self.opened[url][1].read(1, window=window)


def render_png(source, bbox, target, mode):
    """Перепроецировать растр в веб-Меркатор (EPSG:3857) и сохранить компактное PNG-превью для браузера."""
    w, s, e, n = transform_bounds("EPSG:4326", "EPSG:3857", *bbox)
    resolution = max(e-w, n-s) / 760
    width, height = max(1, ceil((e-w)/resolution)), max(1, ceil((n-s)/resolution))
    transform = from_bounds(w, s, e, n, width, height)
    result = np.zeros((4, height, width), dtype=np.uint8)
    with rasterio.open(source) as src:
        if mode == "rgb":
            for i, band in enumerate(result, start=1):
                reproject(rasterio.band(src, i), band, dst_crs="EPSG:3857", dst_transform=transform,
                          resampling=Resampling.bilinear)
        else:
            preview = np.full((height, width), UNKNOWN, dtype=np.uint8)
            reproject(rasterio.band(src, 1), preview, dst_crs="EPSG:3857", dst_transform=transform,
                      dst_nodata=UNKNOWN, resampling=Resampling.nearest)
            # Подбираем палитру: для маски воды — синий/серый, для карты изменений — потеря/прирост/пропуск.
            colors = {1: WATER_RGBA, UNKNOWN: UNKNOWN_RGBA} if mode == "water" else {
                1: (215, 83, 60, 184), 2: (24, 132, 235, 174), UNKNOWN: UNKNOWN_RGBA,
            }
            for code, color in colors.items():
                result[:, preview == code] = np.asarray(color)[:, None]
    Image.fromarray(np.moveaxis(result, 0, 2)).save(target, optimize=True)


def metric_path(folder, name):
    """Преобразовать путь артефакта в относительный POSIX-путь внутри каталога DATA."""
    return (folder / name).relative_to(DATA).as_posix()


def build_week(zone, scenes, folder: Path, model: WaterModel, check=lambda: None,
               progress=lambda _pct, _stage: None) -> dict:
    """Собрать недельную маску воды, RGB-превью и метрики по всем сценам недели.

    Снимки каждого дня сначала объединяются в дневную мозаику (1 день = 1 голос на пиксель),
    затем по дням недели берётся большинство голосов; при равенстве голосов пиксель остаётся неизвестным.
    """
    folder.mkdir(parents=True, exist_ok=True)
    grid = Grid(zone["bbox"])
    profile = grid.profile()
    shape = transform_geom("EPSG:4326", profile["crs"], polygon(grid.bbox))

    # Группируем сцены по дате съёмки и сортируем внутри дня от наименьшей облачности к большей.
    group = defaultdict(list)
    extents = {}
    for scene in scenes:
        group[scene["time"][:10]].append(scene)
        extents[scene["id"]] = transform_bounds("EPSG:4326", profile["crs"], *scene["bbox"])
    for group_scenes in group.values():
        group_scenes.sort(key=lambda result: (result["cloud"], result["time"], result["id"]))

    inside_count = valid_count = water_count = 0
    used = set()
    day_count = defaultdict(int)
    with (
        rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_TIMEOUT="40",
                     GDAL_HTTP_MAX_RETRY="2", GDAL_HTTP_RETRY_DELAY="2", GDAL_CACHEMAX=64_000_000),
        TileReaders(profile) as readers,
        rasterio.open(folder / "water.tif", "w", nodata=UNKNOWN, **profile) as output,
        rasterio.open(folder / "rgb.tif", "w", **(profile | {"count": 4})) as rgb,
    ):
        height, width = profile["height"], profile["width"]
        total_chunks = max(1, ceil(height / CHUNK) * ceil(width / CHUNK))
        done_chunks = 0
        # Обрабатываем зону чанками 512×512, проверяя между блоками актуальность задания и обновляя прогресс.
        for y in range(0, height, CHUNK):
            for x in range(0, width, CHUNK):
                check()
                progress(15 + 75 * done_chunks / total_chunks,
                         f"Сегментация воды: блок {done_chunks + 1} из {total_chunks}…")
                w, h = min(CHUNK, width-x), min(CHUNK, height-y)
                window = Window(x, y, w, h)
                bounds = window_bounds(window, output.transform)
                region = geometry_mask([shape], (h, w), output.window_transform(window), invert=True)
                votes = np.zeros((h, w), dtype=np.uint8)
                counts = np.zeros_like(votes)
                preview = np.zeros((4, h, w), dtype=np.uint8)
                for day, day_scenes in sorted(group.items(), reverse=True):
                    available = region.copy()
                    for scene in day_scenes:
                        if not available.any():
                            break
                        if not intersects(bounds, extents[scene["id"]]):
                            continue
                        water, colors = classify_chunk(model, readers, scene, window, profile)
                        valid = available & (water != UNKNOWN)
                        if not valid.any():
                            continue
                        used.add(scene["id"])
                        day_count[day] += int(np.count_nonzero(valid))
                        counts[valid] += 1
                        votes[valid] += water[valid]
                        # Для RGB-превью берём самый свежий доступный чистый пиксель недели.
                        fill = valid & (preview[3] == 0)
                        preview[:3, fill] = colors[:, fill]
                        preview[3, fill] = 255
                        available[valid] = False
                # Фиксируем результат недели: при равенстве голосов (2*votes == counts) оставляем UNKNOWN.
                known = counts > 0
                known &= counts != 2 * votes
                mask = np.full((h, w), UNKNOWN, dtype=np.uint8)
                mask[known] = 2 * votes[known] > counts[known]
                output.write(mask, 1, window=window)
                rgb.write(preview, window=window)
                inside_count += int(region.sum())
                valid_count += int(known.sum())
                water_count += int((mask == 1).sum())
                done_chunks += 1
                progress(15 + 75 * done_chunks / total_chunks,
                         f"Сегментация воды: готово {done_chunks} из {total_chunks} блоков")

    progress(93, "Сохранение карт и превью…")
    render_png(folder / "rgb.tif", grid.bbox, folder / "rgb.png", "rgb")
    render_png(folder / "water.tif", grid.bbox, folder / "water.png", "water")
    (folder / "rgb.tif").unlink()
    return {
        "coverage": valid_count / inside_count if inside_count else 0,
        "water_ha": round(water_count * PIXEL_HA, 2) if valid_count else None,
        "visible_pixels": valid_count, "zone_pixels": inside_count,
        "days": sorted(day_count), "scenes": [
            {"id": scene["id"], "time": scene["time"], "created": scene.get("created")}
            for scene in scenes if scene["id"] in used
        ],
        "candidates": len(scenes), "version": VERSION,
        "mask": metric_path(folder, "water.tif"),
        "overlay": metric_path(folder, "water.png"),
        "rgb": metric_path(folder, "rgb.png"),
    }


def classify_chunk(model, readers, scene, window, profile):
    """Классифицировать один блок сцены с защитным полем HALO и дисковым кэшем результатов."""
    x, y, w, h = map(int, window.flatten())
    px, py = max(0, x-HALO), max(0, y-HALO)
    expanded = Window(px, py, min(profile["width"], x+w+HALO)-px, min(profile["height"], y+h+HALO)-py)
    rows, cols = slice(y-py, y-py+h), slice(x-px, x-px+w)

    # Проверяем локальный кэш чанков по отпечатку сцены, сетки и версии модели.
    cache_key = hashlib.sha256(json.dumps([
        VERSION, scene, profile["crs"].to_string(), tuple(profile["transform"]), expanded.flatten(),
    ], sort_keys=True).encode()).hexdigest()
    path = DATA / "cache/chunks" / f"{cache_key}.npz"
    if path.exists():
        with np.load(path) as cached:
            return cached["water"], cached["rgb"]

    # Сначала читаем слой классификации сцены SCL: пригодны только растительность (4), почва (5) и вода (6).
    scl = readers.read(scene["assets"]["scl"], expanded, categorical=True)
    valid = np.isin(scl, [4, 5, 6])
    if not valid[rows, cols].any():
        return np.full((h, w), UNKNOWN, dtype=np.uint8), np.zeros((3, h, w), dtype=np.uint8)

    # Читаем 6 спектральных каналов, исключая NoData до перевода в отражательную способность.
    bands = []
    for name in CHANNELS:
        asset = scene["assets"][name]
        raw = readers.read(asset, expanded)
        valid &= raw != asset.get("nodata", 0)
        bands.append(reflectance(raw, asset.get("scale", .0001), asset.get("offset", 0)))
    values = np.stack(bands)
    values[:, ~valid] = 0

    # Запускаем нейросеть на расширенном окне и обрезаем края HALO, чтобы избежать краевых искажений.
    water = model.water(values * 10000, valid)[rows, cols]
    rgb = np.uint8(np.clip(values[[2, 1, 0], rows, cols] / .27, 0, 1) ** .82 * 255)

    # Атомарно сохраняем сжатый кэш чанка на диск.
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp.npz")
    np.savez_compressed(temporary, water=water, rgb=rgb)
    temporary.replace(path)
    return water, rgb
