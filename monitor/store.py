"""Хранилище SQLite: зоны мониторинга, версионированные результаты недель и очередь заданий воркера."""

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import date, timedelta
from math import cos, isfinite, pi, radians

from .config import ARCHIVE_START, COVERAGE, DATA, DEMO, MAX_KM2, MIN_KM2, POLL_MINUTES, STANDARD_KM2, data_file, monday, now

# Схема базы данных: пользовательские зоны, история расчётов по ревизиям и очередь заданий с блокировками.
SCHEMA = """
CREATE TABLE IF NOT EXISTS zones (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL, bbox TEXT NOT NULL, area REAL NOT NULL, kind TEXT NOT NULL,
    start_date TEXT NOT NULL, enabled INTEGER NOT NULL, visible INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1, archive INTEGER NOT NULL DEFAULT 0,
    paused_at TEXT, checked_at TEXT
);
CREATE TABLE IF NOT EXISTS results (
    zone INTEGER NOT NULL REFERENCES zones(id), revision INTEGER NOT NULL, week TEXT NOT NULL,
    fingerprint TEXT NOT NULL, payload TEXT NOT NULL, sequence INTEGER NOT NULL,
    PRIMARY KEY (zone, revision, week, sequence)
);
CREATE TABLE IF NOT EXISTS jobs (
    zone INTEGER NOT NULL REFERENCES zones(id), revision INTEGER NOT NULL, week TEXT NOT NULL,
    due REAL NOT NULL, token TEXT, failures INTEGER NOT NULL DEFAULT 0, error TEXT,
    progress REAL NOT NULL DEFAULT 0, stage TEXT,
    PRIMARY KEY (zone, revision, week)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


@contextmanager
def db():
    """Открыть транзакционное соединение с SQLite с включённой проверкой внешних ключей."""
    DATA.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATA / "monitor.sqlite3", timeout=20)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def initialize():
    """Создать таблицы (в режиме WAL) и однократно импортировать демонстрационный архив из demo/manifest.json."""
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        # Автоматическая миграция старых БД: добавляем колонки прогресса при их отсутствии.
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
        if "progress" not in columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN progress REAL NOT NULL DEFAULT 0")
        if "stage" not in columns:
            conn.execute("ALTER TABLE jobs ADD COLUMN stage TEXT")
        if not (DEMO / "manifest.json").is_file():
            return
        manifest = json.loads((DEMO / "manifest.json").read_text(encoding="utf-8"))
        # Запись 'seed' гарантирует, что демо-зоны добавляются только при первом запуске пустой БД.
        with_seed = conn.execute("INSERT OR IGNORE INTO settings VALUES ('seed', '1')").rowcount
        if not with_seed:
            return
        for zone in manifest["zones"]:
            cursor = conn.execute(
                "INSERT INTO zones(name,bbox,area,kind,start_date,enabled,visible,archive) VALUES(?,?,?,?,?,0,1,1)",
                (zone["name"], json.dumps(zone["bbox"]), area_km2(zone["bbox"]), zone["kind"], zone["start_date"]),
            )
            for item in zone["weeks"]:
                conn.execute("INSERT INTO results VALUES(?,1,?,?,?,1)", (
                    cursor.lastrowid, item["week"], item["fingerprint"], json.dumps(item, ensure_ascii=False),
                ))


def area_km2(bbox):
    """Оценить площадь сферического прямоугольника (west, south, east, north) на сфере Земли в км²."""
    w, s, e, n = bbox
    return 6371.0088**2 * (e-w) * pi/180 * 2 * cos(radians((n+s)/2)) * cos(radians(90-(n-s)/2))


def zone_fields(form):
    """Провалидировать входные поля создания/редактирования зоны и вернуть нормализованный кортеж."""
    bbox = form.get("bbox")
    if not isinstance(bbox, list) or len(bbox) != 4:
        raise ValueError("Укажите четыре координаты зоны.")
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not isfinite(v) for v in bbox):
        raise ValueError("Координаты должны быть числами.")
    w, s, e, n = bbox
    if not (-180 <= w < e <= 180 and -84 <= s < n <= 84 and e-w <= 30 and n-s <= 30):
        raise ValueError("Укажите прямоугольник со сторонами до 30°, между −84° и 84°, без пересечения 180-го меридиана.")
    area = area_km2(bbox)
    if not MIN_KM2 <= area <= MAX_KM2:
        raise ValueError("Площадь зоны должна быть от 1 га до 100 000 км².")
    name = form.get("name")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
        raise ValueError("Введите название длиной до 80 символов.")
    try:
        start = date.fromisoformat(form.get("start_date", ""))
    except (TypeError, ValueError):
        raise ValueError("Укажите дату начала наблюдений.") from None
    if not ARCHIVE_START <= start <= now().date():
        raise ValueError(f"Выберите дату от {ARCHIVE_START} до сегодняшнего дня.")
    if form.get("kind") not in {"inland", "marine"}:
        raise ValueError("Выберите тип зоны.")
    return name.strip(), json.dumps(bbox), area, form["kind"], str(start)


def zone_dict(row):
    """Преобразовать строку таблицы zones в словарь с распарсенным bbox и флагом крупной зоны."""
    return dict(row) | {"bbox": json.loads(row["bbox"]), "large": row["area"] > STANDARD_KM2}


def future_archives(conn, zone, since=None):
    """Поставить в очередь jobs все ISO-недели от даты начала зоны до текущей недели."""
    start = max(monday(date.fromisoformat(zone["start_date"])), since or monday(ARCHIVE_START))
    day = monday(now().date())
    stamp = time.time()
    while day >= start:
        conn.execute("""
            INSERT INTO jobs(zone, revision, week, due) VALUES (?, ?, ?, ?)
            ON CONFLICT(zone, revision, week) DO NOTHING
        """, (zone["id"], zone["revision"], str(day), stamp))
        day -= timedelta(days=7)


def create(form):
    """Создать новую активную зону и запланировать расчёт её архивных и текущих недель."""
    fields = zone_fields(form)
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""
            INSERT INTO zones(name,bbox,area,kind,start_date,enabled,visible)
            VALUES(?,?,?,?,?,1,1) RETURNING *
        """, fields).fetchone()
        future_archives(conn, row)
        # Если воркер занят старой архивной неделей (>35 дней) другой зоны, мягко уступаем очередь новичку
        # (уже посчитанные чанки сохранены в дисковом кэше и не пропадут).
        recent_cutoff = str(monday(now().date() - timedelta(days=35)))
        conn.execute("""
            UPDATE jobs SET token=NULL, progress=0, stage=NULL, due=?
            WHERE token IS NOT NULL AND zone!=? AND week<?
        """, (time.time(), row["id"], recent_cutoff))
        return zone_dict(row)


