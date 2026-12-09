"use strict";

const byId = (id) => document.getElementById(id);
const settings = JSON.parse(byId("settings").textContent);
const n = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 1 });
const dayFormat = new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "short", timeZone: "UTC" });
const colors = ["#1768e0", "#097b78", "#8057c0"];
const dashboard = { zones: [], week: "", active: null, filter: "visible", layer: "scene",
  detail: null, chartZones: [], compare: false, infoRequest: 0, updateRequest: 0 };

function node(tag, value, className) {
  const element = document.createElement(tag);
  if (value !== undefined) element.textContent = value;
  if (className) element.className = className;
  return element;
}

function dateOnly(value) {
  return new Date(value + "T12:00:00Z");
}

function shift(value, days) {
  const d = dateOnly(value);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

function monday(value) {
  const d = dateOnly(value);
  return shift(value, -((d.getUTCDay() + 6) % 7));
}

function weekName(value) {
  if (!value) return "Неделя";
  return `${dayFormat.format(dateOnly(value))} – ${dayFormat.format(dateOnly(shift(value, 6)))} ${value.slice(0, 4)}`;
}

const fmtDay = (value) => value ? dayFormat.format(dateOnly(value.slice(0, 10))) : "—";
const fmtArea = (value) => value == null ? "—" : `${n.format(value)} га`;
const percentage = (value) => value == null ? "—" : `${n.format(value * 100)}%`;
const fmtDelta = (value) => value == null ? "—" : `${value > 0 ? "+" : value < 0 ? "−" : ""}${n.format(Math.abs(value))}`;

async function get(path, options) {
  const response = await fetch(path, options);
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.error || `Не удалось выполнить запрос (${response.status}).`);
  }
  return response.json();
}

function say(message) {
  byId("notice").textContent = message;
  byId("notice").hidden = !message;
}

function selected() {
  return dashboard.zones.find((zone) => zone.id === dashboard.active);
}

function badge(zone) {
  if (zone.status === "alert") return ["Проверить", "alert"];
  if (zone.error) return ["Задержка", "alert"];
  if (!zone.enabled && !zone.archive) return ["На паузе", ""];
  if (zone.running) return ["Обработка", "pending"];
  if (zone.selected?.partial) return ["Неполная неделя", "pending"];
  if (zone.status === "ready") return ["Есть данные", "ready"];
  if (zone.selected) return [zone.selected?.candidates ? "Мало данных" : "Нет снимков", ""];
  return [zone.enabled ? "В очереди" : "Нет данных", "pending"];
}

function displayed() {
  return dashboard.zones.filter((zone) => dashboard.filter === "hidden" ? !zone.visible
    : zone.visible && (dashboard.filter !== "alert" || zone.alert_count));
}

function renderRoster() {
  const visible = dashboard.zones.filter((zone) => zone.visible);
  byId("total-zones").textContent = visible.length;
  byId("ready-zones").textContent = visible.filter((zone) => zone.change.ok && !zone.selected?.partial).length;
  byId("total-alerts").textContent = visible.reduce((count, zone) => count + zone.alert_count, 0);
  byId("list-context").textContent = displayed().some((zone) => zone.selected?.rgb?.startsWith("demo/"))
    ? "Архив Sentinel‑2" : "Спутниковые наблюдения";
  const list = byId("zone-list");
  list.replaceChildren();
  for (const zone of displayed()) {
    const button = node("button", undefined, "zone-item");
    button.type = "button";
    button.dataset.zoneId = zone.id;
    button.setAttribute("aria-pressed", String(zone.id === dashboard.active));
    const [label, variant] = badge(zone);
    const top = node("div", undefined, "row-top");
    top.append(node("strong", zone.name), node("span", label, `badge ${variant}`));
    const row = node("div", undefined, "row-values");
    const change = zone.change;
    row.append(node("strong", fmtArea(zone.selected?.water_ha)));
    if (change.ok && !zone.selected?.partial) {
      const direction = change.delta_ha < 0 ? "loss" : change.delta_ha > 0 ? "gain" : "";
      row.append(node("span", `${fmtDelta(change.delta_ha)} га · ${fmtDelta(change.delta_percent)}${change.delta_percent == null ? "" : "%"}`, direction));
    } else {
      row.append(node("span", "Изменение —"));
    }
    const bottom = node("div", undefined, "row-bottom");
    bottom.append(node("span", `Покрытие ${percentage(zone.selected?.coverage)}`),
      node("span", zone.last_day ? `Снимок ${fmtDay(zone.last_day)}` : "Ожидает снимков"));
    button.append(top, row, bottom);
    button.addEventListener("click", () => selectZone(zone.id));
    list.append(button);
  }
  if (!list.children.length) {
    list.append(node("p", dashboard.filter === "alert" ? "За неделю сигналов нет."
      : dashboard.filter === "hidden" ? "Скрытых зон нет." : "Обведите участок на карте, чтобы начать наблюдение.", "empty"));
  }
}

