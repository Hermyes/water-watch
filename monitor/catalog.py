import hashlib
import io
import json
import os
from collections import OrderedDict
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import CHANNELS, DATA, MODEL_HASH, MODEL_REVISION, VERSION

API = "https://earth-search.aws.element84.com/v1"
COLLECTION = "sentinel-2-c1-l2a"
MODEL_URL = (
    "https://huggingface.co/giswqs/s2-water-unetplusplus-efficientnet-b4/"
    f"resolve/{MODEL_REVISION}/model.pth"
)


def session() -> requests.Session:
    client = requests.Session()
    client.headers["User-Agent"] = "WaterWatch-Education/1.0"
    client.mount("https://", HTTPAdapter(max_retries=Retry(
        total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "POST"),
    )))
    return client


def query(client: requests.Session, bbox: list, start: date, stop: date) -> dict:
    begin = datetime.combine(start, time.min, UTC)
    end = datetime.combine(stop, time.min, UTC) - timedelta(microseconds=1000)
    url, method = f"{API}/search", "POST"
    body = {"bbox": bbox, "collections": [COLLECTION], "limit": 100,
            "datetime": f"{begin.isoformat()}/{end.isoformat()}"}
    seen, scenes, missing = set(), {}, set()
    while url:
        key = (method, url, json.dumps(body, sort_keys=True))
        if key in seen:
            raise RuntimeError("Каталог повторил страницу.")
        seen.add(key)
        if not url.startswith(f"{API}/"):
            raise RuntimeError("Неожиданный адрес страницы каталога.")
        response = client.request(method, url, json=body if method == "POST" else None, timeout=(10, 40))
        response.raise_for_status()
        page = response.json()
        for item in page["features"]:
            assets = item["assets"]
            if not all(name in assets and assets[name]["href"].startswith("https://")
                       for name in (*CHANNELS, "scl")):
                missing.add(item["id"])
                continue
            properties = item["properties"]
            scenes[item["id"]] = {
                "id": item["id"], "time": properties["datetime"], "bbox": item["bbox"],
                "created": properties.get("created"), "updated": properties.get("updated"),
                "cloud": properties.get("eo:cloud_cover", 100),
                "assets": {name: {
                    "href": assets[name]["href"],
                    **(assets[name].get("raster:bands") or [{}])[0],
                } for name in (*CHANNELS, "scl")},
            }
        link = next((entry for entry in page.get("links", []) if entry["rel"] == "next"), None)
        if not link or not page["features"]:
            break
        url, method, delta = link["href"], link.get("method", "GET"), link.get("body")
        body = {**(body or {}), **(delta or {})} if link.get("merge") else delta
    return {"scenes": sorted(scenes.values(), key=lambda s: (s["time"], s["id"])),
            "missing": sorted(missing - scenes.keys())}


def fingerprint(result: dict) -> str:
    return hashlib.sha256(json.dumps([VERSION, result], sort_keys=True).encode()).hexdigest()


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch(client: requests.Session, url: str, target: Path, sha: str | None = None) -> Path:
    if target.is_file() and (sha is None or file_hash(target) == sha):
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with client.get(url, stream=True, timeout=(15, 90)) as response:
            response.raise_for_status()
            with NamedTemporaryFile(dir=target.parent, delete=False) as handle:
                name = Path(handle.name)
                for block in response.iter_content(1024 * 1024):
                    handle.write(block)
        if sha and file_hash(name) != sha:
            raise ValueError("Контрольная сумма файла модели не совпала.")
        os.replace(name, target)
    finally:
        if name is not None:
            name.unlink(missing_ok=True)
    return target


def weights() -> Path:
    with session() as client:
        return fetch(client, MODEL_URL, DATA / "cache/water.pth", MODEL_HASH)


class RangeFile(io.RawIOBase):
    """Seekable COG input with a bounded cache of verified HTTP byte ranges."""

    block_size = 512 * 1024

    def __init__(self, client, url, size):
        self.client, self.url = client, url
        self.size = size
        self.position = 0
        self.blocks = OrderedDict()

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=io.SEEK_SET):
        new = {io.SEEK_SET: 0, io.SEEK_CUR: self.position, io.SEEK_END: self.size}[whence] + offset
        if new < 0:
            raise OSError("Отрицательное смещение файла.")
        self.position = new
        return new

    def read(self, size=-1):
        end = self.size if size < 0 else min(self.position + size, self.size)
        parts = []
        while self.position < end:
            block_number, offset = divmod(self.position, self.block_size)
            if block_number not in self.blocks:
                start = block_number * self.block_size
                stop = min(start + self.block_size, self.size) - 1
                with self.client.get(self.url, headers={"Range": f"bytes={start}-{stop}"},
                                     stream=True, timeout=(10, 40)) as response:
                    response.raise_for_status()
                    if response.status_code != 206 or not response.headers.get(
                        "Content-Range", ""
                    ).startswith(f"bytes {start}-{stop}/"):
                        raise OSError("Архив не вернул запрошенный диапазон GeoTIFF.")
                    data = response.content
                if len(data) != stop - start + 1:
                    raise OSError("Архив вернул неполный диапазон GeoTIFF.")
                if len(self.blocks) == 8:
                    self.blocks.popitem(last=False)
                self.blocks[block_number] = data
            self.blocks.move_to_end(block_number)
            block = self.blocks[block_number]
            take = min(end - self.position, len(block) - offset)
            parts.append(block[offset:offset+take])
            self.position += take
        return b"".join(parts)


class COGOpener:
    """Expose one remote COG as a filesystem to Rasterio's virtual I/O."""

    def __init__(self, client, url):
        self.client, self.url = client, url
        self.name = f"{hashlib.sha256(url.encode()).hexdigest()[:16]}.tif"
        response = client.head(url, timeout=(10, 30))
        response.raise_for_status()
        self.length = int(response.headers["Content-Length"])

    def isdir(self, _path):
        return False

    def isfile(self, path):
        return Path(path).name == self.name

    def ls(self, _path):
        return []

    def size(self, path):
        if not self.isfile(path):
            raise FileNotFoundError(path)
        return self.length

    def mtime(self, _path):
        return 0

    def open(self, path, mode="rb"):
        if not self.isfile(path) or mode not in {"r", "rb"}:
            raise FileNotFoundError(path)
        return RangeFile(self.client, self.url, self.length)
