// Отрисовка адаптивных графиков динамики и сравнения на Canvas с интерактивной подсказкой.

import { dateLabel, element, numbers } from "./ui.js";

// Подбор «круглых» делений оси Y и границ диапазона для читаемых подписей.
function niceBounds(low, high, unit) {
  let lo = low;
  let hi = high;
  if (unit === "%") {
    lo = Math.min(lo, 0);
    hi = Math.max(hi, 0);
  }
  const span = hi - lo;
  const minSpan = unit === "%" ? 0.5 : Math.max(1, Math.abs(hi) * 0.01);
  if (span < minSpan) {
    const mid = (lo + hi) / 2;
    lo = mid - minSpan / 2;
    hi = mid + minSpan / 2;
  }
  const rawStep = (hi - lo) / 3;
  const magnitude = 10 ** Math.floor(Math.log10(rawStep));
  const normalized = rawStep / magnitude;
  const factor = normalized <= 1 ? 1 : normalized <= 2 ? 2 : normalized <= 2.5 ? 2.5 : normalized <= 5 ? 5 : 10;
  const step = factor * magnitude;
  const minTick = Math.floor(lo / step) * step;
  const maxTick = Math.ceil(hi / step) * step;
  const ticks = [];
  for (let v = minTick; v <= maxTick + step * 0.001; v += step) {
    ticks.push(Math.abs(v) < 1e-9 ? 0 : Number(v.toPrecision(10)));
  }
  return { min: ticks[0], max: ticks[ticks.length - 1], ticks };
}