function tiles(map) {
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    attribution: 'Карта © <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
    maxZoom: 19, minZoom: 2,
  }).addTo(map);
}

const map = L.map("map", { zoomControl: false, scrollWheelZoom: false }).setView([45.96, 73.68], 10);
tiles(map);
L.control.zoom({ position: "topright" }).addTo(map);
map.attributionControl.setPrefix(false);
map.attributionControl.addAttribution("Содержит изменённые данные Copernicus Sentinel");
L.control.scale({ imperial: false }).addTo(map);
const dynamicMap = L.layerGroup().addTo(map);
const boundsFor = ([w, s, e, n]) => [[s, w], [n, e]];
const imageUrl = (path) => path ? `/products/${path.split("/").map(encodeURIComponent).join("/")}` : null;

function fitZone() {
  const zone = selected();
  if (zone) map.fitBounds(boundsFor(zone.bbox), { padding: [12, 12], maxZoom: 15 });
}

function renderMap(fit = false) {
  const zone = selected();
  const result = dashboard.detail;
  const source = result?.selected ?? zone?.selected;
  dynamicMap.clearLayers();
  byId("fit-map").disabled = !zone;
  byId("map-subtitle").textContent = zone?.name || "Зона не выбрана";
  byId("map-stamp").hidden = !source?.days?.length;
  byId("map-caption").textContent = source?.days?.length
    ? `Покрытие ${percentage(source.coverage)} · дат наблюдения ${source.days.length}`
    : zone ? "За эту неделю пригодного изображения пока нет" : "Выберите или добавьте зону";
  if (!zone) return;
  byId("map-stamp").textContent = source?.days?.length
    ? `Sentinel‑2 · ${source.days.map(fmtDay).join(", ")}` : "";
  const bounds = boundsFor(zone.bbox);
  L.rectangle(bounds, { color: "#3d8cff", weight: 2, fill: false, interactive: false }).addTo(dynamicMap);
  if (source?.rgb) {
    L.imageOverlay(imageUrl(source.rgb), bounds, { interactive: false, zIndex: 300 }).addTo(dynamicMap);
    if (dashboard.layer === "water" && source.overlay) {
      L.imageOverlay(imageUrl(source.overlay), bounds, { interactive: false, zIndex: 320 }).addTo(dynamicMap);
      byId("map-caption").textContent = "Синий — вода · серый — нет наблюдения";
    }
    if (dashboard.layer === "change") {
      if (result?.previous?.mask && source.mask) {
        L.imageOverlay(`/api/zones/${zone.id}/difference.png?week=${dashboard.week}`, bounds,
          { interactive: false, zIndex: 320 }).addTo(dynamicMap);
        byId("map-caption").textContent = "Оранжевый — потеря · синий — прирост · серый — нет сравнения";
      } else {
        byId("map-caption").textContent = "Для карты изменений нужны данные за обе недели";
      }
    }
    if (dashboard.layer === "before" && result?.previous?.rgb) {
      L.imageOverlay(imageUrl(result.previous.rgb), bounds, { interactive: false, zIndex: 320 }).addTo(dynamicMap);
      byId("map-stamp").textContent = `До · ${result.previous.days.map(fmtDay).join(", ")}`;
    } else if (dashboard.layer === "before") {
      byId("map-caption").textContent = "Снимка за предыдущую неделю нет";
    }
  }
  if (dashboard.layer === "change") {
    for (const item of result?.alerts || []) {
      L.geoJSON(item.geometry, { style: { color: "#a84d24", weight: 2, fill: false } }).addTo(dynamicMap);
    }
  }
  if (fit) fitZone();
}

