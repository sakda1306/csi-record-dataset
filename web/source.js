// CSI source picker on the web pages: USB serial or Raspberry Pi over UDP.
// Pure helpers (tested with node) plus one small DOM renderer shared by monitor and phone.
"use strict";

const SOURCE_TITLES = { serial: "USB Serial", udp: "Raspberry Pi" };

function sourceDetail(s) {
  if (!s) return "ไม่มีข้อมูล";
  if (s.error) return s.error;
  if (s.label) return s.rate_hz ? `${s.label} · ${s.rate_hz} Hz` : s.label;
  return "ไม่มีข้อมูล";
}

// Two buttons; the switch is only allowed while idle (the engine refuses it otherwise).
function sourceButtons(link, phase) {
  const sources = (link && link.sources) || {};
  return ["serial", "udp"].map((mode) => ({
    mode,
    title: SOURCE_TITLES[mode],
    detail: sourceDetail(sources[mode]),
    active: !!link && link.source === mode,
    ok: !!(sources[mode] && sources[mode].ok),
    enabled: phase === "idle",
  }));
}

// Status text for the link chip.
function linkLine(link) {
  const udp = link.source === "udp";
  const name = udp ? "Pi" : "Rx";
  const where = link.port ? ` ${link.port}` : "";
  if (!link.port_ok) return `${name}${where}: ไม่ได้เชื่อมต่อ`;
  if (link.status === "none") return `${name}${where}: ไม่มีสัญญาณจาก Tx`;
  let s = `${name}${where}: ${link.rate_hz} Hz`;
  if (udp) {
    if (link.gw_loss_pct !== null && link.gw_loss_pct !== undefined) s += ` · หาย Pi→คอม ${link.gw_loss_pct}%`;
    if (link.lag_p99_ms !== null && link.lag_p99_ms !== undefined) s += ` · หน่วง ${link.lag_p99_ms} ms`;
  }
  return s;
}

// Phone chip: serial keeps the short text it always had; UDP uses the full line.
function phoneLinkLine(link) {
  if (link.source === "udp") return linkLine(link);
  if (!link.port_ok) return "Rx ไม่ได้เชื่อมต่อ";
  if (link.status === "none") return "ไม่มีสัญญาณจาก Tx";
  const loss = link.air_loss_pct === null || link.air_loss_pct === undefined ? "–" : Number(link.air_loss_pct).toFixed(0);
  return `${link.rate_hz} Hz · หาย ${loss}%`;
}

// True when the buttons in a container (modes joined by ",") no longer match `items`.
function pickerNeedsRebuild(builtModes, items) {
  return builtModes !== items.map((it) => it.mode).join(",");
}

// Fills `el` with the two buttons. onPick(mode, btn) is called on a tap of the inactive one.
// The buttons are built once and then updated in place every tick, so a click or the focus
// is never lost to a rebuild; only a change of the set of buttons rebuilds them.
function renderSourcePicker(el, link, phase, onPick) {
  const items = sourceButtons(link, phase);
  el._srcPick = onPick;
  if (pickerNeedsRebuild(el.dataset.modes, items) || el.children.length !== items.length) {
    el.textContent = "";
    for (const it of items) {
      const b = document.createElement("button");
      b.type = "button";
      const t = document.createElement("b");
      t.textContent = it.title;
      b.append(t, document.createElement("small"));
      b.onclick = () => {
        if (b.getAttribute("aria-pressed") !== "true") el._srcPick(it.mode, b);
      };
      el.append(b);
    }
    el.dataset.modes = items.map((it) => it.mode).join(",");
  }
  items.forEach((it, i) => {
    const b = el.children[i];
    const cls = "src-btn " + (it.active ? "btn-ok" : "btn-ghost");
    if (b.className !== cls) b.className = cls;
    if (b.disabled !== !it.enabled) b.disabled = !it.enabled;
    b.setAttribute("aria-pressed", it.active ? "true" : "false");
    const d = b.querySelector("small");
    if (d.textContent !== it.detail) d.textContent = it.detail;
    const warn = !it.ok && !it.active ? "s-warn" : "";
    if (d.className !== warn) d.className = warn;
  });
}

if (typeof module !== "undefined") module.exports = {
  sourceButtons, linkLine, phoneLinkLine, sourceDetail, pickerNeedsRebuild, renderSourcePicker,
};
