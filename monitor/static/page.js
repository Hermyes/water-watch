import { api, box, byId, dateLabel, element, numbers, openMap, payload, product, settings, weekOf } from "./ui.js";
import { bindEditor } from "./editor.js";
import { chart } from "./chart.js";

const colors = ["#1768e0", "#087972", "#8057c0"];
const zoneData = payload("zone-data");
bindEditor(zoneData?.zone);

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

function portfolioMap(zones) {
  const map = openMap(byId("overview-map"));
  const outlines = new Map();
  const group = L.featureGroup().addTo(map);
  for (const zone of zones) {
    const bounds = box(zone.bbox);
    const layer = L.rectangle(bounds, { color: "#1768e0", weight: 2, fillOpacity: .12 }).addTo(group);
    outlines.set(zone.id, layer);
    const popup = element("div");
    popup.append(element("strong", zone.name), element("br"));
    const link = element("a", "Открыть зону →");
    link.href = `/zones/${zone.id}${zone.selected?.days.length ? `?week=${settings.week}` : ""}`;
    popup.append(link);
    layer.bindPopup(popup);
  }
  if (zones.length) map.fitBounds(group.getBounds(), { padding: [16, 16], maxZoom: 12 });
  document.querySelectorAll("[data-focus]").forEach((button) => button.addEventListener("click", () => {
    const layer = outlines.get(Number(button.dataset.focus));
    map.fitBounds(layer.getBounds(), { padding: [20, 20], maxZoom: 14 });
    layer.openPopup();
  }));
}

function zoneMap(data) {
  const map = openMap(byId("zone-map"));
  const bounds = box(data.zone.bbox);
  L.rectangle(bounds, { color: "#1768e0", weight: 2, fillOpacity: .07 }).addTo(map);
  map.fitBounds(bounds, { padding: [12, 12], maxZoom: 14 });
  const signals = data.alerts.map((signal) => L.geoJSON(signal.geometry, {
    style: { color: "#b65a2c", weight: 2, fillOpacity: .3 },
  }).addTo(map));
  const selected = signals[data.signal-1];
  if (selected) {
    map.fitBounds(selected.getBounds(), { padding: [24, 24], maxZoom: 17 });
    byId("zone-map").closest("section").scrollIntoView();
  }
}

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

  async function raw() {
    if (catalogFrame) return showCatalog();
    image.hidden = true;
    overlay.hidden = true;
    link.hidden = true;
    message.hidden = false;
    message.textContent = "Поиск обзорного кадра Sentinel‑2…";
    try {
      const before = data.frame?.days.at(-1);
      pending ||= api(`/api/zones/${data.zone.id}/preview?week=${settings.week}${before ? "&before="+before : ""}`)
        .then(async (result) => ({ day: result.headers.get("X-Observation-Day"),
          url: URL.createObjectURL(await result.blob()) }));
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
    }
    else {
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
    source.textContent = data.prefer_preview ? `Покрытие расчёта ${numbers.format(frame.coverage*100)}%` : "Copernicus Sentinel‑2";
    caption.textContent = (data.prefer_preview ? "Учтённые пиксели" : mode === "before" ? "Предыдущая неделя" : "Выбранная неделя") +
      " · " + frame.days.map((day) => dateLabel(day)).join(", ");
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

async function zoneChart(data) {
  const caption = byId("zone-chart-caption");
  try {
    const result = await zoneDetails(data.zone.id);
    const values = result.points.map((point) => result.trend.ok
      ? result.trend.values[point.week] ?? null : point.water_ha);
    chart(byId("zone-chart"), caption, result.points, [{ name: data.zone.name, color: colors[0],
      values, connected: result.trend.ok }], "га", result.trend.ok
      ? `Тренд на общей площади ${numbers.format(result.trend.common_ha)} га.` : result.trend.reason);
  } catch (error) {
    caption.textContent = error.message;
  }
}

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

if (byId("overview-map")) portfolioMap(payload("map-data"));
if (zoneData) {
  zoneMap(zoneData);
  zoneImage(zoneData);
  zoneControls(zoneData);
  zoneChart(zoneData);
}
if (byId("comparison-chart")) {
  const checks = [...document.querySelectorAll('.comparison-form input[name="zone"]')];
  const limit = () => {
    const count = checks.filter((entry) => entry.checked).length;
    for (const check of checks) check.disabled = !check.checked && count >= 3;
  };
  checks.forEach((entry) => entry.addEventListener("change", limit));
  limit();
  comparisonChart(payload("comparison-data"));
}
