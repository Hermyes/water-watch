// Клиентская логика страниц панели: навигация по неделям, карты, слои снимков, графики и управление зоной.

import { api, box, byId, dateLabel, element, numbers, openMap, payload, product, settings, weekOf } from "./ui.js";
import { bindEditor } from "./editor.js";
import { chart } from "./chart.js";

// Палитра серий для графиков (до 3 зон в режиме сравнения).
const colors = ["#0071e3", "#1f8449", "#7b61ff"];
const zoneData = payload("zone-data");
bindEditor(zoneData?.zone);

// Построение URL выбранной недели с сохранением остальных параметров страницы (например, show=hidden или zone=...).
function destination(week) {
  const url = new URL(location.href);
  url.searchParams.set("week", week);
  url.searchParams.delete("signal");
  return url.href;
}

document.querySelectorAll("[data-week]").forEach((link) => { link.href = destination(link.dataset.week); });
document.querySelectorAll("[data-week-input]").forEach((input) => {
  input.min = weekOf(settings.earliest);
  input.max = settings.today;
  input.addEventListener("change", () => {
    if (input.value) location.assign(destination(weekOf(input.value)));
  });
});

// Заменяем битые миниатюры на нейтральную пиктограмму зоны.
for (const thumb of document.querySelectorAll(".zone-thumb img")) {
  const fallback = () => {
    const mark = element("span");
    mark.className = "location-mark";
    mark.setAttribute("aria-hidden", "true");
    thumb.replaceWith(mark);
  };
  thumb.addEventListener("error", fallback);
  if (thumb.complete && !thumb.naturalWidth) fallback();
}

// Общая карта всех зон наблюдения на странице /map с маркерами для заметности на дальнем зуме.
function portfolioMap(zones) {
  const map = openMap(byId("overview-map"));
  const outlines = new Map();
  const group = L.featureGroup().addTo(map);
  for (const zone of zones) {
    const bounds = box(zone.bbox);
    const hasAlerts = Boolean(zone.alerts?.length);
    const color = hasAlerts ? "#d9381e" : "#0071e3";
    const layer = L.rectangle(bounds, { color, weight: 2, fillOpacity: 0.14 }).addTo(group);
    const center = [(zone.bbox[1] + zone.bbox[3]) / 2, (zone.bbox[0] + zone.bbox[2]) / 2];
    const marker = L.circleMarker(center, {
      radius: 7, color: "#ffffff", weight: 2.5, fillColor: color, fillOpacity: 1,
    }).addTo(group);
    outlines.set(zone.id, { layer, marker });

    const makePopup = () => {
      const popup = element("div");
      popup.className = "map-popup";
      popup.append(element("strong", zone.name));
      if (zone.frame?.days?.length) {
        popup.append(element("small", `Снимок ${dateLabel(zone.frame.days.at(-1))}`));
      }
      const link = element("a", "Открыть зону →");
      link.href = `/zones/${zone.id}${zone.selected?.days.length ? `?week=${settings.week}` : ""}`;
      popup.append(link);
      return popup;
    };
    layer.bindPopup(makePopup);
    marker.bindPopup(makePopup);
  }
  if (zones.length) map.fitBounds(group.getBounds(), { padding: [24, 24], maxZoom: 12 });
  document.querySelectorAll("[data-focus]").forEach((button) => button.addEventListener("click", () => {
    const entry = outlines.get(Number(button.dataset.focus));
    if (!entry) return;
    map.fitBounds(entry.layer.getBounds(), { padding: [28, 28], maxZoom: 13 });
    entry.marker.openPopup();
  }));
}

