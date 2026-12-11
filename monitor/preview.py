"""Быстрая загрузка обзорных снимков Sentinel-2 (L2A_PVI) из каталога без запуска нейросети."""

import hashlib
import io
import json
import time
from datetime import timedelta
from urllib.parse import urlsplit

import numpy as np
from PIL import Image
from rasterio.io import MemoryFile
from rasterio.transform import from_bounds
from rasterio.warp import Resampling, reproject, transform_bounds

from .catalog import API, COLLECTION, session
from .config import DATA, now

# Разрешённый хост обзорных растров Sentinel-2 и лимит скачивания для защиты от больших ответов.
HOST = "e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com"
MAX_BYTES = 2 * 1024**2


def catalog_preview(bbox, end):
    """Собрать геопривязанное обзорное RGB-изображение зоны за последние 35 дней с дисковым кэшем."""
    # Дисковый кэш обзорных превью сохраняется между перезапусками сервера (TTL 6 ч для свежих дат).
    key = hashlib.sha256(json.dumps(
        [[round(float(v), 5) for v in bbox], str(end)], sort_keys=True,
    ).encode()).hexdigest()
    cache_dir = DATA / "cache/previews"
    img_path, meta_path = cache_dir / f"{key}.png", cache_dir / f"{key}.json"
    is_old = end <= now().date() - timedelta(days=7)
    if img_path.is_file() and meta_path.is_file():
        age = time.time() - meta_path.stat().st_mtime
        if is_old or age < 6 * 3600:
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                return meta["day"], img_path.read_bytes()
            except (OSError, ValueError, KeyError):
                pass

    start = end - timedelta(days=35)
    with session() as client:
        response = client.post(f"{API}/search", json={
            "bbox": bbox, "collections": [COLLECTION], "limit": 50,
            "datetime": f"{start}T00:00:00Z/{end}T23:59:59Z",
            "sortby": [{"field": "properties.datetime", "direction": "desc"}],
        }, timeout=(5, 15))
        response.raise_for_status()
        scenes = []
        for item in response.json()["features"]:
            asset = item["assets"].get("preview", {})
            url = urlsplit(asset.get("href", ""))
            # Проверяем домен и путь, чтобы исключить SSRF и нецелевые файлы.
            if url.scheme == "https" and url.netloc == HOST and url.path.endswith("/L2A_PVI.tif"):
                scenes.append((item["properties"]["datetime"][:10],
                               item["properties"].get("eo:cloud_cover", 100), url.geturl()))
        if not scenes:
            return None

        # Проецируем обзорные тайлы самого свежего дня на общую сетку веб-Меркатора (EPSG:3857).
        w, s, e, n = transform_bounds("EPSG:4326", "EPSG:3857", *bbox)
        edge = max(e-w, n-s)
        shape = max(1, round(740*(n-s)/edge)), max(1, round(740*(e-w)/edge))
        transform = from_bounds(w, s, e, n, shape[1], shape[0])
        latest = max(day for day, _, _ in scenes)
        final = np.zeros((4, *shape), dtype=np.uint8)
        for _, _, href in sorted(item for item in scenes if item[0] == latest):
            with client.get(href, stream=True, allow_redirects=False, timeout=(5, 15)) as download:
                download.raise_for_status()
                if download.status_code != 200:
                    continue
                contents = bytearray()
                for block in download.iter_content(64 * 1024):
                    contents.extend(block)
                    if len(contents) > MAX_BYTES:
                        raise ValueError("Обзорный снимок превышает допустимый размер.")
            with MemoryFile(bytes(contents)) as mem, mem.open() as image:
                if not image.crs or image.count < 3 or max(image.shape) > 1024:
                    continue
                tile = np.zeros((3, *shape), dtype=np.uint8)
                for band in range(3):
                    reproject(image.read(band+1), tile[band], src_transform=image.transform,
                              src_crs=image.crs, dst_transform=transform, dst_crs="EPSG:3857",
                              resampling=Resampling.bilinear)
                visible = tile.any(axis=0) & (final[3] == 0)
                final[:3, visible] = tile[:, visible]
                final[3, visible] = 255
        if not final[3].any():
            return None
        output = io.BytesIO()
        Image.fromarray(np.moveaxis(final, 0, 2)).save(output, format="PNG")
        raw = output.getvalue()
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_img = img_path.with_suffix(".tmp")
            tmp_img.write_bytes(raw)
            tmp_img.replace(img_path)
            tmp_meta = meta_path.with_suffix(".tmp")
            tmp_meta.write_text(json.dumps({"day": latest}), encoding="utf-8")
            tmp_meta.replace(meta_path)
        except OSError:
            pass
        return latest, raw
