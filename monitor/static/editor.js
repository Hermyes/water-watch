// Модальный редактор зоны: рисование прямоугольника на карте, ручной ввод координат и отправка в API.

import { api, box, byId, numbers, openMap, settings } from "./ui.js";

const coordinates = ["west", "south", "east", "north"];

export function bindEditor(zone = null) {
  const dialog = byId("zone-dialog");
  const form = byId("zone-form");
  const drawButton = byId("draw-zone");
  const surface = byId("editor-map");
  const error = byId("form-error");
  let editor, rectangle, anchor, editing;

  // Переключение режима выделения рамки (при рисовании блокируем перетаскивание карты).
  function drawMode(active) {
    drawButton.setAttribute("aria-pressed", String(active));
    drawButton.textContent = active ? "Протяните рамку на карте" : "Нарисовать прямоугольник";
    surface.classList.toggle("drawing", active);
    if (active) editor.dragging.disable();
    else editor.dragging.enable();
  }

  // Перевод координат указателя внутри контейнера в географические широту и долготу.
  function position(event) {
    const { left, top, width, height } = surface.getBoundingClientRect();
    return editor.containerPointToLatLng([
      Math.min(width, Math.max(0, event.clientX - left)),
      Math.min(height, Math.max(0, event.clientY - top)),
    ]);
  }

  // Отрисовка выделенного прямоугольника и расчёт ориентировочной площади в км².
  function updateRectangle(bbox, zoom = false) {
    if (rectangle) editor.removeLayer(rectangle);
    rectangle = null;
    const [west, south, east, north] = bbox;
    if (bbox.some((value) => !Number.isFinite(value)) || west >= east || south >= north) {
      byId("area-hint").textContent = "Укажите область на карте.";
      return;
    }
    rectangle = L.rectangle(box(bbox), { color: "#0071e3", weight: 2, fillOpacity: 0.14 }).addTo(editor);
    const radians = (value) => value * Math.PI / 180;
    const area = 6371.0088 ** 2 * radians(east - west) * (Math.sin(radians(north)) - Math.sin(radians(south)));
    byId("area-hint").textContent = numbers.format(area) + " км²" + (area > settings.standard ? " · большая зона" : "");
    if (zoom) editor.fitBounds(box(bbox), { padding: [16, 16], maxZoom: 15 });
  }

  const readBbox = () => coordinates.map((key) => {
    const raw = form.elements[key].value.trim();
    return raw === "" ? NaN : Number(raw);
  });

  function writeBbox(bbox) {
    coordinates.forEach((key, index) => {
      form.elements[key].value = Number.isFinite(bbox[index]) ? bbox[index].toFixed(6) : "";
    });
  }

  // Ленивая инициализация карты внутри диалога и обработка жеста выделения рамки.
  function init() {
    editor = openMap(surface);
    surface.addEventListener("pointerdown", (event) => {
      if (!surface.classList.contains("drawing") || event.target.closest(".leaflet-control")) return;
      anchor = position(event);
      surface.setPointerCapture(event.pointerId);
    });
    const draw = (event) => {
      if (!anchor) return;
      const bounds = L.latLngBounds([anchor, position(event)]);
      const bbox = [bounds.getWest(), bounds.getSouth(), bounds.getEast(), bounds.getNorth()];
      writeBbox(bbox);
      updateRectangle(bbox);
    };
    surface.addEventListener("pointermove", draw);
    surface.addEventListener("pointerup", (event) => {
      if (!anchor) return;
      draw(event);
      anchor = null;
      drawMode(false);
    });
    surface.addEventListener("pointercancel", () => { anchor = null; drawMode(false); });
    drawButton.addEventListener("click", () => drawMode(!surface.classList.contains("drawing")));
    for (const key of coordinates) form.elements[key].addEventListener("change", () => updateRectangle(readBbox(), true));
  }

  // Открытие формы для создания новой зоны (item=null) или редактирования текущей.
  function show(item) {
    editing = item;
    form.reset();
    error.hidden = true;
    byId("dialog-title").textContent = item ? "Настройки зоны" : "Новая зона";
    form.elements.name.value = item?.name || "";
    form.elements.kind.value = item?.kind || "inland";
    form.elements.start_date.min = settings.earliest;
    form.elements.start_date.max = settings.today;
    form.elements.start_date.value = item?.start_date || settings.currentWeek;
    dialog.showModal();
    if (!editor) init();
    // Пересчитываем размер карты на следующем кадре, когда диалог уже отрендерен.
    requestAnimationFrame(() => editor.invalidateSize());
    anchor = null;
    drawMode(false);
    const bbox = item?.bbox || [NaN, NaN, NaN, NaN];
    writeBbox(bbox);
    updateRectangle(bbox, Boolean(item));
    if (!item && zone) editor.fitBounds(box(zone.bbox), { maxZoom: 12, padding: [20, 20] });
  }

  document.querySelectorAll("[data-new-zone]").forEach((button) => button.addEventListener("click", () => show(null)));
  document.querySelector("[data-edit-zone]")?.addEventListener("click", () => show(zone));
  document.querySelector("[data-close-editor]").addEventListener("click", () => dialog.close());
  // Закрываем диалог по клику на затемнённую область вокруг окна.
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });

  // Отправка данных зоны (POST для новой, PATCH для редактируемой) с предварительной проверкой координат.
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const bbox = readBbox();
    if (bbox.some((v) => !Number.isFinite(v))) {
      error.textContent = "Выделите область на карте или введите все четыре координаты.";
      error.hidden = false;
      return;
    }
    const submit = form.querySelector('button[type="submit"]');
    submit.disabled = true;
    error.hidden = true;
    try {
      const result = await api(editing ? `/api/zones/${editing.id}` : "/api/zones", {
        method: editing ? "PATCH" : "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: form.elements.name.value, bbox, start_date: form.elements.start_date.value,
          kind: form.elements.kind.value,
        }),
      });
      const saved = await result.json();
      location.assign(`/zones/${saved.id}${editing ? `?week=${settings.week}` : ""}`);
    } catch (issue) {
      error.textContent = issue.message;
      error.hidden = false;
      submit.disabled = false;
    }
  });
}