// Карта конкретной зоны на /zones/<id> с полигонами подтверждённых сигналов отступления воды.
function zoneMap(data) {
  const map = openMap(byId("zone-map"));
  const bounds = box(data.zone.bbox);
  L.rectangle(bounds, { color: "#0071e3", weight: 2, fillOpacity: 0.06 }).addTo(map);
  map.fitBounds(bounds, { padding: [14, 14], maxZoom: 14 });
  const signals = data.alerts.map((signal) => {
    const layer = L.geoJSON(signal.geometry, {
      style: { color: "#d9381e", weight: 2, fillOpacity: 0.32 },
    }).addTo(map);
    const popup = element("div");
    popup.className = "map-popup";
    popup.append(
      element("strong", `Отступление ${numbers.format(signal.area_ha)} га`),
      element("small", `${dateLabel(signal.weeks[0])} — ${dateLabel(signal.weeks.at(-1))}`),
      element("small", `${signal.point[0].toFixed(5)}, ${signal.point[1].toFixed(5)}`),
    );
    layer.bindPopup(popup);
    return layer;
  });
  // Если в URL указан ?signal=N, приближаем карту к выбранному участку и открываем его карточку.
  const selected = signals[data.signal - 1];
  if (selected) {
    map.fitBounds(selected.getBounds(), { padding: [28, 28], maxZoom: 16 });
    selected.openPopup();
    byId("zone-map").closest("section").scrollIntoView({ behavior: "smooth", block: "center" });
  }
}

// Управление галереей снимков: переключение RGB, прошлой недели, маски воды, карты изменений и обзорного кадра.
function zoneImage(data) {
  const image = byId("zone-image");
  const overlay = byId("zone-overlay");
  const message = byId("image-message");
  const link = byId("open-image");
  const caption = byId("shot-caption");
  const source = byId("image-source");
  let mode = data.prefer_preview ? "catalog" : "now";
  let pending = null;
  let catalogFrame = null;

  function showCatalog() {
    display(catalogFrame.url);
    caption.textContent = `Обзорный кадр из каталога · ${dateLabel(catalogFrame.day)}`;
    source.textContent = "Обзорный кадр. Площадь воды рассчитана отдельно.";
  }

  // Загрузка обзорного снимка Sentinel-2 напрямую из каталога, если расчётной маски ещё нет.
  async function raw() {
    if (catalogFrame) return showCatalog();
    image.hidden = true;
    overlay.hidden = true;
    link.hidden = true;
    message.hidden = false;
    message.textContent = "Поиск обзорного кадра Sentinel‑2…";
    try {
      const before = data.frame?.days.at(-1);
      pending ||= api(`/api/zones/${data.zone.id}/preview?week=${settings.week}${before ? "&before=" + before : ""}`)
        .then(async (result) => ({
          day: result.headers.get("X-Observation-Day"),
          url: URL.createObjectURL(await result.blob()),
        }));
      catalogFrame = await pending;
      if (mode === "catalog") showCatalog();
    } catch (error) {
      pending = null;
      if (mode !== "catalog") return;
      if (data.prefer_preview && data.frame?.rgb) {
        mode = "now";
        display(product(data.frame.rgb));
        source.textContent = "Обзорный кадр недоступен. Показаны учтённые пиксели.";
      } else {
        message.textContent = error.message;
      }
    }
  }

  function display(url) {
    image.src = url;
    image.hidden = false;
    message.hidden = true;
    link.href = url;
    link.hidden = false;
  }

  image.addEventListener("error", () => {
    if (mode !== "catalog" && !(data.prefer_preview && !pending)) {
      mode = "catalog";
      raw();
    } else {
      image.hidden = true;
      link.hidden = true;
      message.hidden = false;
      message.textContent = "Изображение временно недоступно.";
    }
  });
  overlay.addEventListener("error", () => {
    overlay.hidden = true;
    source.textContent = "Слой временно недоступен. Показан исходный снимок.";
  });

  const controls = [...document.querySelectorAll("[data-image-mode]")];
  for (const control of controls) control.addEventListener("click", () => {
    mode = control.dataset.imageMode;
    controls.forEach((item) => item.setAttribute("aria-pressed", String(item === control)));
    if (mode === "catalog") {
      raw();
      return;
    }
    const frame = mode === "before" ? data.previous : data.frame;
    display(product(frame.rgb));
    overlay.hidden = true;
    const label = data.prefer_preview
      ? "Учтённые пиксели"
      : mode === "before"
        ? "Предыдущая неделя"
        : frame.week === settings.week ? "Кадр за выбранную неделю" : "Доступный кадр за другую неделю";
    caption.textContent = `${label} · ${frame.days.map((day) => dateLabel(day)).join(", ")}`;
    source.textContent = data.prefer_preview ? `Покрытие расчёта ${numbers.format(frame.coverage * 100)}%` : "Copernicus Sentinel‑2";
    if (mode === "water" || mode === "difference") {
      overlay.src = mode === "water" ? product(frame.overlay)
        : `/api/zones/${data.zone.id}/difference.png?week=${settings.week}`;
      overlay.hidden = false;
      source.textContent = mode === "water" ? "Синий — вода · серый — нет данных"
        : "Оранжевый — потеря · синий — прирост · серый — нет сравнения";
    }
  });
  if (data.prefer_preview || (image.complete && !image.naturalWidth)) {
    mode = "catalog";
    raw();
  }
}