def update(zone_id, form):
    """Обновить параметры зоны, состояние паузы или видимости с сохранением согласованности очереди."""
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT * FROM zones WHERE id=?", (zone_id,)).fetchone()
        if old is None:
            return None
        previous = zone_dict(old)
        merged = {**previous, **form}
        normalized = zone_fields(merged)
        # Изменение геометрии, типа водоёма или даты начала увеличивает ревизию, отменяя старые расчёты.
        revision = old["revision"] + (normalized[1] != old["bbox"] or
                                      normalized[3] != old["kind"] or normalized[4] != old["start_date"])
        visible, enabled = merged["visible"], merged["enabled"]
        if any(key in form and type(form[key]) is not bool for key in ("visible", "enabled")):
            raise ValueError("Некорректное состояние зоны.")
        paused = now().isoformat() if not enabled and old["enabled"] else old["paused_at"]
        if enabled:
            paused = None
        row = conn.execute("""
            UPDATE zones SET name=?,bbox=?,area=?,kind=?,start_date=?,visible=?,enabled=?,
                revision=?,paused_at=? WHERE id=? RETURNING *
        """, (*normalized, int(visible), int(enabled), revision, paused, zone_id)).fetchone()
        # При постановке на паузу сбрасываем токены активных заданий, чтобы воркер не опубликовал устаревший итог.
        if not enabled and old["enabled"]:
            conn.execute("UPDATE jobs SET token=NULL,progress=0,stage=NULL,due=? WHERE zone=? AND token IS NOT NULL",
                         (time.time(), zone_id))
        # При возобновлении или смене ревизии ставим в очередь пропущенные и свежие недели.
        if enabled and (not old["enabled"] or revision != old["revision"]):
            future_archives(conn, row)
            threshold = old["paused_at"][:10] if old["paused_at"] else str(now().date()-timedelta(days=35))
            conn.execute("UPDATE jobs SET due=?,token=NULL,progress=0,stage=NULL WHERE zone=? AND revision=? AND week>=?",
                         (time.time(), zone_id, revision, str(monday(date.fromisoformat(threshold)))))
        return zone_dict(row)