export function chart(canvas, caption, rawPoints, rawSeries, unit, note) {
  // Обрезаем пустые ведущие и замыкающие недели без данных, чтобы график занимал всю ширину.
  let startIndex = 0;
  let endIndex = rawPoints.length - 1;
  while (startIndex < rawPoints.length && !rawSeries.some((line) => Number.isFinite(line.values[startIndex]))) {
    startIndex++;
  }
  while (endIndex > startIndex && !rawSeries.some((line) => Number.isFinite(line.values[endIndex]))) {
    endIndex--;
  }
  if (startIndex > endIndex) {
    startIndex = 0;
    endIndex = rawPoints.length - 1;
  } else if (endIndex - startIndex < 1) {
    startIndex = Math.max(0, endIndex - 1);
  }
  const points = rawPoints.slice(startIndex, endIndex + 1);
  const series = rawSeries.map((line) => ({ ...line, values: line.values.slice(startIndex, endIndex + 1) }));
  const values = series.flatMap((line) => line.values).filter(Number.isFinite);

  // Определяем, есть ли внутренние пропуски (например, из-за облачных недель), чтобы пояснить пунктир.
  const hasGaps = series.some((line) => {
    if (line.connected === false) return false;
    let seenValid = false;
    let seenGapAfterValid = false;
    for (const v of line.values) {
      if (Number.isFinite(v)) {
        if (seenGapAfterValid) return true;
        seenValid = true;
      } else if (seenValid) {
        seenGapAfterValid = true;
      }
    }
    return false;
  });

  // Формируем легенду серий и поясняющую подпись под графиком.
  caption.replaceChildren(...series.map((line) => {
    const item = element("span");
    const dot = element("i");
    dot.style.backgroundColor = line.color;
    item.append(dot, line.name);
    return item;
  }));
  const fullNote = [note, hasGaps ? "Пунктир — пропуск наблюдений из-за облачности." : ""].filter(Boolean).join(" ");
  if (fullNote) caption.append(element("p", fullNote));

  const wrap = canvas.closest(".chart-wrap");
  const tooltip = wrap?.querySelector(".chart-tooltip");
  let activeIndex = -1;
  let geom = null;

  function render() {
    const dpr = devicePixelRatio || 1;
    const { width, height } = canvas.getBoundingClientRect();
    if (!width || !height) return;
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.font = '500 11px -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", system-ui, sans-serif';

    if (!values.length) {
      ctx.fillStyle = "#86868b";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText("Нет данных для графика", width / 2, height / 2);
      geom = null;
      return;
    }

    // Вычисляем левый отступ по фактической ширине подписей, чтобы числа не обрезались.
    const { min, max, ticks } = niceBounds(Math.min(...values), Math.max(...values), unit);
    const formatTick = (v) => numbers.format(v) + (unit === "%" ? "%" : "");
    const maxLabelWidth = Math.max(...ticks.map((v) => ctx.measureText(formatTick(v)).width));
    const first = Math.ceil(maxLabelWidth) + 14;
    const last = width - 26;
    const top = 14;
    const bottom = height - 26;
    const x = (index) => points.length === 1
      ? (first + last) / 2
      : first + (last - first) * index / (points.length - 1);
    const y = (value) => bottom - ((value - min) / Math.max(1e-9, max - min)) * (bottom - top);
    geom = { first, last, top, bottom, x, y };

    // Горизонтальная сетка, пунктирная линия нуля (для %) и подписи оси Y.
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (const value of ticks) {
      const py = Math.round(y(value)) + 0.5;
      ctx.beginPath();
      if (unit === "%" && value === 0) {
        ctx.strokeStyle = "rgba(29, 29, 31, 0.22)";
        ctx.setLineDash([4, 4]);
      } else {
        ctx.strokeStyle = "rgba(29, 29, 31, 0.07)";
        ctx.setLineDash([]);
      }
      ctx.lineWidth = 1;
      ctx.moveTo(first, py);
      ctx.lineTo(last, py);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = "#86868b";
      ctx.fillText(formatTick(value), first - 8, py);
    }

    // Подписи дат по оси X с прореживанием на узких экранах.
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    ctx.fillStyle = "#86868b";
    const stepX = width < 380 && points.length > 4 ? 2 : 1;
    points.forEach((point, index) => {
      if (index % stepX === 0 || index === points.length - 1) {
        ctx.fillText(dateLabel(point.week, false), x(index), bottom + 8);
      }
    });

    // Вертикальная направляющая при наведении курсора на неделю.
    if (activeIndex >= 0 && activeIndex < points.length) {
      const gx = Math.round(x(activeIndex)) + 0.5;
      ctx.beginPath();
      ctx.strokeStyle = "rgba(0, 113, 227, 0.28)";
      ctx.lineWidth = 1;
      ctx.moveTo(gx, top - 4);
      ctx.lineTo(gx, bottom);
      ctx.stroke();
    }

    // Полупрозрачная градиентная заливка под линией тренда одной зоны (включая плавный переход через пропуски).
    if (series.length === 1 && series[0].connected !== false) {
      const line = series[0];
      const coords = line.values
        .map((v, i) => (Number.isFinite(v) ? [x(i), y(v)] : null))
        .filter(Boolean);
      if (coords.length >= 2) {
        const grad = ctx.createLinearGradient(0, top, 0, bottom);
        grad.addColorStop(0, "rgba(0, 113, 227, 0.13)");
        grad.addColorStop(1, "rgba(0, 113, 227, 0.0)");
        ctx.beginPath();
        ctx.moveTo(coords[0][0], bottom);
        for (const [px, py] of coords) ctx.lineTo(px, py);
        ctx.lineTo(coords[coords.length - 1][0], bottom);
        ctx.closePath();
        ctx.fillStyle = grad;
        ctx.fill();
      }
    }

    // Отрисовка линий серий: соседние недели — сплошной линией, через облачные пропуски — мягким пунктиром.
    for (const line of series) {
      ctx.strokeStyle = line.color;
      ctx.lineWidth = 2.25;
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      let lastPoint = null;
      let lastIdx = -1;
      line.values.forEach((value, i) => {
        if (!Number.isFinite(value)) return;
        const [px, py] = [x(i), y(value)];
        if (lastPoint && line.connected !== false) {
          const isGap = i - lastIdx > 1;
          ctx.save();
          ctx.beginPath();
          if (isGap) {
            ctx.setLineDash([4, 5]);
            ctx.globalAlpha = 0.55;
            ctx.lineWidth = 1.85;
          }
          ctx.moveTo(...lastPoint);
          ctx.lineTo(px, py);
          ctx.stroke();
          ctx.restore();
        }
        lastPoint = [px, py];
        lastIdx = i;
      });
      line.values.forEach((value, i) => {
        if (!Number.isFinite(value)) return;
        const [px, py] = [x(i), y(value)];
        const isHot = i === activeIndex;
        ctx.beginPath();
        ctx.arc(px, py, isHot ? 5 : 3.5, 0, 2 * Math.PI);
        ctx.fillStyle = "#ffffff";
        ctx.fill();
        ctx.lineWidth = isHot ? 2.5 : 2;
        ctx.strokeStyle = line.color;
        ctx.stroke();
      });
    }
  }

  // Поиск ближайшей недели под курсором и обновление всплывающей подсказки.
  function updateHover(clientX) {
    if (!geom || !tooltip) return;
    const rect = canvas.getBoundingClientRect();
    const relX = clientX - rect.left;
    let nearest = -1;
    let bestDist = Infinity;
    for (let i = 0; i < points.length; i++) {
      const d = Math.abs(geom.x(i) - relX);
      if (d < bestDist) {
        bestDist = d;
        nearest = i;
      }
    }
    const entries = series
      .map((line) => ({ name: line.name, color: line.color, value: line.values[nearest] }))
      .filter((item) => Number.isFinite(item.value));
    if (nearest === -1 || !entries.length) {
      if (activeIndex !== -1) {
        activeIndex = -1;
        tooltip.hidden = true;
        render();
      }
      return;
    }
    activeIndex = nearest;
    render();
    tooltip.replaceChildren();
    tooltip.append(element("strong", dateLabel(points[nearest].week)));
    for (const item of entries) {
      const row = element("div");
      row.className = "tooltip-row";
      const dot = element("i");
      dot.style.backgroundColor = item.color;
      const val = (unit === "%" && item.value > 0 ? "+" : "") + numbers.format(item.value) + (unit === "%" ? "%" : ` ${unit}`);
      row.append(dot, element("span", series.length > 1 ? `${item.name}: ` : ""), element("b", val));
      tooltip.append(row);
    }
    tooltip.hidden = false;
    const px = geom.x(nearest);
    const tipWidth = tooltip.offsetWidth;
    const left = Math.min(Math.max(8, px - tipWidth / 2), rect.width - tipWidth - 8);
    tooltip.style.left = `${left}px`;
  }

  canvas.addEventListener("pointermove", (event) => updateHover(event.clientX));
  canvas.addEventListener("pointerleave", () => {
    if (activeIndex !== -1) {
      activeIndex = -1;
      if (tooltip) tooltip.hidden = true;
      render();
    }
  });

  new ResizeObserver(render).observe(canvas);
  render();
}
