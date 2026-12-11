"""Веб-приложение Flask: страницы панели мониторинга, JSON API, превью, экспорт CSV/GeoJSON и выдача растров."""

import atexit
import csv
import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import time
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from flask import Flask, Response, abort, jsonify, render_template, request, send_file
from rasterio.errors import RasterioError
from requests import RequestException

from . import store, weekly
from .config import ARCHIVE_START, COVERAGE, DATA, ROOT, STANDARD_KM2, data_file, monday, now
from .preview import catalog_preview

app = Flask(__name__)
# Ограничиваем размер тела запросов (64 КБ достаточно для JSON-форм зон).
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
store.initialize()

# Управление встроенным фоновым процессом воркера (отдельный процесс не блокирует GIL веб-сервера).
_worker_lock = threading.Lock()
_worker_process: subprocess.Popen | None = None
_worker_log = None


@lru_cache(maxsize=1)
def ml_available() -> bool:
    """Проверить, установлены ли зависимости нейросети (PyTorch и segmentation-models-pytorch)."""
    return (importlib.util.find_spec("torch") is not None
            and importlib.util.find_spec("segmentation_models_pytorch") is not None)


def _autoworker_allowed() -> bool:
    """Определить, разрешён ли автозапуск встроенного ML-воркера в текущем процессе."""
    if os.environ.get("WATERWATCH_AUTOWORKER", "1") == "0":
        return False
    if app.testing or "unittest" in sys.modules or "pytest" in sys.modules:
        return False
    if app.debug and os.environ.get("WERKZEUG_RUN_MAIN") != "true":
        return False
    return ml_available()


def _stop_worker() -> None:
    """Корректно завершить дочерний процесс воркера при остановке веб-сервера."""
    global _worker_process, _worker_log
    proc = _worker_process
    _worker_process = None
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    if _worker_log is not None:
        try:
            _worker_log.close()
        except OSError:
            pass
        _worker_log = None


atexit.register(_stop_worker)


def ensure_worker() -> bool:
    """Однократно запустить фоновый подпроцесс monitor.worker (если доступны ML-зависимости)."""
    global _worker_process, _worker_log
    if not _autoworker_allowed():
        return False
    with _worker_lock:
        if _worker_process is not None and _worker_process.poll() is None:
            return True
        DATA.mkdir(parents=True, exist_ok=True)
        if _worker_log is not None:
            try:
                _worker_log.close()
            except OSError:
                pass
        _worker_log = (DATA / "worker.log").open("a", encoding="utf-8")
        env = os.environ.copy()
        env["WATERWATCH_DATA"] = str(DATA)
        _worker_process = subprocess.Popen(
            [sys.executable, "-m", "monitor.worker"],
            cwd=str(ROOT),
            env=env,
            stdout=_worker_log,
            stderr=subprocess.STDOUT,
        )
        return True


def wake_worker() -> None:
    """Убедиться, что фоновый процесс воркера запущен для обработки новых задач."""
    ensure_worker()


@app.before_request
def _start_background_worker():
    """Автоматически поднимать встроенный воркер при работе панели без отдельного терминала."""
    ensure_worker()


@lru_cache(maxsize=256)
def comparison(payload):
    """Кэшированное сравнение пары недель (ключ — сериализованный JSON с версиями масок)."""
    a, b = json.loads(payload)
    return weekly.pair(a, b)


@lru_cache(maxsize=96)
def trend(payload):
    """Кэшированный расчёт временного ряда площади воды на общей наблюдаемой области."""
    return weekly.series(json.loads(payload))


@lru_cache(maxsize=128)
def alerts(payload):
    """Кэшированный поиск участков устойчивого отступления воды по тройке последовательных недель."""
    items = json.loads(payload)
    folder = DATA / "derived"
    folder.mkdir(parents=True, exist_ok=True)
    return weekly.signals(*items, folder / f"signals-{uuid4().hex}.tif")


def decode_week():
    """Разобрать параметр ?week=YYYY-MM-DD из URL и проверить, что это понедельник в допустимом диапазоне."""
    raw = request.args.get("week")
    if not raw:
        return monday(now().date())
    try:
        chosen = date.fromisoformat(raw)
    except ValueError:
        abort(400, "Неделя должна быть датой.")
    if not monday(ARCHIVE_START) <= chosen <= monday(now().date()) or chosen.weekday():
        abort(400, "Выберите понедельник в доступном диапазоне.")
    return chosen