def claim():
    """Атомарно забрать следующее приоритетное задание для воркера и выдать ему аренду (токен) на 15 минут."""
    stamp = time.time()
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for zone in conn.execute("SELECT * FROM zones WHERE enabled=1").fetchall():
            future_archives(conn, zone, monday(now().date()))
        # Приоритет:
        # 1) новые зоны, у которых ещё нет ни одного результата (чтобы они не стояли за чужим архивом);
        # 2) стандартные зоны (≤1200 км²) перед гигантскими;
        # 3) свежие недели (последние 35 дней) перед глубоким архивом;
        # 4) от более свежих недель к старым.
        recent_cutoff = str(monday(now().date() - timedelta(days=35)))
        job = conn.execute("""
            SELECT j.* FROM jobs j JOIN zones z ON z.id=j.zone AND z.revision=j.revision
            WHERE z.enabled=1 AND j.due<=?
            ORDER BY
                (NOT EXISTS (SELECT 1 FROM results r WHERE r.zone=j.zone AND r.revision=j.revision)) DESC,
                (z.area <= ?) DESC,
                (j.week >= ?) DESC,
                j.week DESC,
                j.due ASC,
                j.zone ASC
            LIMIT 1
        """, (stamp, STANDARD_KM2, recent_cutoff)).fetchone()
        if job is None:
            return None
        token = uuid.uuid4().hex
        conn.execute(
            "UPDATE jobs SET due=?,token=?,progress=2,stage=? WHERE zone=? AND revision=? AND week=?",
            (stamp+900, token, "Запуск обработки…", *job_key(job)),
        )
        zone = conn.execute("SELECT * FROM zones WHERE id=?", (job["zone"],)).fetchone()
        return dict(job) | {"token": token, "spec": zone_dict(zone)}


def job_key(job):
    """Вернуть составной первичный ключ задания (zone, revision, week)."""
    return job["zone"], job["revision"], job["week"]


def current(conn, job):
    """Проверить, что задание всё ещё активно, принадлежит текущему воркеру и зона не на паузе."""
    return conn.execute("""
        SELECT 1 FROM jobs j JOIN zones z ON z.id=j.zone AND z.revision=j.revision
        WHERE j.zone=? AND j.revision=? AND j.week=? AND j.token=? AND z.enabled=1
    """, (*job_key(job), job["token"])).fetchone() is not None


class Superseded(Exception):
    """Исключение при отмене задания: зона поставлена на паузу, изменена или перехвачена другим воркером."""


def heartbeat(job):
    """Продлить аренду выполняющегося задания на 15 минут или прервать его, если оно устарело."""
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not current(conn, job):
            raise Superseded()
        conn.execute("UPDATE jobs SET due=? WHERE zone=? AND revision=? AND week=?",
                     (time.time()+900, *job_key(job)))


def progress(job, percent: float, stage: str):
    """Обновить процент выполнения и текстовый этап задания, одновременно продлевая аренду."""
    clamped = max(0.0, min(100.0, float(percent)))
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not current(conn, job):
            raise Superseded()
        conn.execute(
            "UPDATE jobs SET due=?,progress=?,stage=? WHERE zone=? AND revision=? AND week=?",
            (time.time()+900, clamped, stage, *job_key(job)),
        )


def finish(job, fingerprint=None, payload=None, error=None):
    """Сохранить результат (или ошибку с экспоненциальной задержкой повтора) и запланировать следующую проверку."""
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not current(conn, job):
            raise Superseded()
        key = job_key(job)
        previous = latest(conn, *key)
        if payload is not None and (not previous or previous["fingerprint"] != fingerprint):
            seq = previous["sequence"] + 1 if previous else 1
            conn.execute("INSERT INTO results VALUES(?,?,?,?,?,?)",
                         (*key, fingerprint, json.dumps(payload, ensure_ascii=False), seq))
        # Последние 35 дней перепроверяются каждые 30 минут, старые закрытые недели — остаются в архиве.
        recent = date.fromisoformat(job["week"]) >= monday(now().date()-timedelta(days=35))
        resume = time.time() + (min(3600, 60 * 2**min(6, job["failures"])) if error
                               else POLL_MINUTES*60 if recent else 10*365*24*3600)
        conn.execute(
            "UPDATE jobs SET due=?,token=NULL,failures=?,error=?,progress=0,stage=NULL "
            "WHERE zone=? AND revision=? AND week=?",
            (resume, (job["failures"]+1) if error else 0, error, *key),
        )
        if not error:
            conn.execute("UPDATE zones SET checked_at=? WHERE id=?", (now().isoformat(), job["zone"]))