function detailRow(label, value) {
  const row = node("div");
  row.append(node("dt", label), node("dd", value));
  return row;
}

function renderDetails() {
  const zone = selected();
  const detail = dashboard.detail;
  byId("detail-subtitle").textContent = zone?.name || "Зона не выбрана";
  const container = byId("detail-metrics");
  container.replaceChildren();
  for (const id of ["pause-zone", "hide-zone", "edit-zone", "download-csv"]) byId(id).hidden = !zone;
  byId("download-mask").hidden = !detail?.selected?.mask;
  if (!zone) return renderSignals();
  const picked = detail?.selected ?? zone.selected;
  const change = detail?.change ?? zone.change;
  container.append(
    detailRow("Видимая вода", fmtArea(picked?.water_ha)),
    detailRow("За неделю", change.ok ? `${fmtDelta(change.delta_ha)} га` : "—"),
    detailRow("Площадь сравнения", fmtArea(change.common_ha)),
    detailRow("Покрытие снимков", percentage(picked?.coverage)),
    detailRow("Данные с", fmtDay(zone.start_date)),
    detailRow("Последний пригодный снимок", fmtDay(zone.last_day)),
  );
  if (picked?.partial) container.append(detailRow("Неделя", "Неполная"));
  if (!change.ok && picked) container.append(detailRow("Сравнение", change.reason));
  if (zone.kind === "marine") container.append(detailRow("Морская зона", "Фаза прилива не учтена"));
  if (zone.large) container.append(detailRow("Режим обработки", "Большая зона · фоновый расчёт"));
  if (zone.error) container.append(detailRow("Состояние", zone.error));
  if (detail?.last_year?.days.length) {
    container.append(detailRow("Прошлый год · наблюдаемая вода", fmtArea(detail.last_year.water_ha)));
  }
  byId("pause-zone").textContent = zone.enabled ? "Пауза мониторинга" : "Возобновить мониторинг";
  byId("hide-zone").textContent = zone.visible ? "Скрыть из сводки" : "Вернуть в сводку";
  byId("download-csv").href = `/api/zones/${zone.id}/export.csv`;
  if (picked?.mask) byId("download-mask").href = imageUrl(picked.mask);
  renderSignals();
}

function renderSignals() {
  const zone = selected();
  const list = byId("signal-list");
  list.replaceChildren();
  const items = dashboard.detail?.alerts || [];
  byId("download-signals").hidden = !items.length;
  if (!items.length) {
    const text = zone?.kind === "marine"
      ? "Для морского побережья показывается изменение видимой воды. Для сигнала нужны данные о приливах."
      : "Для выбранной зоны на этой неделе устойчивых изменений не отмечено.";
    list.append(node("p", text, "empty"));
    return;
  }
  byId("download-signals").href = `/api/zones/${zone.id}/signals.geojson?week=${dashboard.week}`;
  for (const item of items) {
    const button = node("button", undefined, "signal-row");
    button.type = "button";
    button.append(node("strong", `Проверить участок · ${fmtArea(item.area_ha)}`),
      node("span", `${item.point.map((value) => value.toFixed(5)).join(", ")} · ${fmtDay(item.weeks[0])} – ${fmtDay(item.weeks[2])}`));
    button.addEventListener("click", () => {
      updateLayer("change");
      map.fitBounds(L.geoJSON(item.geometry).getBounds(), { padding: [25, 25], maxZoom: 17 });
      byId("map-panel").scrollIntoView();
    });
    list.append(button);
  }
}

