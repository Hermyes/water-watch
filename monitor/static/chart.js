import { dateLabel, element, numbers } from "./ui.js";

export function chart(canvas, caption, points, series, unit, note) {
  const values = series.flatMap((line) => line.values).filter(Number.isFinite);
  caption.replaceChildren(...series.map((line) => {
    const item = element("span");
    const dot = element("i");
    dot.style.backgroundColor = line.color;
    item.append(dot, line.name);
    return item;
  }));
  if (note) caption.append(element("p", note));
  const dpr = devicePixelRatio || 1;
  function render() {
    const { width, height } = canvas.getBoundingClientRect();
    if (!width || !height) return;
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.font = "11px system-ui";
    ctx.fillStyle = "#536884";
    if (!values.length) {
      ctx.textAlign = "center";
      ctx.fillText("Нет данных для графика", width/2, height/2);
      return;
    }
    const first = 48;
    const last = width - 18;
    const bottom = height - 23;
    const low = Math.min(...values, ...(unit === "%" ? [0] : []));
    const high = Math.max(...values, ...(unit === "%" ? [0] : []));
    const pad = Math.max(unit === "%" ? .25 : 1, (high - low)*.17);
    const x = (index) => first + (last-first) * index / Math.max(1, points.length-1);
    const y = (value) => bottom - (value-low+pad)/(high-low+2*pad)*(bottom-10);
    for (let i = 0; i < 4; i++) {
      const value = low-pad+(high-low+2*pad)*i/3;
      const origin = y(value);
      ctx.beginPath();
      ctx.strokeStyle = "#dce7f3";
      ctx.moveTo(first, origin);
      ctx.lineTo(last, origin);
      ctx.stroke();
      ctx.textAlign = "right";
      ctx.fillText(numbers.format(value) + (unit === "%" ? "%" : ""), first-5, origin+3);
    }
    ctx.textAlign = "center";
    points.forEach((point,index) => {
      if (width > 460 || index % 2 === 1) ctx.fillText(dateLabel(point.week, false), x(index), bottom+15);
    });
    for (const line of series) {
      ctx.strokeStyle = line.color;
      ctx.fillStyle = line.color;
      ctx.lineWidth = 2.2;
      let previous = null;
      line.values.forEach((value,i) => {
        if (value == null) {
          previous = null;
          return;
        }
        const [px, py] = [x(i), y(value)];
        if (previous && line.connected !== false) {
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
  new ResizeObserver(render).observe(canvas);
  render();
}
