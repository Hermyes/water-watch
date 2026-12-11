// Общие утилиты интерфейса: форматирование дат/чисел, запросы к API и инициализация карты Leaflet.

export const byId = (id) => document.getElementById(id);
export const payload = (id) => JSON.parse(byId(id)?.textContent || "null");
export const settings = payload("settings");
export const numbers = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 1 });

// Преобразование [west, south, east, north] в формат границ Leaflet [[south, west], [north, east]].
export const box = ([w, s, e, n]) => [[s, w], [n, e]];

export function element(tag, value) {
  const node = document.createElement(tag);
  if (value !== undefined) node.textContent = value;
  return node;
}

// Форматирование ISO-даты в короткую русскую подпись в UTC.
export function dateLabel(iso, year = true) {
  if (!iso) return "—";
  return new Intl.DateTimeFormat("ru-RU", {
    day: "numeric", month: "short", ...(year ? { year: "numeric" } : {}), timeZone: "UTC",
  }).format(new Date(iso.slice(0, 10) + "T12:00:00Z"));
}

// Вычисление даты понедельника ISO-недели для выбранного дня в календаре.
export function weekOf(value) {
  const date = new Date(value + "T12:00:00Z");
  date.setUTCDate(date.getUTCDate() - (date.getUTCDay() + 6) % 7);
  return date.toISOString().slice(0, 10);
}

// Формирование безопасного URL для растровых продуктов зоны.
export function product(reference) {
  return "/products/" + reference.split("/").map(encodeURIComponent).join("/");
}

// Обёртка над fetch с разбором JSON-сообщения об ошибке от сервера.
export async function api(url, options) {
  const response = await fetch(url, options);
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.error || "Данные временно недоступны.");
  }
  return response;
}

// Инициализация карты OpenStreetMap с отключённым зумом колесом, чтобы не мешать прокрутке страницы.
export function openMap(container) {
  const map = L.map(container, { scrollWheelZoom: false, zoomSnap: .25 }).setView([46.03, 74.4], 5);
  L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    attribution: 'Карта © <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
    minZoom: 2, maxZoom: 19,
  }).addTo(map);
  map.attributionControl.setPrefix(false);
  return map;
}
