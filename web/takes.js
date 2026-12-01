// Recorded takes on the web pages: heatmap colours and drawing, take cards, the batch summary.
// Needs common.js (getPin). Colours are the ones of tools/action-editor in the project repo.
"use strict";

const VIRIDIS = [[68, 1, 84], [59, 82, 139], [33, 145, 140], [94, 201, 98], [253, 231, 37]];
const DIVERGING = [[90, 190, 255], [30, 90, 170], [28, 31, 37], [185, 60, 50], [255, 170, 80]];
const HEAT_GAP = 255;

// byte 0..254 from /api/heatmap -> [r, g, b]; 255 = no frames
function heatColor(byte, mode) {
  if (byte === HEAT_GAP) return [0, 0, 0];
  const stops = mode === "sub" ? DIVERGING : VIRIDIS;
  const x = Math.min(1, Math.max(0, byte / 254)) * (stops.length - 1);
  const i = Math.min(stops.length - 2, Math.floor(x)), f = x - i;
  return stops[i].map((v, c) => Math.round(v + (stops[i + 1][c] - v) * f));
}

async function fetchApi(path) {
  const r = await fetch(path, { cache: "no-store", headers: { "X-Pin": encodeURIComponent(getPin()) } });
  let body = {};
  try { body = await r.json(); } catch { /* empty */ }
  if (!r.ok) {
    const err = new Error(body.error || "HTTP " + r.status);
    err.status = r.status;
    throw err;
  }
  return body;
}

// each screen remembers its own choice
let bgSub = null;
function getBgSub() {
  if (bgSub === null) {
    try { bgSub = localStorage.getItem("csirec.bgsub") !== "0"; } catch { bgSub = true; }
  }
  return bgSub;
}
function setBgSub(on) {
  bgSub = !!on;
  try { localStorage.setItem("csirec.bgsub", on ? "1" : "0"); } catch { /* private mode */ }
  document.querySelectorAll(".take").forEach((el) => el._redraw());
  document.querySelectorAll(".bg-toggle").forEach(labelBgButton);
}
function labelBgButton(b) {
  b.textContent = `ลบพื้นหลัง: ${getBgSub() ? "เปิด" : "ปิด"}`;
  b.setAttribute("aria-pressed", String(getBgSub()));
}
function bgButton() {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "btn-ghost bg-toggle";
  b.onclick = () => setBgSub(!getBgSub());
  labelBgButton(b);
  return b;
}

// ------------------------------------------------------------------ drawing
function bytesOf(b64) { return Uint8Array.from(atob(b64), (c) => c.charCodeAt(0)); }

// time -> x, subcarrier -> y (-26 on top), the cue in red, the estimated movement in white
function drawHeat(canvas, view, mode, width, height) {
  canvas.width = width;
  canvas.height = height;
  const data = bytesOf(mode === "sub" ? view.sub : view.raw);
  const off = document.createElement("canvas");
  off.width = view.bins;
  off.height = view.nsc;
  const og = off.getContext("2d"), img = og.createImageData(view.bins, view.nsc);
  for (let t = 0; t < view.bins; t++) {
    for (let s = 0; s < view.nsc; s++) {
      const o = (s * view.bins + t) * 4;
      img.data.set(heatColor(data[t * view.nsc + s], mode), o);
      img.data[o + 3] = 255;
    }
  }
  og.putImageData(img, 0, 0);
  const g = canvas.getContext("2d");
  g.imageSmoothingEnabled = false;
  g.drawImage(off, 0, 0, width, height);
  const x = (s) => Math.round(s / view.duration_s * width);
  const line = Math.max(2, Math.round(width / 300));
  if (view.action_start_s !== null && view.action_end_s !== null) {
    g.fillStyle = "rgba(255,255,255,.9)";
    for (const s of [view.action_start_s, view.action_end_s]) g.fillRect(x(s), 0, line, height);
  }
  if (view.cue_s) {
    g.fillStyle = "#ff3b3b";
    g.fillRect(x(view.cue_s), 0, line, height);
  }
}

function modeOf(view) { return getBgSub() && view.sub ? "sub" : "raw"; }