def week_map(conn, zone, start, end):
    """Получить недельные результаты зоны за интервал дат для её текущей ревизии."""
    return store.weeks(conn, zone["id"], zone["revision"], str(start), str(end))


def selected_data(conn, zone, week):
    """Собрать сводку зоны за выбранную неделю: текущее и прошлое наблюдения, изменение, сигналы и статус."""
    history = week_map(conn, zone, week - timedelta(weeks=2), week)
    previous_week = str(week - timedelta(weeks=1))
    earlier = history.get(previous_week)
    current = history.get(str(week))
    change = comparison(json.dumps([earlier, current], sort_keys=True))
    events = []
    # Сигналы об отступлении формируются только для внутренних водоёмов и закрытых недель (без влияния приливов).
    if zone["kind"] == "inland" and week < monday(now().date()):
        triplet = [history.get(str(week - timedelta(weeks=i))) for i in (2, 1, 0)]
        if all(triplet):
            events = alerts(json.dumps(triplet, sort_keys=True))
    job = conn.execute(
        "SELECT due, token, error, progress, stage FROM jobs WHERE zone=? AND revision=? AND week=?",
        (zone["id"], zone["revision"], str(week)),
    ).fetchone()
    valid = current and current["coverage"] >= COVERAGE
    running = bool(job and job["token"])
    queued = bool(zone["enabled"] and job and (running or (not current and job["due"] <= time.time() + 1)))
    status = ("alert" if events else "ready" if valid else "partial" if current and current["days"]
              else "empty" if current else "pending")
    return {"selected": current, "previous": earlier, "change": change, "alerts": events,
            "status": status, "last_day": store.last_observation(conn, zone["id"], zone["revision"]),
            "error": job["error"] if job else None, "running": running, "queued": queued,
            "progress": round(job["progress"] or 0) if running else 0,
            "stage": job["stage"] if running else ("В очереди на расчёт…" if queued else None),
            "queue_pending": store.pending_weeks(conn, zone["id"], zone["revision"]) if zone["enabled"] else 0,
            "active_job": store.active_job(conn, zone["id"], zone["revision"]) if zone["enabled"] else None,
            "ml_available": ml_available()}


MONTHS = ("янв.", "фев.", "мар.", "апр.", "мая", "июня", "июля", "авг.", "сент.", "окт.", "нояб.", "дек.")


@app.template_filter("shortdate")
def short_date(value):
    """Отформатировать ISO-дату в короткий русский вид (например, «25 авг. 2025»)."""
    if not value:
        return "—"
    day = value if isinstance(value, date) else date.fromisoformat(value[:10])
    return f"{day.day} {MONTHS[day.month-1]} {day.year}"


@app.template_filter("number")
def number(value, suffix=""):
    """Отформатировать число в русской локали с неразрывным пробелом и запятой."""
    return "—" if value is None else f"{value:,.1f}".replace(",", "\u00a0").replace(".", ",") + suffix


@app.template_filter("delta")
def delta(value, suffix=""):
    """Отформатировать изменение со знаком «+» или типографским минусом «−»."""
    if value is None:
        return "—"
    sign = "−" if value < 0 else "+" if value > 0 else ""
    return sign + number(abs(value), suffix)


def selected_week(conn, zone_id=None):
    """Выбрать неделю из параметров запроса или автоматически перейти к последней неделе с готовым снимком."""
    if request.args.get("week"):
        return decode_week()
    frame = store.last_frame(conn, zone_id)
    return date.fromisoformat(frame["week"]) if frame else monday(now().date())


def page_context(section, week, zone=None, **extra):
    """Подготовить общий контекст шаблонов (навигация по неделям и настройки для JS)."""
    today = now().date()
    return {
        "section": section, "week": str(week), "week_end": week + timedelta(days=6),
        "current": str(monday(today)), "previous": str(week-timedelta(weeks=1)),
        "next": str(week+timedelta(weeks=1)), "zone": zone,
        "settings": {"week": str(week), "today": str(today), "currentWeek": str(monday(today)),
                     "earliest": str(ARCHIVE_START), "standard": STANDARD_KM2},
        **extra,
    }


def overview_rows(conn, week):
    """Собрать список всех зон со статусами, метриками и миниатюрами за выбранную неделю."""
    results = []
    for item in conn.execute("SELECT * FROM zones ORDER BY id"):
        zone = store.zone_dict(item)
        measurement = selected_data(conn, zone, week)
        measurement["alert_count"] = len(measurement["alerts"])
        results.append(zone | measurement | {
            "frame": store.last_frame(conn, zone["id"], week) or store.last_frame(conn, zone["id"]),
        })
    return results