def pending_weeks(conn, zone_id, revision):
    """Подсчитать число недель зоны, которые сейчас выполняются или ждут первого расчёта в очереди."""
    stamp = time.time()
    row = conn.execute("""
        SELECT COUNT(*) AS total FROM jobs j
        WHERE j.zone=? AND j.revision=?
          AND (j.token IS NOT NULL OR (
              j.due<=? AND NOT EXISTS (
                  SELECT 1 FROM results r WHERE r.zone=j.zone AND r.revision=j.revision AND r.week=j.week
              )
          ))
    """, (zone_id, revision, stamp)).fetchone()
    return int(row["total"]) if row else 0


def active_job(conn, zone_id, revision):
    """Вернуть текущее выполняющееся задание зоны (если воркер обрабатывает другую её неделю)."""
    row = conn.execute(
        "SELECT week, progress, stage FROM jobs WHERE zone=? AND revision=? AND token IS NOT NULL LIMIT 1",
        (zone_id, revision),
    ).fetchone()
    return dict(row) if row else None


def busy_job(conn):
    """Вернуть задание любой зоны, которым прямо сейчас занят воркер (для прозрачности очереди в UI)."""
    row = conn.execute("""
        SELECT j.zone, z.name, j.week, j.progress, j.stage
        FROM jobs j JOIN zones z ON z.id=j.zone AND z.revision=j.revision
        WHERE j.token IS NOT NULL LIMIT 1
    """).fetchone()
    return dict(row) if row else None


def latest(conn, zone_id, revision, week):
    """Вернуть самую последнюю версию результата (максимальный sequence) для указанной зоны и недели."""
    return conn.execute("""
        SELECT * FROM results WHERE zone=? AND revision=? AND week=? ORDER BY sequence DESC LIMIT 1
    """, (zone_id, revision, week)).fetchone()


def weeks(conn, zone_id, revision, start, end):
    """Загрузить словарь последних версий результатов зоны за диапазон недель [start, end]."""
    rows = conn.execute("""
        SELECT r.* FROM results r WHERE zone=? AND revision=? AND week BETWEEN ? AND ?
        AND sequence=(SELECT max(sequence) FROM results s WHERE
            s.zone=r.zone AND s.revision=r.revision AND s.week=r.week)
        ORDER BY week
    """, (zone_id, revision, start, end))
    return {row["week"]: json.loads(row["payload"]) | {"week": row["week"], "sequence": row["sequence"]}
            for row in rows}


def last_observation(conn, zone_id, revision):
    """Найти дату последнего фактического спутникового наблюдения зоны."""
    rows = conn.execute("""
        SELECT r.payload FROM results r WHERE zone=? AND revision=?
        AND sequence=(SELECT max(sequence) FROM results s WHERE
            s.zone=r.zone AND s.revision=r.revision AND s.week=r.week)
        ORDER BY week DESC
    """, (zone_id, revision))
    for row in rows:
        item = json.loads(row["payload"])
        if item.get("days"):
            return item["days"][-1]
    return None


def last_frame(conn, zone_id=None, until="9999-12-31"):
    """Найти самый свежий готовый RGB-кадр (с приоритетом полного покрытия ≥85%) не позже указанной недели."""
    rows = conn.execute("""
        SELECT r.week, r.payload, r.zone FROM results r
        JOIN zones z ON z.id=r.zone AND z.revision=r.revision
        WHERE ((? IS NULL AND z.visible=1) OR z.id=?) AND r.week<=?
          AND json_extract(r.payload, '$.days[0]') IS NOT NULL
          AND json_extract(r.payload, '$.rgb') IS NOT NULL
          AND r.sequence=(SELECT max(s.sequence) FROM results s WHERE
              s.zone=r.zone AND s.revision=r.revision AND s.week=r.week)
        ORDER BY (COALESCE(json_extract(r.payload, '$.coverage'), 0) >= ?) DESC, r.week DESC, r.zone
    """, (zone_id, zone_id, str(until), COVERAGE))
    for row in rows:
        item = json.loads(row["payload"])
        if data_file(item["rgb"]).is_file():
            return item | {"week": row["week"], "zone_id": row["zone"]}
    return None