async function selectZone(id, fit = true) {
  const token = ++dashboard.infoRequest;
  dashboard.active = id;
  dashboard.detail = null;
  if (fit) {
    updateLayer("scene");
  }
  renderRoster();
  renderMap(fit);
  renderDetails();
  if (!id) {
    await renderComparison();
    return;
  }
  try {
    const detail = await get(`/api/zones/${id}?week=${dashboard.week}`);
    if (token !== dashboard.infoRequest) return;
    dashboard.detail = detail;
    renderMap();
    renderDetails();
    await renderComparison();
  } catch (error) {
    if (token === dashboard.infoRequest) say(error.message);
  }
}

async function load(week, fit = false) {
  const token = ++dashboard.updateRequest;
  try {
    const data = await get(`/api/overview${week ? "?week=" + encodeURIComponent(week) : ""}`);
    if (token !== dashboard.updateRequest) return;
    dashboard.zones = data.zones;
    dashboard.week = data.week;
    settings.currentWeek = data.current_week;
    settings.today = data.today;
    byId("week-picker").max = settings.today;
    byId("week-label").textContent = weekName(data.week);
    byId("week-picker").value = data.week;
    byId("prev-week").disabled = data.week <= monday(settings.earliest);
    byId("next-week").disabled = data.week >= settings.currentWeek;
    const available = displayed();
    const id = available.some((zone) => zone.id === dashboard.active) ? dashboard.active
      : available[0]?.id ?? null;
    await selectZone(id, fit || id !== dashboard.active);
  } catch (error) {
    if (token === dashboard.updateRequest) say(error.message);
  }
}

function updateLayer(layer) {
  dashboard.layer = layer;
  byId("layers").querySelectorAll("button").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.layer === layer));
  });
  renderMap();
}

byId("layers").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-layer]");
  if (button) updateLayer(button.dataset.layer);
});
byId("fit-map").addEventListener("click", fitZone);
byId("filters").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-filter]");
  if (!button) return;
  dashboard.filter = button.dataset.filter;
  for (const control of byId("filters").querySelectorAll("button")) control.setAttribute("aria-pressed", String(control === button));
  const choices = displayed();
  selectZone(choices.some((zone) => zone.id === dashboard.active) ? dashboard.active : choices[0]?.id ?? null);
});
byId("week-picker").min = settings.earliest;
byId("week-picker").max = settings.today;
byId("week-picker").addEventListener("change", (event) => {
  if (event.target.value) load(monday(event.target.value));
});
byId("prev-week").addEventListener("click", () => load(shift(dashboard.week, -7)));
byId("next-week").addEventListener("click", () => load(shift(dashboard.week, 7)));
byId("pause-zone").addEventListener("click", () => toggleZone("enabled"));
byId("hide-zone").addEventListener("click", () => toggleZone("visible"));
for (const link of document.querySelectorAll(".sidebar nav a")) {
  link.addEventListener("click", () => {
    document.querySelector(".sidebar nav a[aria-current]")?.removeAttribute("aria-current");
    link.setAttribute("aria-current", "location");
  });
}

async function toggleZone(key) {
  const zone = selected();
  if (!zone) return;
  try {
    await get(`/api/zones/${zone.id}`, { method: "PATCH", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ [key]: !zone[key] }) });
    say(key === "enabled" ? zone.enabled ? "Мониторинг приостановлен. История сохранена."
      : "Мониторинг возобновлён." : zone.visible ? "Зона скрыта из сводки." : "Зона возвращена в сводку.");
    await load(dashboard.week);
  } catch (error) {
    say(error.message);
  }
}

