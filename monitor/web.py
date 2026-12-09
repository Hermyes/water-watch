import csv
import io
import json
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from flask import Flask, Response, abort, jsonify, render_template, request, send_file

from . import store, weekly
from .config import ARCHIVE_START, COVERAGE, DATA, STANDARD_KM2, data_file, monday, now

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
store.initialize()


@lru_cache(maxsize=256)
def comparison(payload):
    a, b = json.loads(payload)
    return weekly.pair(a, b)


@lru_cache(maxsize=96)
def trend(payload):
    return weekly.series(json.loads(payload))


@lru_cache(maxsize=128)
def alerts(payload):
    items = json.loads(payload)
    folder = DATA / "derived"
    folder.mkdir(parents=True, exist_ok=True)
    return weekly.signals(*items, folder / f"signals-{uuid4().hex}.tif")


def decode_week():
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
    return store.weeks(conn, zone["id"], zone["revision"], str(start), str(end))


def selected_data(conn, zone, week):
    history = week_map(conn, zone, week - timedelta(weeks=2), week)
    previous_week = str(week - timedelta(weeks=1))
    earlier = history.get(previous_week)
    current = history.get(str(week))
    change = comparison(json.dumps([earlier, current], sort_keys=True))
    events = []
    if zone["kind"] == "inland" and week < monday(now().date()):
        triplet = [history.get(str(week - timedelta(weeks=i))) for i in (2, 1, 0)]
        if all(triplet):
            events = alerts(json.dumps(triplet, sort_keys=True))
    job = conn.execute("SELECT due, token, error FROM jobs WHERE zone=? AND revision=? AND week=?",
                       (zone["id"], zone["revision"], str(week))).fetchone()
    valid = current and current["coverage"] >= COVERAGE
    status = ("alert" if events else "ready" if valid else "partial" if current and current["days"]
              else "empty" if current else "pending")
    return {"selected": current, "previous": earlier, "change": change, "alerts": events,
            "status": status, "last_day": store.last_observation(conn, zone["id"], zone["revision"]),
            "error": job["error"] if job else None, "running": bool(job and job["token"])}


def body():
    if not request.is_json:
        abort(415)
    data = request.get_json()
    if not isinstance(data, dict):
        abort(400)
    return data


@app.get("/")
def index():
    return render_template("index.html", settings={
        "currentWeek": str(monday(now().date())), "today": str(now().date()),
        "earliest": str(ARCHIVE_START), "standard": STANDARD_KM2,
    })


@app.get("/api/overview")
def overview():
    with store.db() as conn:
        dates = conn.execute("""
            SELECT max(r.week) FROM results r JOIN zones z ON z.id=r.zone AND z.revision=r.revision
            WHERE z.visible=1
        """).fetchone()
        week = decode_week() if request.args.get("week") else (
            date.fromisoformat(dates[0]) if dates[0] else monday(now().date())
        )
        rows = [store.zone_dict(row) for row in conn.execute("SELECT * FROM zones ORDER BY id")]
        results = []
        for zone in rows:
            row = selected_data(conn, zone, week)
            row["alert_count"] = len(row.pop("alerts"))
            results.append(zone | row)
    today = now().date()
    return jsonify(week=str(week), zones=results, current_week=str(monday(today)), today=str(today))


@app.post("/api/zones")
def create():
    try:
        return jsonify(store.create(body())), 201
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@app.patch("/api/zones/<int:zone_id>")
def change_zone(zone_id):
    try:
        zone = store.update(zone_id, body())
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    if zone is None:
        abort(404)
    return jsonify(zone)


def find_zone(conn, zone_id):
    item = conn.execute("SELECT * FROM zones WHERE id=?", (zone_id,)).fetchone()
    if item is None:
        abort(404)
    return store.zone_dict(item)


@app.get("/api/zones/<int:zone_id>")
def details(zone_id):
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


@app.get("/api/zones/<int:zone_id>/difference.png")
def difference(zone_id):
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
                         change.get("delta_ha"), change.get("delta_percent"), row["partial"],
                         "|".join(row["days"]), "|".join(scene["id"] for scene in row["scenes"]), row.get("version")])
    return Response("\ufeff" + output.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": f"attachment; filename=zone-{zone_id}-weeks.csv",
    })


@app.get("/api/zones/<int:zone_id>/signals.geojson")
def export_signals(zone_id):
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
    file = Path(reference)
    if file.parts[0] not in {"zones", "demo"} or file.name not in {"water.tif", "water.png", "rgb.png"}:
        abort(404)
    try:
        asset = data_file(reference)
    except ValueError:
        abort(404)
    if not asset.is_file():
        abort(404)
    return send_file(asset)