function legendOf(view) {
  const base = view.baseline
    ? ` · baseline ${(view.baseline.recorded_at || "").slice(0, 10)} ${view.baseline.name}` : "";
  return modeOf(view) === "sub" ? `ลบพื้นหลังแล้ว สเกล ±10${base}` : `สัญญาณดิบ สเกล 0–${view.raw_max}`;
}

function zoomHeat(view, title) {
  const box = document.createElement("div");
  box.className = "overlay zoom";
  const canvas = document.createElement("canvas");
  drawHeat(canvas, view, modeOf(view), 1200, 520);
  const text = document.createElement("div");
  text.textContent = `${title} — ${legendOf(view)} · เส้นแดง = สัญญาณ · เส้นขาว = ช่วงท่า · กดเพื่อปิด`;
  box.append(canvas, text);
  box.onclick = () => box.remove();
  document.body.append(box);
}
function closeZoom() {
  const box = document.querySelector(".zoom");
  if (box) box.remove();
  return !!box;
}

// ------------------------------------------------------------------ loading
const heatCache = new Map(); // take id -> view
function clearHeatCache() { heatCache.clear(); }

let seen = null;
function watchCard(el) {
  if (!seen) {
    seen = new IntersectionObserver((entries) => {
      for (const e of entries) {
        if (!e.isIntersecting) continue;
        seen.unobserve(e.target);
        e.target._load();
      }
    }, { rootMargin: "200px" });
  }
  seen.observe(el);
}
function retryFailedCards() {
  document.querySelectorAll(".take.failed").forEach((el) => { el.classList.remove("failed"); el._load(); });
}

// badges: [{text, cls}]. With `checked` the card has a keep box and calls onToggle(bool).
function takeCard({ id, title, badges = [], checked, onToggle, onView }) {
  const el = document.createElement("article");
  el.className = "take panel";
  el.innerHTML = `<div class="take-h"><label class="take-check"><input type="checkbox"><span></span></label>
      <span class="take-badges"></span></div>
    <button type="button" class="take-plot" aria-label="ขยายภาพ"><canvas width="500" height="156"></canvas>
      <span class="take-msg">กำลังโหลด…</span></button>
    <div class="take-note"></div>`;
  const box = el.querySelector("input"), canvas = el.querySelector("canvas");
  const msg = el.querySelector(".take-msg"), note = el.querySelector(".take-note");
  el.querySelector(".take-check span").textContent = title;
  if (checked === undefined) box.remove();
  else {
    box.checked = checked;
    box.onchange = () => onToggle(box.checked);
  }
  for (const b of badges) {
    const s = document.createElement("span");
    s.className = "tag " + (b.cls || "");
    s.textContent = b.text;
    el.querySelector(".take-badges").append(s);
  }
  let view = null;
  el._redraw = () => {
    if (!view) return;
    note.replaceChildren();
    const add = (text, cls) => {
      const d = document.createElement("div");
      d.className = cls;
      d.textContent = text;
      note.append(d);
    };
    if (view.error) {
      msg.textContent = "ไม่มีภาพ";
      add(view.error, "s-bad");
      return;
    }
    msg.textContent = "";
    drawHeat(canvas, view, modeOf(view), 500, 156);
    if (view.warning) add(view.warning, "s-warn");
    add(legendOf(view), "muted");
  };
  el._load = async () => {
    try {
      view = heatCache.get(id) || await fetchApi("/api/heatmap?id=" + encodeURIComponent(id));
      heatCache.set(id, view);
      el._redraw();
      if (onView) onView(view);
    } catch (e) {
      el.classList.add("failed");
      msg.textContent = e.status === 403 ? "ต้องใส่ PIN" : "โหลดภาพไม่ได้ (กดเพื่อลองใหม่)";
      if (e.status === 403) document.dispatchEvent(new CustomEvent("csirec:forbidden", { detail: e.message }));
    }
  };
  el.querySelector(".take-plot").onclick = () => {
    if (el.classList.contains("failed")) { el.classList.remove("failed"); msg.textContent = "กำลังโหลด…"; el._load(); }
    else if (view && !view.error) zoomHeat(view, title);
  };
  watchCard(el);
  return el;
}