let chartState = { points: [], series: [], percent: false };
let compareRequest = 0;
const chartCanvas = byId("chart");

async function renderComparison() {
  const token = ++compareRequest;
  const zone = selected();
  const detail = dashboard.detail;
  const options = byId("compare-options");
  options.hidden = !dashboard.compare;
  options.replaceChildren();
  if (!dashboard.compare || !detail) {
    chartState = {
      points: detail?.points || [], percent: false,
      series: detail ? [{ name: zone.name, color: colors[0],
        values: detail.points.map((point) => detail.trend.ok
          ? detail.trend.values[point.week] ?? null : point.water_ha),
        coverage: detail.points.map((point) => point.coverage), line: detail.trend.ok }] : [],
    };
    byId("chart-note").textContent = detail?.trend.ok
      ? `Тренд на общей площади ${fmtArea(detail.trend.common_ha)}.`
      : detail?.trend.reason || "Нет наблюдений за выбранный период.";
    renderChart();
    return;
  }
  const available = dashboard.zones.filter((item) => item.visible || item.id === zone.id);
  dashboard.chartZones = dashboard.chartZones.filter((id) => available.some((item) => item.id === id));
  if (!dashboard.chartZones.length) dashboard.chartZones = available.slice(0, 2).map((item) => item.id);
  for (const item of available) {
    const label = node("label");
    const checkbox = node("input");
    checkbox.type = "checkbox";
    checkbox.checked = dashboard.chartZones.includes(item.id);
    checkbox.disabled = !checkbox.checked && dashboard.chartZones.length >= 3;
    checkbox.addEventListener("change", () => {
      dashboard.chartZones = checkbox.checked ? [...dashboard.chartZones, item.id]
        : dashboard.chartZones.filter((key) => key !== item.id);
      if (!dashboard.chartZones.length) dashboard.chartZones = [item.id];
      renderComparison();
    });
    label.append(checkbox, item.name);
    options.append(label);
  }
  try {
    const comparisons = await Promise.all(dashboard.chartZones.map((id) => id === zone.id ? detail
      : get(`/api/zones/${id}?week=${dashboard.week}`)));
    if (token !== compareRequest) return;
    chartState = { points: detail.points, percent: true, series: comparisons.map((item, index) => ({
      name: item.zone.name, color: colors[index], line: true, values: item.points.map((p) => p.delta_percent),
    })) };
    byId("chart-note").textContent = "Изменение к предыдущей неделе, % · разрыв означает недостаток данных.";
    renderChart();
  } catch (error) {
    if (token === compareRequest) say(error.message);
  }
}

byId("compare-button").addEventListener("click", () => {
  dashboard.compare = !dashboard.compare;
  byId("compare-button").textContent = dashboard.compare ? "Закрыть сравнение" : "Сравнить зоны";
  renderComparison();
});