def public_rows(conn, week):
    """Вернуть только видимые (не скрытые из сводки) зоны."""
    return [zone for zone in overview_rows(conn, week) if zone["visible"]]


def body():
    """Проверить, что тело HTTP-запроса является JSON-объектом, и вернуть его."""
    if not request.is_json:
        abort(415)
    data = request.get_json()
    if not isinstance(data, dict):
        abort(400)
    return data


@app.get("/")
def index():
    """Главная страница — сводка всех зон и ключевых метрик за выбранную неделю."""
    with store.db() as conn:
        week = selected_week(conn)
        zones = overview_rows(conn, week)
    return render_template("index.html", **page_context("index", week, zones=zones))


@app.get("/map")
def map_page():
    """Страница интерактивной карты со всеми видимыми зонами мониторинга."""
    with store.db() as conn:
        week = selected_week(conn)
        zones = public_rows(conn, week)
    return render_template("map.html", **page_context("map_page", week, zones=zones))


@app.get("/compare")
def compare_page():
    """Страница сравнительного анализа изменения площади воды до трёх зон одновременно."""
    with store.db() as conn:
        week = selected_week(conn)
        zones = public_rows(conn, week)
    requested = request.args.getlist("zone", type=int)
    chosen = [zone for zone in zones if zone["id"] in requested][:3] if requested else zones[:2]
    return render_template("compare.html", **page_context("compare_page", week, zones=zones, chosen=chosen))


@app.get("/signals")
def signal_page():
    """Журнал подтверждённых участков отступления воды, отсортированных по площади."""
    with store.db() as conn:
        week = selected_week(conn)
        zones = public_rows(conn, week)
    signals = [(zone, i, item) for zone in zones for i, item in enumerate(zone["alerts"], 1)]
    signals.sort(key=lambda row: -row[2]["area_ha"])
    return render_template("signals.html", **page_context("signal_page", week, signals=signals))


@app.get("/zones/<int:zone_id>")
def zone_page(zone_id):
    """Подробная страница зоны: спутниковые снимки, слои, динамика, карта, сигналы и экспорт."""
    with store.db() as conn:
        zone = find_zone(conn, zone_id)
        week = selected_week(conn, zone_id)
        result = selected_data(conn, zone, week)
        latest = store.last_frame(conn, zone_id)
        image = result["selected"]
        if not image or not image.get("days") or not image.get("rgb") or not data_file(image["rgb"]).is_file():
            image = store.last_frame(conn, zone_id, week) or latest
    return render_template("zone.html", **page_context(
        "zone_page", week, zone=zone, result=result, frame=image, latest=latest,
        selected_signal=request.args.get("signal", 0, type=int),
        prefer_preview=not image or image["coverage"] < COVERAGE,
    ))


@app.get("/api/overview")
def overview():
    """JSON-эндпоинт сводки всех зон за выбранную неделю."""
    with store.db() as conn:
        week = selected_week(conn)
        results = overview_rows(conn, week)
    today = now().date()
    return jsonify(week=str(week), zones=results, current_week=str(monday(today)), today=str(today))


@app.post("/api/zones")
def create():
    """Создать новую зону наблюдения по JSON-параметрам из редактора."""
    try:
        zone = store.create(body())
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    wake_worker()
    return jsonify(zone), 201


@app.patch("/api/zones/<int:zone_id>")
def change_zone(zone_id):
    """Обновить параметры, границы, паузу или видимость существующей зоны."""
    try:
        zone = store.update(zone_id, body())
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    if zone is None:
        abort(404)
    if zone["enabled"]:
        wake_worker()
    return jsonify(zone)