// Кнопки «Пауза/Возобновить» и «Скрыть/Вернуть» отправляют PATCH-запрос и обновляют состояние зоны.
function zoneControls(data) {
  for (const button of document.querySelectorAll("[data-toggle-zone]")) {
    button.addEventListener("click", async () => {
      button.disabled = true;
      const field = button.dataset.toggleZone;
      try {
        await api(`/api/zones/${data.zone.id}`, {
          method: "PATCH", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ [field]: !data.zone[field] }),
        });
        location.reload();
      } catch (error) {
        const output = byId("zone-feedback");
        output.textContent = error.message;
        output.hidden = false;
        button.disabled = false;
      }
    });
  }
}

const zoneDetails = async (id) => (await api(`/api/zones/${id}?week=${settings.week}`)).json();

// Загрузка 8-недельной истории зоны и построение графика площади воды.
async function zoneChart(data) {
  const caption = byId("zone-chart-caption");
  try {
    const result = await zoneDetails(data.zone.id);
    const values = result.points.map((point) => result.trend.ok
      ? result.trend.values[point.week] ?? null : point.water_ha);
    chart(byId("zone-chart"), caption, result.points, [{
      name: data.zone.name, color: colors[0],
      values, connected: result.trend.ok,
    }], "га", result.trend.ok
      ? `Тренд на общей площади ${numbers.format(result.trend.common_ha)} га.` : result.trend.reason);
  } catch (error) {
    caption.textContent = error.message;
  }
}

// Параллельная загрузка данных выбранных зон и построение сравнительного графика изменений в %.
async function comparisonChart(ids) {
  const caption = byId("comparison-caption");
  if (!ids.length) return;
  try {
    const zones = await Promise.all(ids.map(zoneDetails));
    chart(byId("comparison-chart"), caption, zones[0].points, zones.map((result, index) => ({
      name: result.zone.name, color: colors[index],
      values: result.points.map((point) => point.delta_percent),
    })), "%", "Изменение к предыдущей неделе. Разрыв линии означает недостаток данных.");
  } catch (error) {
    caption.textContent = error.message;
  }
}