function renderChart() {
  const { width, height } = chartCanvas.getBoundingClientRect();
  if (!width || !height) return;
  const dpr = devicePixelRatio || 1;
  chartCanvas.width = width * dpr;
  chartCanvas.height = height * dpr;
  const ctx = chartCanvas.getContext("2d");
  ctx.scale(dpr, dpr);
  const { points, series, percent } = chartState;
  const values = series.flatMap((item) => item.values).filter(Number.isFinite);
  const legend = byId("chart-legend");
  legend.replaceChildren();
  byId("chart-subtitle").textContent = percent ? "Недельное изменение" : "Площадь по неделям";
  for (const line of series) {
    const key = node("span");
    const swatch = node("i");
    swatch.style.backgroundColor = line.color;
    key.append(swatch, line.name);
    legend.append(key);
  }
  ctx.font = "11px system-ui";
  ctx.fillStyle = "#64748b";
  if (!values.length) {
    ctx.textAlign = "center";
    ctx.fillText("Нет данных для графика", width/2, height/2);
    return;
  }
  const margin = 47;
  const right = width - 18;
  const bottom = height - 23;
  const low = Math.min(...values, ...(percent ? [0] : []));
  const high = Math.max(...values, ...(percent ? [0] : []));
  const padding = Math.max(percent ? .25 : 1, (high - low) * .17);
  const x = (i) => margin + (right-margin) * i / Math.max(points.length - 1, 1);
  const y = (v) => bottom - (v-low+padding)/(high-low+2*padding) * (bottom-10);
  for (let i = 0; i < 4; i++) {
    const amount = low-padding+(high-low+2*padding)*i/3;
    ctx.beginPath();
    ctx.strokeStyle = "#e7edf5";
    ctx.moveTo(margin, y(amount));
    ctx.lineTo(right, y(amount));
    ctx.stroke();
    ctx.textAlign = "right";
    ctx.fillText(n.format(amount) + (percent ? "%" : ""), margin-5, y(amount)+3);
  }
  ctx.textAlign = "center";
  points.forEach((point, index) => {
    if (width >= 500 || index % 2 || index === 0) ctx.fillText(fmtDay(point.week), x(index), bottom+15);
  });
  for (const line of series) {
    ctx.strokeStyle = line.color;
    ctx.fillStyle = line.color;
    ctx.lineWidth = 2.2;
    let previous = null;
    line.values.forEach((value, i) => {
      if (value == null) {
        previous = null;
        return;
      }
      const [px, py] = [x(i), y(value)];
      if (line.line && previous) {
        ctx.beginPath();
        ctx.moveTo(...previous);
        ctx.lineTo(px, py);
        ctx.stroke();
      }
      ctx.beginPath();
      ctx.arc(px, py, 3.2, 0, 2*Math.PI);
      ctx.fill();
      previous = [px, py];
    });
  }
}

new ResizeObserver(renderChart).observe(chartCanvas);
chartCanvas.addEventListener("click", (event) => {
  const points = chartState.points;
  const bounds = chartCanvas.getBoundingClientRect();
  const index = Math.round((event.clientX - bounds.left - 47) / (bounds.width - 65) * (points.length - 1));
  if (points[index]) load(points[index].week);
});

const dialog = byId("zone-dialog");
const form = byId("zone-form");
const coordinates = ["west", "south", "east", "north"];
let editId = null;
let editor, rectangle, drawAnchor, drawing = false;

function editorInit() {
  editor = L.map("editor-map", { zoomControl: false, scrollWheelZoom: false }).setView([46.03, 74.4], 6);
  tiles(editor);
  L.control.zoom({ position: "topright" }).addTo(editor);
  editor.attributionControl.setPrefix(false);
  const surface = editor.getContainer();
  const position = (event) => {
    const bounds = surface.getBoundingClientRect();
    return editor.containerPointToLatLng([
      Math.max(0, Math.min(bounds.width, event.clientX - bounds.left)),
      Math.max(0, Math.min(bounds.height, event.clientY - bounds.top)),
    ]);
  };
  surface.addEventListener("pointerdown", (event) => {
    if (!drawing || event.target.closest(".leaflet-control")) return;
    drawAnchor = position(event);
    surface.setPointerCapture(event.pointerId);
  });
  function draw(event) {
    if (!drawing || !drawAnchor) return;
    const bounds = L.latLngBounds([drawAnchor, position(event)]);
    setRectangle([bounds.getWest(), bounds.getSouth(), bounds.getEast(), bounds.getNorth()]);
  }
  surface.addEventListener("pointermove", draw);
  surface.addEventListener("pointerup", (event) => {
    if (!drawAnchor) return;
    draw(event);
    drawAnchor = null;
    drawMode(false);
  });
  surface.addEventListener("pointercancel", () => { drawAnchor = null; drawMode(false); });
}

function drawMode(active) {
  drawing = active;
  byId("draw-zone").setAttribute("aria-pressed", String(active));
  byId("draw-zone").textContent = active ? "Протяните рамку на карте" : "Нарисовать прямоугольник";
  if (!editor) return;
  editor.getContainer().classList.toggle("drawing", active);
  if (active) editor.dragging.disable();
  else editor.dragging.enable();
}

