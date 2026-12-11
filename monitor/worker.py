"""Фоновый воркер: опрос каталога Sentinel-2, расчёт недельных масок и публикация результатов в SQLite."""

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
    """Сформировать пустой результат для недели, за которую в каталоге нет подходящих сцен."""
    return {"days": [], "scenes": [], "coverage": 0, "water_ha": None,
            "candidates": 0, "missing_assets": missing}


class Worker:
    """Обработчик очереди заданий мониторинга с ленивой инициализацией нейросети."""

    def __init__(self):
        self.client = session()
        self.model = None

    def process(self, job):
        """Выполнить одно недельное задание: запросить STAC, проверить изменения и пересчитать маску воды."""
        start = date.fromisoformat(job["week"])
        zone = job["spec"]
        zone_start = date.fromisoformat(zone["start_date"])
        store.progress(job, 6, "Поиск снимков Sentinel‑2 в каталоге…")
        source = query(self.client, zone["bbox"], max(start, zone_start), start + timedelta(days=7))
        stop = now()
        with store.db() as conn:
            previous = store.latest(conn, *store.job_key(job))
        # Если состав сцен и статус полноты недели не изменились, повторный инференс не требуется.
        version = fingerprint(source | {"partial": start < zone_start or start >= monday(stop.date())})
        if previous and previous["fingerprint"] == version:
            store.finish(job)
            return
        if source["scenes"]:
            if self.model is None:
                store.progress(job, 12, "Загрузка предобученной модели UNet++…")
                self.model = WaterModel()
            name = f"{version[:16]}-{uuid4().hex[:8]}"
            folder = DATA / "zones" / str(zone["id"]) / str(zone["revision"]) / str(start) / name
            result = build_week(
                zone, source["scenes"], folder, self.model,
                check=lambda: store.heartbeat(job),
                progress=lambda pct, stage: store.progress(job, pct, stage),
            )
        else:
            store.progress(job, 90, "Подходящих снимков за неделю нет…")
            result = blank(len(source["missing"]))
        store.progress(job, 97, "Публикация результатов…")
        result.update({
            "week": str(start), "partial": start < zone_start or start >= monday(stop.date()),
            "detected_at": (json.loads(previous["payload"]).get("detected_at")
                            if previous and previous["fingerprint"] == version else stop.isoformat()),
            "processed_at": now().isoformat(), "missing_assets": len(source["missing"]),
        })
        store.finish(job, version, result)
        log.info("zone=%s week=%s candidates=%s coverage=%.1f%%",
                 zone["id"], start, result["candidates"], result["coverage"] * 100)

    def run(self, once=False, wake_event=None):
        """Бесконечный цикл обработки заданий из очереди (или одиночный запуск при once=True)."""
        while True:
            if wake_event is not None:
                wake_event.clear()
            job = store.claim()
            if job is None:
                if once:
                    return
                # Короткая пауза (1,5 с) позволяет быстро подхватывать новые зоны из веб-интерфейса.
                if wake_event is not None:
                    wake_event.wait(1.5)
                else:
                    time.sleep(1.5)
                continue
            try:
                self.process(job)
            except store.Superseded:
                # Зона была поставлена на паузу или отредактирована во время расчёта — тихо отменяем.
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
    """Точка входа CLI для запуска фонового воркера мониторинга."""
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