// Отслеживание живого прогресса расчёта выбранной зоны и автоматическое обновление после готовности.
function watchZoneProgress(data) {
  const card = byId("zone-progress");
  const state = data.progress;
  if (!card || !state || !data.zone.enabled || !state.ml_available) return;
  if (!state.running && !state.queued && !state.queue_pending) return;

  const title = byId("progress-title");
  const percent = byId("progress-percent");
  const fill = byId("progress-fill");
  const stage = byId("progress-stage");
  const dot = card.querySelector(".progress-dot");
  let lastPending = state.queue_pending;

  async function tick() {
    try {
      const response = await api(`/api/zones/${data.zone.id}/status?week=${settings.week}`);
      const status = await response.json();

      // Если для текущей недели появилась новая версия расчёта — показываем 100% и обновляем страницу.
      if (status.sequence !== state.sequence) {
        if (title) title.textContent = "Расчёт завершён";
        if (percent) percent.textContent = "100%";
        if (fill) fill.style.width = "100%";
        if (stage) stage.textContent = "Обновляем снимки и метрики…";
        setTimeout(() => location.reload(), 350);
        return;
      }

      // Если завершилась фоновая архивная неделя — перерисовываем график тренда без перезагрузки страницы.
      if (status.queue_pending < lastPending) {
        lastPending = status.queue_pending;
        zoneChart(data);
      }

      if (!status.running && !status.queued && !status.queue_pending) {
        card.hidden = true;
        return;
      }

      card.hidden = false;
      const pct = status.running
        ? status.progress
        : (status.active_job ? Math.round(status.active_job.progress || 0) : 0);
      const active = Boolean(status.running || status.active_job);
      if (dot) dot.classList.toggle("pulsing", active);
      if (title) {
        title.textContent = status.running
          ? "Выполняется расчёт недели"
          : status.queued
            ? "Ожидание расчёта недели"
            : `Фоновая догрузка архива (${dateLabel(status.active_job?.week, false)})`;
      }
      if (percent) percent.textContent = `${pct}%`;
      if (fill) fill.style.width = `${Math.max(4, pct)}%`;
      const otherBusy = !status.running && !status.active_job && status.busy_job;
      const baseStage = status.running
        ? status.stage
        : status.active_job?.stage
          || (otherBusy
            ? `Воркер завершает «${otherBusy.name}» (${Math.round(otherBusy.progress || 0)}%), затем перейдёт сюда`
            : (status.stage || "В очереди на обработку…"));
      const tail = status.queue_pending > 1 ? ` · осталось недель: ${status.queue_pending}` : "";
      if (stage) stage.textContent = (status.error || baseStage) + tail;

      setTimeout(tick, 1200);
    } catch {
      setTimeout(tick, 3000);
    }
  }

  setTimeout(tick, 1000);
}

// Живое обновление полос прогресса на главной странице / при активных расчётах.
function watchOverviewProgress() {
  const rows = [...document.querySelectorAll('.zone-row[data-active="1"]')];
  if (!rows.length) return;
  const initial = new Map(rows.map((row) => [Number(row.dataset.zoneId), Number(row.dataset.sequence || 0)]));

  async function tick() {
    try {
      const response = await api(`/api/status?week=${settings.week}`);
      const payloadData = await response.json();
      if (!payloadData.ml_available) return;
      let stillBusy = false;
      for (const item of payloadData.zones) {
        const row = document.querySelector(`.zone-row[data-zone-id="${item.id}"]`);
        if (!row) continue;
        if (initial.has(item.id) && item.sequence !== initial.get(item.id)) {
          location.reload();
          return;
        }
        if (item.running || item.queued || item.queue_pending > 0) {
          stillBusy = true;
          const bar = row.querySelector("[data-row-progress] .progress-fill");
          const label = row.querySelector("[data-row-progress] span");
          const stageEl = row.querySelector("[data-row-stage]");
          if (bar) bar.style.width = `${Math.max(4, item.progress)}%`;
          if (label) label.textContent = `${item.progress}%`;
          if (stageEl && item.stage) stageEl.textContent = item.stage;
        }
      }
      if (stillBusy) setTimeout(tick, 1800);
    } catch {
      setTimeout(tick, 3500);
    }
  }

  setTimeout(tick, 1500);
}

// Инициализация модулей, присутствующих на текущей странице.
if (byId("overview-map")) portfolioMap(payload("map-data"));
if (zoneData) {
  zoneMap(zoneData);
  zoneImage(zoneData);
  zoneControls(zoneData);
  zoneChart(zoneData);
  watchZoneProgress(zoneData);
} else {
  watchOverviewProgress();
}
if (byId("comparison-chart")) {
  // Ограничиваем выбор на странице сравнения максимум тремя зонами.
  const checks = [...document.querySelectorAll('.comparison-form input[name="zone"]')];
  const limit = () => {
    const count = checks.filter((entry) => entry.checked).length;
    for (const check of checks) check.disabled = !check.checked && count >= 3;
  };
  checks.forEach((entry) => entry.addEventListener("change", limit));
  limit();
  comparisonChart(payload("comparison-data"));
}