function readBbox() {
  return coordinates.map((key) => form.elements[key].value ? Number(form.elements[key].value) : NaN);
}

function setRectangle(bbox, zoom = false, changeInputs = true) {
  if (rectangle) editor.removeLayer(rectangle);
  rectangle = null;
  const [w, s, e, n_] = bbox;
  if (changeInputs) coordinates.forEach((name, i) => { form.elements[name].value = Number.isFinite(bbox[i])
    ? bbox[i].toFixed(6) : ""; });
  if (!bbox.every(Number.isFinite) || !(w < e && s < n_) || s < -84 || n_ > 84 || w < -180 || e > 180) {
    byId("area-hint").textContent = "Укажите область на карте.";
    return;
  }
  rectangle = L.rectangle(boundsFor(bbox), { color: "#1666df", weight: 2 }).addTo(editor);
  if (zoom) editor.fitBounds(boundsFor(bbox), { padding: [18, 18], maxZoom: 15 });
  const radians = (x) => x*Math.PI/180;
  const km = 6371.0088**2 * radians(e-w) * (Math.sin(radians(n_))-Math.sin(radians(s)));
  const profile = km > settings.standard ? " · большая зона" : "";
  byId("area-hint").textContent = `${n.format(km)} км²${profile}`;
}

function openEditor(zone) {
  editId = zone?.id ?? null;
  form.reset();
  byId("form-error").hidden = true;
  byId("dialog-title").textContent = zone ? "Настройки зоны" : "Новая зона";
  form.elements.name.value = zone?.name ?? "";
  form.elements.kind.value = zone?.kind ?? "inland";
  form.elements.start_date.value = zone?.start_date ?? settings.currentWeek;
  form.elements.start_date.min = settings.earliest;
  form.elements.start_date.max = settings.today;
  dialog.showModal();
  if (!editor) editorInit();
  editor.invalidateSize();
  drawMode(false);
  setRectangle(zone?.bbox ?? [NaN, NaN, NaN, NaN], Boolean(zone));
  if (!zone && selected()) editor.fitBounds(boundsFor(selected().bbox), { padding: [30, 30], maxZoom: 12 });
}

byId("new-zone").addEventListener("click", () => openEditor(null));
byId("edit-zone").addEventListener("click", () => openEditor(selected()));
byId("close-dialog").addEventListener("click", () => dialog.close());
byId("draw-zone").addEventListener("click", () => drawMode(!drawing));
for (const coordinate of coordinates) form.elements[coordinate].addEventListener("change", () => {
  setRectangle(readBbox(), true, false);
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const payload = {
    bbox: readBbox(), name: form.elements.name.value,
    start_date: form.elements.start_date.value, kind: form.elements.kind.value,
  };
  const submit = byId("save-zone");
  byId("form-error").hidden = true;
  submit.disabled = true;
  try {
    const saved = await get(editId ? `/api/zones/${editId}` : "/api/zones", {
      method: editId ? "PATCH" : "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    dialog.close();
    dashboard.active = saved.id;
    dashboard.filter = saved.visible ? "visible" : "hidden";
    for (const control of byId("filters").querySelectorAll("button")) {
      control.setAttribute("aria-pressed", String(control.dataset.filter === dashboard.filter));
    }
    say(editId ? "Настройки зоны сохранены." : "Зона сохранена. Снимки поставлены в очередь.");
    await load(editId ? dashboard.week : settings.currentWeek, true);
  } catch (error) {
    byId("form-error").textContent = error.message;
    byId("form-error").hidden = false;
  } finally {
    submit.disabled = false;
  }
});

load(undefined, true);
setInterval(() => {
  if (!document.hidden && !dialog.open && dashboard.zones.some((zone) => zone.enabled)) load(dashboard.week);
}, 60_000);
