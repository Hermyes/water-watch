import argparse
import json
import logging
import time
from datetime import date, timedelta
from uuid import uuid4

from . import store
from .catalog import fingerprint, query, session
from .config import DATA, monday, now
from .model import WaterModel
from .raster import build_week

log = logging.getLogger("monitor.worker")


def blank(missing=0):
    return {"days": [], "scenes": [], "coverage": 0, "water_ha": None,
            "candidates": 0, "missing_assets": missing}


class Worker:
    def __init__(self):
        self.client = session()
        self.model = None

    def process(self, job):
        start = date.fromisoformat(job["week"])
        zone = job["spec"]
        zone_start = date.fromisoformat(zone["start_date"])
        source = query(self.client, zone["bbox"], max(start, zone_start), start + timedelta(days=7))
        stop = now()
        with store.db() as conn:
            previous = store.latest(conn, *store.job_key(job))
        version = fingerprint(source | {"partial": start < zone_start or start >= monday(stop.date())})
        if previous and previous["fingerprint"] == version:
            store.finish(job)
            return
        store.heartbeat(job)
        if source["scenes"]:
            if self.model is None:
                self.model = WaterModel()
            name = f"{version[:16]}-{uuid4().hex[:8]}"
            folder = DATA / "zones" / str(zone["id"]) / str(zone["revision"]) / str(start) / name
            result = build_week(zone, source["scenes"], folder, self.model, lambda: store.heartbeat(job))
        else:
            result = blank(len(source["missing"]))
        result.update({
            "week": str(start), "partial": start < zone_start or start >= monday(stop.date()),
            "detected_at": (json.loads(previous["payload"]).get("detected_at")
                            if previous and previous["fingerprint"] == version else stop.isoformat()),
            "processed_at": now().isoformat(), "missing_assets": len(source["missing"]),
        })
        store.finish(job, version, result)
        log.info("zone=%s week=%s candidates=%s coverage=%.1f%%",
                 zone["id"], start, result["candidates"], result["coverage"] * 100)

    def run(self, once=False):
        while True:
            job = store.claim()
            if job is None:
                if once:
                    return
                time.sleep(8)
                continue
            try:
                self.process(job)
            except store.Superseded:
                log.info("Задание отменено для зоны %s.", job["zone"])
            except Exception:
                log.exception("Ошибка расчёта зоны %s, неделя %s", job["zone"], job["week"])
                try:
                    store.finish(job, error="Не удалось обновить данные. Система повторит попытку.")
                except store.Superseded:
                    pass
            if once:
                return


def main():
    parser = argparse.ArgumentParser(description="Фоновый мониторинг водоёмов")
    parser.add_argument("--once", action="store_true", help="Выполнить одно готовое задание")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    store.initialize()
    try:
        Worker().run(args.once)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