@app.get("/api/zones/<int:zone_id>/status")
def zone_status(zone_id):
    """Лёгкий эндпоинт живого статуса и прогресса расчёта выбранной недели зоны."""
    week = decode_week()
    with store.db() as conn:
        zone = find_zone(conn, zone_id)
        row = store.latest(conn, zone["id"], zone["revision"], str(week))
        current = json.loads(row["payload"]) if row else None
        job = conn.execute(
            "SELECT due, token, error, progress, stage FROM jobs WHERE zone=? AND revision=? AND week=?",
            (zone["id"], zone["revision"], str(week)),
        ).fetchone()
        pending = store.pending_weeks(conn, zone["id"], zone["revision"]) if zone["enabled"] else 0
        active = store.active_job(conn, zone["id"], zone["revision"]) if zone["enabled"] else None
        busy = store.busy_job(conn)
    running = bool(job and job["token"])
    queued = bool(zone["enabled"] and job and (running or (not current and job["due"] <= time.time() + 1)))
    return jsonify(
        zone_id=zone["id"],
        week=str(week),
        enabled=bool(zone["enabled"]),
        has_result=current is not None,
        sequence=row["sequence"] if row else 0,
        running=running,
        queued=queued,
        progress=round(job["progress"] or 0) if running else 0,
        stage=job["stage"] if running else ("В очереди на расчёт…" if queued else None),
        error=job["error"] if job else None,
        queue_pending=pending,
        active_job=active,
        busy_job=busy if busy and busy["zone"] != zone["id"] else None,
        ml_available=ml_available(),
    )


@app.get("/api/status")
def all_status():
    """Лёгкий эндпоинт живого статуса активных и ожидающих расчётов по всем зонам для обзора."""
    week = decode_week()
    items = []
    with store.db() as conn:
        for row in conn.execute("SELECT id, revision, enabled, visible FROM zones ORDER BY id"):
            latest = store.latest(conn, row["id"], row["revision"], str(week))
            job = conn.execute(
                "SELECT due, token, error, progress, stage FROM jobs WHERE zone=? AND revision=? AND week=?",
                (row["id"], row["revision"], str(week)),
            ).fetchone()
            running = bool(job and job["token"])
            queued = bool(row["enabled"] and job and (running or (not latest and job["due"] <= time.time() + 1)))
            active = store.active_job(conn, row["id"], row["revision"]) if row["enabled"] else None
            pending = store.pending_weeks(conn, row["id"], row["revision"]) if row["enabled"] else 0
            items.append({
                "id": row["id"],
                "has_result": latest is not None,
                "sequence": latest["sequence"] if latest else 0,
                "running": running,
                "queued": queued,
                "progress": round((job["progress"] if running else (active["progress"] if active else 0)) or 0),
                "stage": job["stage"] if running else (active["stage"] if active else ("В очереди…" if queued else None)),
                "queue_pending": pending,
                "error": job["error"] if job else None,
            })
    return jsonify(week=str(week), zones=items, ml_available=ml_available())


def find_zone(conn, zone_id):
    """Найти зону по идентификатору или вернуть HTTP 404."""
    item = conn.execute("SELECT * FROM zones WHERE id=?", (zone_id,)).fetchone()
    if item is None:
        abort(404)
    return store.zone_dict(item)


@app.get("/api/zones/<int:zone_id>")
def details(zone_id):
    """Вернуть детальные данные зоны и 8-недельный ряд точек для построения графиков."""
    week = decode_week()
    start = week - timedelta(weeks=7)
    with store.db() as conn:
        zone = find_zone(conn, zone_id)
        result = selected_data(conn, zone, week)
        values = week_map(conn, zone, start - timedelta(weeks=1), week)
        old = date.fromisocalendar(week.isocalendar().year - 1, min(52, week.isocalendar().week), 1)
        last_year = week_map(conn, zone, old, old).get(str(old))
    points = []
    for i in range(8):
        day = start + timedelta(weeks=i)
        item = values.get(str(day), {})
        earlier = values.get(str(day - timedelta(weeks=1)))
        delta = comparison(json.dumps([earlier, item], sort_keys=True))
        points.append({"week": str(day), "water_ha": item.get("water_ha"), "coverage": item.get("coverage"),
                       "partial": item.get("partial", False),
                       "delta_percent": delta.get("delta_percent") if not item.get("partial") else None})
    payload = [value for key, value in values.items() if key >= str(start)]
    return jsonify(zone=zone, points=points, trend=trend(json.dumps(payload, sort_keys=True)),
                   last_year=last_year, **result)


@lru_cache(maxsize=32)
def lookup_preview(bbox, day, _hour):
    """Кэшировать обзорный снимок из каталога Sentinel-2 на один час."""
    return catalog_preview(list(bbox), day)