// ------------------------------------------------------------------ batch summary
// The tick state lives on the server, so both screens show the same boxes. render() is called on
// every status message and only builds the cards again for a new summary.
function SummaryView(root, { onMark, onConfirm }) {
  let key = null, summary = null, armed = "", armedAt = 0;
  const cards = new Map();
  let button = null, errBox = null;

  const dropped = () => summary.takes.filter((t) => !t.keep).map((t) => t.take_id);

  function label() {
    const drop = dropped();
    if (armed !== drop.join()) armed = "";
    button.textContent = armed
      ? `กดอีกครั้งเพื่อทิ้ง ${drop.length} รายการ`
      : `ยืนยัน: เก็บ ${summary.takes.length - drop.length} · ทิ้ง ${drop.length}`;
    button.className = "go " + (armed ? "btn-bad" : "btn-ok");
  }

  function press() {
    const drop = dropped();
    if (drop.length && armed !== drop.join()) {
      armed = drop.join();
      armedAt = Date.now();
      label();
      return;
    }
    if (drop.length && Date.now() - armedAt < 600) return;  // a double tap is not a confirmation
    errBox.textContent = "";
    onConfirm(drop, summary.id);
  }

  function build() {
    clearHeatCache();  // a take recorded to replace a rejected one has the same file name
    root.innerHTML = `<div class="sum-head"><div><div class="sum-title"></div>
        <div class="muted sum-sub"></div><div class="muted sum-base"></div></div></div>
      <div class="sum-grid"></div>
      <div class="sum-foot"><div class="err" role="alert"></div><button type="button"></button></div>`;
    root.querySelector(".sum-title").textContent = `สรุปชุด: ${summary.step_name}`;
    root.querySelector(".sum-sub").textContent =
      `ห้อง ${summary.room.toUpperCase()} · ${summary.volunteer} · เก็บแล้ว ${summary.takes.length}/${summary.reps} ครั้ง` +
      " · เอาติ๊กออก = ย้ายไป _discarded";
    root.querySelector(".sum-head").append(bgButton());
    const base = root.querySelector(".sum-base");
    cards.clear();
    for (const t of summary.takes) {
      const badges = [t.verdict === "pass"
        ? { text: "ผ่าน", cls: "ok" } : { text: "ไม่ผ่าน", cls: "bad" }];
      if (t.warnings.length) badges.push({ text: "มีคำเตือน", cls: "test" });
      const card = takeCard({
        id: t.id, title: `ครั้งที่ ${t.trial} · ${t.name}`, badges, checked: t.keep,
        onToggle: (keep) => onMark(t.take_id, keep, summary.id),
        onView: (v) => {
          if (v.baseline) base.textContent = `baseline: ${(v.baseline.recorded_at || "").slice(0, 10)} ${v.baseline.name}`;
        },
      });
      const why = [...t.reasons, ...t.warnings];
      if (why.length) {
        const d = document.createElement("div");
        d.className = "s-warn take-why";
        d.textContent = why.join(" · ");
        card.append(d);
      }
      cards.set(t.take_id, card);
      root.querySelector(".sum-grid").append(card);
    }
    button = root.querySelector(".sum-foot button");
    errBox = root.querySelector(".sum-foot .err");
    button.onclick = press;
  }

  return {
    render(next) {
      if (!next) {
        if (key !== null) { key = null; summary = null; armed = ""; root.innerHTML = ""; closeZoom(); }
        root.hidden = true;
        return;
      }
      summary = next;
      const k = `${next.id}:${next.takes[0]?.id}`;
      root.hidden = false;
      if (k !== key) { key = k; armed = ""; build(); }
      for (const t of next.takes) {
        const card = cards.get(t.take_id);
        card.querySelector("input").checked = t.keep;
        card.classList.toggle("dropped", !t.keep);
      }
      label();
    },
    showError(message) { if (errBox) errBox.textContent = message || ""; },
  };
}

if (typeof module !== "undefined") module.exports = { heatColor, VIRIDIS, DIVERGING };