@app.get("/api/zones/<int:zone_id>/preview")
def preview_image(zone_id):
    """Вернуть быстрое обзорное изображение Sentinel-2 (без запуска нейросети) для зоны без расчёта."""
    week = decode_week()
    before = request.args.get("before")
    with store.db() as conn:
        zone = find_zone(conn, zone_id)
    instant = now()
    try:
        end = min(week+timedelta(days=6), instant.date())
        if before:
            end = min(end, date.fromisoformat(before))
        preview = lookup_preview(tuple(zone["bbox"]), end,
                                 instant.replace(minute=0, second=0, microsecond=0))
    except (RequestException, OSError, RasterioError, ValueError):
        app.logger.exception("Ошибка обзорного снимка зоны %s", zone_id)
        return jsonify(error="Каталог снимков временно недоступен."), 503
    if preview is None:
        return jsonify(error="В каталоге нет обзорного кадра за выбранный период."), 404
    day, contents = preview
    return Response(contents, mimetype="image/png",
                    headers={"X-Observation-Day": day, "Cache-Control": "public, max-age=900"})


@app.get("/api/zones/<int:zone_id>/difference.png")
def difference(zone_id):
    """Сформировать и закэшировать PNG-слой изменений (потеря/прирост воды) к предыдущей неделе."""
    week = decode_week()
    with store.db() as conn:
        zone = find_zone(conn, zone_id)
        scope = week_map(conn, zone, week - timedelta(weeks=1), week)
    a = scope.get(str(week - timedelta(weeks=1)), {})
    b = scope.get(str(week), {})
    if not a.get("mask") or not b.get("mask"):
        abort(404)
    folder = DATA / "derived"
    folder.mkdir(parents=True, exist_ok=True)
    ref = f"{zone_id}-{zone['revision']}-{week}-{a['sequence']}-{b['sequence']}"
    target = folder / f"{ref}.png"
    if not target.is_file():
        scratch = folder / f"{uuid4().hex}.png"
        weekly.pair(a, b, bbox=zone["bbox"], overlay=scratch)
        if not scratch.exists():
            abort(404)
        try:
            scratch.replace(target)
        except PermissionError:
            if not target.exists():
                raise
            scratch.unlink(missing_ok=True)
    return send_file(target)


@app.get("/api/zones/<int:zone_id>/export.csv")
def export(zone_id):
    """Выгрузить недельную историю наблюдений зоны в CSV с BOM для корректного открытия в Excel."""
    with store.db() as conn:
        zone = find_zone(conn, zone_id)
        scope = week_map(conn, zone, monday(date.fromisoformat(zone["start_date"])), monday(now().date()))
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["week_utc", "observed_water_ha", "coverage", "comparable_ha", "delta_ha",
                     "delta_percent", "partial", "observation_days", "scene_ids", "version"])
    for date_text, row in scope.items():
        previous = scope.get(str(date.fromisoformat(date_text) - timedelta(weeks=1)))
        change = comparison(json.dumps([previous, row], sort_keys=True))
        writer.writerow([date_text, row["water_ha"], row["coverage"], change.get("common_ha"),
                         change.get("delta_ha"), change.get("delta_percent"), row.get("partial", False),
                         "|".join(row["days"]), "|".join(scene["id"] for scene in row["scenes"]), row.get("version")])
    return Response("\ufeff" + output.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": f"attachment; filename=zone-{zone_id}-weeks.csv",
    })


@app.get("/api/zones/<int:zone_id>/signals.geojson")
def export_signals(zone_id):
    """Выгрузить полигоны подтверждённых сигналов отступления воды в формате GeoJSON (WGS84)."""
    week = decode_week()
    with store.db() as conn:
        zone = find_zone(conn, zone_id)
        items = selected_data(conn, zone, week)["alerts"]
    response = jsonify(type="FeatureCollection", features=[{
        "type": "Feature", "geometry": item["geometry"],
        "properties": {k: v for k, v in item.items() if k != "geometry"},
    } for item in items])
    response.headers["Content-Disposition"] = f"attachment; filename=zone-{zone_id}-{week}.geojson"
    return response


@app.get("/products/<path:reference>")
def products(reference):
    """Безопасно отдать готовый растровый продукт (water.tif, water.png или rgb.png) из demo или .data."""
    file = Path(reference)
    # Белый список корневых директорий и имён файлов исключает выдачу БД или системных файлов.
    if file.parts[0] not in {"zones", "demo"} or file.name not in {"water.tif", "water.png", "rgb.png"}:
        abort(404)
    try:
        asset = data_file(reference)
    except ValueError:
        abort(404)
    if not asset.is_file():
        abort(404)
    return send_file(asset)
