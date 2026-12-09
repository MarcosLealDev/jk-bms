/* JK-BMS web UI — vanilla JS, no build step. */
"use strict";

// ---------------------------------------------------------------- utilities
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const SERIES = ["--s1", "--s2", "--s3", "--s4", "--s5", "--s6", "--s7", "--s8"].map((v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim());
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();

let REG = null;          // /api/registers
let F = {};              // tag -> field
let snap = null;         // last snapshot
let current = null;      // current page object

async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "content-type": "application/json" }, ...opts });
  let body = null;
  try { body = await res.json(); } catch (_) { /* non-json */ }
  if (!res.ok) {
    const err = new Error((body && (body.detail || body.message)) || `${res.status} ${res.statusText}`);
    err.status = res.status;
    throw err;
  }
  return body;
}

function val(tag) { return snap && snap.values ? snap.values[tag] : undefined; }

function num(v, dec) {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  if (typeof v !== "number") return esc(v);
  return v.toFixed(dec ?? 0);
}

/** Format a field value: enum label, decimals and unit. */
function fmt(tag, v = val(tag), { unit = true } = {}) {
  const f = F[tag];
  if (v === null || v === undefined) return "—";
  if (!f) return esc(v);
  if (f.enum && Object.keys(f.enum).length && f.enum[String(v)] !== undefined) return esc(f.enum[String(v)]);
  if (Array.isArray(v)) return esc(v.join(" "));
  if (typeof v !== "number") return esc(v);
  if (f.tag.startsWith("TempBat") && v <= -100) return '<span class="muted">n/a</span>';
  const s = num(v, f.decimals);
  return unit && f.unit ? `${s}<small>${esc(f.unit)}</small>` : s;
}

function fmtDuration(sec) {
  if (sec == null) return "—";
  sec = Math.floor(sec);
  const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
  return `${d}D${h}H${m}M${s}S`;
}

function toast(msg, kind = "") {
  const t = $("#toast");
  t.className = `toast ${kind}`;
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (t.hidden = true), kind === "err" ? 7000 : 3500);
}

/** Modal. Returns a promise resolving to true (confirmed) / false. */
function modal({ title, html, okText = "Confirm", danger = false, typed = null }) {
  return new Promise((resolve) => {
    const box = $("#modalBox");
    box.innerHTML = `<h3>${esc(title)}</h3><div>${html}</div>
      ${typed ? `<p>Type <b class="mono">${esc(typed)}</b> to confirm:</p><input type="text" id="mTyped" autocomplete="off" autocapitalize="off" spellcheck="false">` : ""}
      <div class="actions"><button id="mCancel">Cancel</button><button id="mOk" class="${danger ? "danger" : "primary"}" ${typed ? "disabled" : ""}>${esc(okText)}</button></div>`;
    $("#modal").hidden = false;
    const close = (r) => { $("#modal").hidden = true; resolve(r); };
    $("#mCancel").onclick = () => close(false);
    $("#mOk").onclick = () => close(true);
    if (typed) {
      const inp = $("#mTyped");
      inp.oninput = () => ($("#mOk").disabled = inp.value.trim() !== typed);
      inp.focus();
    }
  });
}

/** Write one register through the API (settings or command). Asks to log in once if the session expired. */
async function writeTag(tag, value, { command = false, confirm = null } = {}) {
  const url = command ? `/api/command/${encodeURIComponent(tag)}` : `/api/settings/${encodeURIComponent(tag)}`;
  const send = () => api(url, { method: command ? "POST" : "PUT", body: JSON.stringify({ value, confirm }) });
  try {
    return await send();
  } catch (e) {
    if (e.status !== 401) throw e;
    AUTH.logged_in = false; renderAuth();
    if (!(await loginModal())) throw new Error("Not logged in, nothing was written");
    return send();
  }
}

// ------------------------------------------------------------------ auth
// Settings and controls are password protected; viewing is open.
let AUTH = { configured: false, logged_in: false, expires: null };
const ICON_LOCK = '<svg viewBox="0 0 24 24"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg>';
const ICON_UNLOCK = '<svg viewBox="0 0 24 24"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V8a4 4 0 0 1 7.5-2"/></svg>';
const MIN_PW = 8;

async function refreshAuth() {
  try { AUTH = await api("/api/auth"); } catch (_) { /* keep last state */ }
  renderAuth();
}

function renderAuth() {
  const b = $("#authBtn");
  if (!AUTH.configured) { b.innerHTML = `${ICON_LOCK}<span>Create password</span>`; b.title = "No password yet: create one to unlock settings and controls"; }
  else if (AUTH.logged_in) { b.innerHTML = `${ICON_UNLOCK}<span>Unlocked</span>`; b.title = `Unlocked until ${new Date(AUTH.expires * 1000).toLocaleString()}`; }
  else { b.innerHTML = `${ICON_LOCK}<span>Log in</span>`; b.title = "Log in to change settings and controls"; }
  b.classList.toggle("unlocked", !!AUTH.logged_in);
  if (current && current.applyLock) current.applyLock();
  clearTimeout(renderAuth._t);
  if (AUTH.logged_in && AUTH.expires) renderAuth._t = setTimeout(refreshAuth, Math.min(2 ** 31 - 1, Math.max(1000, AUTH.expires * 1000 - Date.now() + 1000)));
}

/**
 * Password form in the modal. fields: [{id, label, autocomplete}]; a field with
 * `repeat: "<id>"` must match that field. submit(values) does the API call and
 * returns the new auth state. Resolves true once it succeeded.
 */
function passwordForm({ title, intro = "", fields, okText, submit, done }) {
  return new Promise((resolve) => {
    const box = $("#modalBox");
    box.innerHTML = `<h3>${esc(title)}</h3>${intro}
      <form id="pwForm">${fields.map((f) => `<input type="password" id="${f.id}" autocomplete="${f.autocomplete}" placeholder="${esc(f.label)}" required style="display:block;width:100%;margin:6px 0">`).join("")}
      <div id="pwErr" class="dangerbox" hidden></div>
      <div class="actions"><button type="button" id="mCancel">Cancel</button><button type="submit" id="mOk" class="primary">${esc(okText)}</button></div></form>`;
    $("#modal").hidden = false;
    const close = (r) => { $("#modal").hidden = true; resolve(r); };
    const fail = (msg) => { $("#pwErr").hidden = false; $("#pwErr").textContent = msg; $("#mOk").disabled = false; };
    $("#mCancel").onclick = () => close(false);
    $(`#${fields[0].id}`).focus();
    $("#pwForm").onsubmit = async (e) => {
      e.preventDefault();
      const v = Object.fromEntries(fields.map((f) => [f.id, $(`#${f.id}`).value]));
      for (const f of fields) {
        if (f.repeat && v[f.id] !== v[f.repeat]) return fail("The new passwords do not match.");
        if (f.minLength && v[f.id].length < f.minLength) return fail(`Use at least ${f.minLength} characters.`);
      }
      $("#mOk").disabled = true;
      try {
        AUTH = await submit(v);
        renderAuth();
        if (done) toast(done, "ok");
        close(true);
      } catch (err) { fail(err.message); }
    };
  });
}

/** Login (or, before any password exists, first-run "Create password"). Resolves true once logged in. */
function loginModal() {
  if (!AUTH.configured) {
    return passwordForm({
      title: "Create a password",
      intro: `<p>No password is set yet. The password you choose here unlocks settings and controls, for everyone using this page.</p>`,
      fields: [{ id: "pwNew", label: `New password (at least ${MIN_PW} characters)`, autocomplete: "new-password", minLength: MIN_PW },
               { id: "pwRep", label: "Repeat password", autocomplete: "new-password", repeat: "pwNew" }],
      okText: "Create password",
      submit: (v) => api("/api/setup", { method: "POST", body: JSON.stringify({ password: v.pwNew }) }),
      done: "Password created, unlocked",
    });
  }
  return passwordForm({
    title: "Unlock settings & controls",
    fields: [{ id: "loginPw", label: "Password", autocomplete: "current-password" }],
    okText: "Log in",
    submit: (v) => api("/api/login", { method: "POST", body: JSON.stringify({ password: v.loginPw }) })
      .then((r) => ({ configured: true, logged_in: true, expires: r.expires })),
    done: "Unlocked",
  });
}

function changePasswordModal() {
  return passwordForm({
    title: "Change password",
    intro: `<p>Everyone else who is logged in will be logged out.</p>`,
    fields: [{ id: "pwCur", label: "Current password", autocomplete: "current-password" },
             { id: "pwNew", label: `New password (at least ${MIN_PW} characters)`, autocomplete: "new-password", minLength: MIN_PW },
             { id: "pwRep", label: "Repeat new password", autocomplete: "new-password", repeat: "pwNew" }],
    okText: "Change password",
    submit: (v) => api("/api/password", { method: "POST", body: JSON.stringify({ current: v.pwCur, new: v.pwNew }) }),
    done: "Password changed",
  });
}

async function logout() {
  await api("/api/logout", { method: "POST" });
  AUTH.logged_in = false; AUTH.expires = null; renderAuth(); toast("Logged out");
}

/** Header button: log in, or (logged in) a small account dialog. */
async function authButton() {
  if (!AUTH.logged_in) return loginModal();
  const box = $("#modalBox");
  box.innerHTML = `<h3>Settings &amp; controls unlocked</h3>
    <p class="muted">Until ${esc(new Date(AUTH.expires * 1000).toLocaleString())}</p>
    <div class="actions"><button id="mCancel">Close</button><button id="mPw">Change password</button><button id="mOut" class="primary">Log out</button></div>`;
  $("#modal").hidden = false;
  const close = () => { $("#modal").hidden = true; };
  $("#mCancel").onclick = close;
  $("#mOut").onclick = () => { close(); logout(); };
  $("#mPw").onclick = () => { close(); changePasswordModal(); };
}

function lockBar(what) {
  return `<div class="lockbar" id="lockBar" hidden>${ICON_LOCK}<span>${esc(what)} are locked.</span><button class="primary" data-login>Log in to make changes</button></div>`;
}

// --------------------------------------------------------------- tooltip
const tip = document.createElement("div");
tip.className = "tip"; tip.hidden = true; document.body.appendChild(tip);
function showTip(e, html) { tip.innerHTML = html; tip.hidden = false; tip.style.left = `${e.clientX + 12}px`; tip.style.top = `${e.clientY + 12}px`; }
function hideTip() { tip.hidden = true; }

// ================================================================ pages
const pages = {};

// ---------------------------------------------------------------- status
pages.status = {
  render(root) {
    root.innerHTML = `
      <div class="chips">
        <div class="chip">Charge: <b id="cChg"></b></div>
        <div class="chip">Discharge: <b id="cDis"></b></div>
        <div class="chip">Balance: <b id="cBal"></b></div>
      </div>
      <div class="card">
        <div class="hero">
          <div><div class="big" id="hV">—</div><div class="sub">Pack voltage</div></div>
          <div><div class="big" id="hA">—</div><div class="sub" id="hState">Current</div></div>
        </div>
        <div class="soc" title="State of charge"><div id="socBar" style="width:0"></div><span id="socTxt">—</span></div>
      </div>
      <div class="grid2">
        <div class="card"><div class="kv" id="kvL"></div></div>
        <div class="card"><div class="kv" id="kvR"></div></div>
      </div>
      <h2>Cells voltage</h2>
      <div class="cells" id="stCells"></div>`;
  },
  update() {
    const v = snap.values, d = snap.derived || {};
    const onoff = (x) => (x ? '<span class="on">ON</span>' : '<span class="off">OFF</span>');
    $("#cChg").innerHTML = onoff(v.Charge);
    $("#cDis").innerHTML = onoff(v.Discharge);
    $("#cBal").innerHTML = v.BalanSta ? `<span class="on">${esc(F.BalanSta.enum[v.BalanSta] || "ON")}</span>` : (v.BalanEN ? '<span class="on">ON</span> <span class="muted">(idle)</span>' : onoff(0));
    $("#hV").innerHTML = `${num(v.BatVol, 2)}<sup>V</sup>`;
    $("#hA").innerHTML = `${num(v.BatCurrent, 2)}<sup>A</sup>`;
    $("#hState").textContent = { idle: "Idle", charging: "Charging", discharging: "Discharging" }[d.state] || "Current";
    const soc = v.SOCStateOfcharge ?? 0;
    $("#socBar").style.width = `${Math.max(0, Math.min(100, soc))}%`;
    $("#socBar").style.background = soc < 15 ? css("--critical") : soc < 30 ? css("--warning") : css("--good");
    $("#socTxt").textContent = `SOC ${soc}%`;
    const t = d.temps || {};
    const T = (x) => (x == null ? '<span class="muted">n/a</span>' : `${num(x, 1)}<small>°C</small>`);
    const row = (k, html) => `<div class="k">${k}:</div><div class="v">${html}</div>`;
    $("#kvL").innerHTML = [
      row("Battery power", `${num(Math.abs(v.BatWatt ?? 0), 1)}<small>W</small>`),
      row("Battery capacity", fmt("CapBatCell")),
      row("Remain capacity", fmt("SOCCapRemain")),
      row("Remain battery", `${soc}<small>%</small>`),
      row("State of health", fmt("SOCSOH")),
      row("Cycle count", fmt("SOCCycleCount")),
      row("Cycle capacity", fmt("SOCCycleCap")),
      row("Time emerg.", fmt("TimeEmergency")),
      row("Time enter sleep", fmt("TimeEnterSleep")),
      row("Precharge", fmt("Precharge")),
      row("Charger", fmt("ChargerPlugged")),
    ].join("");
    $("#kvR").innerHTML = [
      row("Ave. cell volt.", fmt("CellVolAve")),
      row("Cell volt. diff.", fmt("CellVdifMax")),
      row("Balance curr.", fmt("BalanCurrent")),
      row("MOS temp.", T(t.MOS)),
      row("Battery T1", T(t.T1)),
      row("Battery T2", T(t.T2)),
      ...(t.T3 != null ? [row("Battery T3", T(t.T3))] : []),
      ...(t.T4 != null ? [row("Battery T4", T(t.T4))] : []),
      ...(t.T5 != null ? [row("Battery T5", T(t.T5))] : []),
      row("Heating", `${fmt("Heating")}${v.HeatCurrent ? ` · ${fmt("HeatCurrent")}` : ""}`),
      row("Par-limiter", fmt("PCLModuleSta")),
      row("Alarms", (d.alarms || []).length ? `<span class="status critical"><i></i>${d.alarms.length} active</span>` : '<span class="status good"><i></i>None</span>'),
    ].join("");
    $("#stCells").innerHTML = cellTiles(d, false);
  },
};

function cellTiles(d, withWire) {
  const cells = d.cells || [];
  return cells.map((c) => {
    const cls = c.n === d.cell_max_n ? "max" : c.n === d.cell_min_n ? "min" : "";
    const tag = cls === "max" ? "MAX" : cls === "min" ? "MIN" : "";
    return `<div class="cell ${cls} ${c.wire_alarm ? "warn" : ""}"><span class="n">${String(c.n).padStart(2, "0")}</span>
      <span class="val">${num(c.v, 3)}<small>V</small></span>
      ${withWire ? `<span class="r">${num(c.r, 3)}Ω</span>` : `<span class="tag">${tag}</span>`}</div>`;
  }).join("");
}

// ---------------------------------------------------------------- cells
pages.cells = {
  render(root) {
    root.innerHTML = `
      <div class="grid2">
        <div class="card"><div class="kv" id="ckv"></div></div>
        <div class="card"><div class="kv" id="ckv2"></div></div>
      </div>
      <div class="chart"><h3>Deviation from average cell voltage (mV)</h3>
        <div id="devWrap"></div>
        <div class="muted" style="font-size:12px;margin:4px 8px">
          <span style="color:${SERIES[0]}">■</span> above average &nbsp; <span style="color:${SERIES[1]}">■</span> below average &nbsp; Balancing starts above the trigger delta.</div>
      </div>
      <h2>Cells voltage &amp; wire resistance</h2>
      <div class="cells" id="cTiles"></div>
      <h2>Cell table</h2>
      <div class="card"><table><thead><tr><th>Cell</th><th class="num">Voltage</th><th class="num">Δ avg</th><th class="num">Wire res.</th><th>Wire alarm</th></tr></thead><tbody id="cTable"></tbody></table></div>`;
  },
  update() {
    const v = snap.values, d = snap.derived || {};
    const row = (k, html) => `<div class="k">${k}:</div><div class="v">${html}</div>`;
    $("#ckv").innerHTML = [
      row("Cells", `${(d.cells || []).length} <small>of ${v.CellCount ?? "?"} configured</small>`),
      row("Average", fmt("CellVolAve")),
      row("Sum of cells", `${num(d.cell_sum, 3)}<small>V</small>`),
      row("Max", `${num(d.cell_max, 3)}<small>V</small> <small>(cell ${d.cell_max_n ?? "?"})</small>`),
      row("Min", `${num(d.cell_min, 3)}<small>V</small> <small>(cell ${d.cell_min_n ?? "?"})</small>`),
    ].join("");
    $("#ckv2").innerHTML = [
      row("Difference", fmt("CellVdifMax")),
      row("Balancer", `${fmt("BalanEN")} · ${fmt("BalanSta")}`),
      row("Balance current", fmt("BalanCurrent")),
      row("Trigger delta", fmt("VolBalanTrig")),
      row("Start voltage", fmt("VolStartBalan")),
    ].join("");
    $("#cTiles").innerHTML = cellTiles(d, true);
    const avg = v.CellVolAve || 0;
    $("#cTable").innerHTML = (d.cells || []).map((c) => `<tr><td>${c.n}</td><td class="num">${num(c.v, 3)} V</td>
      <td class="num">${c.v ? ((c.v - avg) * 1000).toFixed(0) : "—"} mV</td><td class="num">${num(c.r, 3)} Ω</td>
      <td>${c.wire_alarm ? '<span class="status warning"><i></i>Alarm</span>' : '<span class="status good"><i></i>OK</span>'}</td></tr>`).join("");
    drawDeviation($("#devWrap"), d.cells || [], avg, v.VolBalanTrig);
  },
};

function drawDeviation(el, cells, avg, trig) {
  const W = Math.max(280, el.clientWidth || 600), H = 200, padL = 40, padR = 8, padT = 10, padB = 24;
  const devs = cells.map((c) => (c.v ? (c.v - avg) * 1000 : 0));
  const lim = Math.max(5, Math.ceil(Math.max(...devs.map(Math.abs), (trig || 0) * 1000 * 0.6)));
  const y = (mv) => padT + (H - padT - padB) / 2 * (1 - mv / lim);
  const n = Math.max(1, cells.length), slot = (W - padL - padR) / n, bw = Math.min(36, slot - 2);
  let s = `<svg class="dev-svg" width="${W}" height="${H}" role="img" aria-label="Cell deviation from average">`;
  for (const t of [-lim, -lim / 2, 0, lim / 2, lim]) {
    s += `<line x1="${padL}" x2="${W - padR}" y1="${y(t)}" y2="${y(t)}" stroke="${t === 0 ? "#6b6f72" : "#2a2d2f"}" stroke-width="1"/>`;
    s += `<text x="${padL - 6}" y="${y(t) + 4}" text-anchor="end">${t > 0 ? "+" : ""}${Math.round(t)}</text>`;
  }
  if (trig) {
    const tm = trig * 1000 / 2;   // half the trigger delta on each side of the average
    if (tm < lim) for (const t of [tm, -tm]) s += `<line x1="${padL}" x2="${W - padR}" y1="${y(t)}" y2="${y(t)}" stroke="${css("--warning")}" stroke-dasharray="4 4" stroke-width="1" opacity=".6"/>`;
  }
  cells.forEach((c, i) => {
    const dv = devs[i], x = padL + i * slot + (slot - bw) / 2;
    const y0 = y(0), y1 = y(dv), top = Math.min(y0, y1), h = Math.max(1, Math.abs(y1 - y0));
    const color = dv >= 0 ? SERIES[0] : SERIES[1];
    // rounded data end, square at the baseline
    const r = Math.min(4, h, bw / 2);
    const path = dv >= 0
      ? `M${x},${y0} V${top + r} Q${x},${top} ${x + r},${top} H${x + bw - r} Q${x + bw},${top} ${x + bw},${top + r} V${y0} Z`
      : `M${x},${y0} V${top + h - r} Q${x},${top + h} ${x + r},${top + h} H${x + bw - r} Q${x + bw},${top + h} ${x + bw},${top + h - r} V${y0} Z`;
    s += `<path d="${path}" fill="${color}"/>`;
    s += `<rect x="${padL + i * slot}" y="${padT}" width="${slot}" height="${H - padT - padB}" fill="transparent" data-i="${i}"/>`;
    s += `<text x="${x + bw / 2}" y="${H - 8}" text-anchor="middle">${c.n}</text>`;
  });
  s += "</svg>";
  el.innerHTML = s;
  $$("rect[data-i]", el).forEach((r) => {
    const c = cells[+r.dataset.i], dv = devs[+r.dataset.i];
    r.onmousemove = (e) => showTip(e, `Cell ${c.n}: ${num(c.v, 3)} V<br>${dv >= 0 ? "+" : ""}${dv.toFixed(0)} mV vs avg`);
    r.onmouseleave = hideTip;
  });
}

// ---------------------------------------------------------------- settings
const SETTING_GROUPS = [
  ["voltage", "Voltage protection & SOC"],
  ["current", "Current protection & delays"],
  ["temperature", "Temperature protection"],
  ["balance", "Balancer"],
  ["battery", "Battery"],
  ["switches", "Switches & features"],
  ["system", "System"],
  ["io", "Ports, buzzer & dry contacts"],
  ["wire", "Cell connection wire resistance (µΩ)"],
];

pages.settings = {
  pending: {},
  render(root) {
    this.pending = {};
    const editable = REG.fields.filter((f) => f.writable && !f.hidden && f.area !== "commands");
    let html = `<div class="toolbar sticky"><span class="muted">Values are read from the BMS every 30 s. Edit fields, then review and save.</span>
      <span class="spacer"></span><button id="sBackups">Backups</button><button id="sReload">Re-read</button><button id="sReset" disabled>Discard</button>
      <button id="sSave" class="primary" disabled>Review &amp; save</button></div>${lockBar("Settings")}`;
    for (const [g, title] of SETTING_GROUPS) {
      const fs = editable.filter((f) => f.group === g);
      if (!fs.length) continue;
      const body = fs.map((f) => this.rowHtml(f)).join("");
      html += g === "wire"
        ? `<details class="card"><summary>${esc(title)}</summary>${body}</details>`
        : `<h2>${esc(title)}</h2><div class="card">${body}</div>`;
    }
    root.innerHTML = html;
    $$("[data-in]", root).forEach((inp) => {
      inp.addEventListener("input", () => this.onEdit(inp));
      inp.addEventListener("change", () => this.onEdit(inp));
    });
    $("#sReload").onclick = async () => { await api("/api/refresh", { method: "POST" }); toast("Re-reading settings…"); };
    $("#sReset").onclick = () => { this.pending = {}; this.syncInputs(true); this.updateButtons(); };
    $("#sSave").onclick = () => this.save();
    $("#sBackups").onclick = () => backupsModal();
    this.syncInputs(true);
    this.applyLock();
  },
  applyLock() {
    const locked = !AUTH.logged_in;
    $("#lockBar").hidden = !locked;
    if (locked && Object.keys(this.pending).length) { this.pending = {}; this.syncInputs(true); }
    $$("[data-in]").forEach((i) => (i.disabled = locked));
    this.updateButtons();
  },
  rowHtml(f) {
    const range = f.min != null ? `${f.min} … ${f.max} ${f.unit || ""}` : "";
    let input;
    const keys = Object.keys(f.enum || {});
    if (keys.length) {
      input = `<select data-in="${f.tag}">${keys.map((k) => `<option value="${k}">${esc(f.enum[k])}</option>`).join("")}</select>`;
    } else {
      const step = f.decimals ? (1 / 10 ** f.decimals) : 1;
      input = `<input type="number" data-in="${f.tag}" step="${step}" ${f.min != null ? `min="${f.min}"` : ""} ${f.max != null ? `max="${f.max}"` : ""} inputmode="decimal">`;
    }
    return `<div class="set-row" data-row="${f.tag}"><div class="lbl">${esc(f.name)}${f.danger ? ' <span class="status warning"><i></i>protected</span>' : ""}
      <small>${esc(f.tag)} · 0x${f.address.toString(16).toUpperCase()}${range ? ` · ${esc(range)}` : ""}</small></div>
      <div class="cur" data-cur="${f.tag}">—</div><div>${input}</div></div>`;
  },
  onEdit(inp) {
    const tag = inp.dataset.in, f = F[tag];
    const cur = val(tag);
    let nv = inp.tagName === "SELECT" ? Number(inp.value) : inp.value === "" ? null : Number(inp.value);
    const same = nv === null || (typeof cur === "number" && Math.abs(nv - cur) < (f.decimals ? 0.5 / 10 ** f.decimals : 0.5));
    if (same) delete this.pending[tag]; else this.pending[tag] = nv;
    $(`[data-row="${tag}"]`).classList.toggle("changed", !same);
    this.updateButtons();
  },
  updateButtons() {
    const n = Object.keys(this.pending).length;
    const locked = !AUTH.logged_in;
    $("#sSave").disabled = !n || locked; $("#sReset").disabled = !n || locked;
    $("#sSave").textContent = n ? `Review & save (${n})` : "Review & save";
  },
  syncInputs(force = false) {
    $$("[data-in]").forEach((inp) => {
      const tag = inp.dataset.in;
      if (!force && (tag in this.pending || document.activeElement === inp)) return;
      const v = val(tag);
      if (v === undefined || v === null) return;
      inp.value = inp.tagName === "SELECT" ? String(v) : (F[tag].decimals ? Number(v).toFixed(F[tag].decimals) : v);
      $(`[data-row="${tag}"]`).classList.remove("changed");
    });
  },
  update() {
    $$("[data-cur]").forEach((el) => (el.innerHTML = fmt(el.dataset.cur)));
    // hide wire resistance rows beyond the configured cell count
    const n = val("CellCount") || 32;
    $$('[data-row^="CellConWireRes"]').forEach((r) => (r.hidden = Number(r.dataset.row.replace("CellConWireRes", "")) >= n));
    this.syncInputs(false);
  },
  async save() {
    const tags = Object.keys(this.pending);
    const danger = tags.filter((t) => F[t].danger);
    const rows = tags.map((t) => {
      const f = F[t];
      return `<tr><td>${esc(f.name)}</td><td class="num">${fmt(t)}</td><td class="num">→ ${fmt(t, this.pending[t])}</td></tr>`;
    }).join("");
    const ok = await modal({
      title: `Write ${tags.length} setting${tags.length > 1 ? "s" : ""} to the BMS`,
      html: `<table>${rows}</table>
        <div class="warnbox">Each value is written, then read back and verified. Wrong protection settings can damage the battery.</div>
        ${danger.length ? `<div class="dangerbox">Includes protected settings: ${danger.map((t) => esc(F[t].name)).join(", ")}</div>` : ""}`,
      okText: "Write to BMS", danger: !!danger.length, typed: danger.length ? "CONFIRM" : null,
    });
    if (!ok) return;
    const errors = [];
    for (const t of tags) {
      try {
        await writeTag(t, this.pending[t], { confirm: F[t].danger ? t : null });
        delete this.pending[t];
        $(`[data-row="${t}"]`).classList.remove("changed");
      } catch (e) { errors.push(`${F[t].name}: ${e.message}`); }
    }
    this.updateButtons();
    if (errors.length) toast(errors.join(" · "), "err"); else toast(`Saved ${tags.length} setting(s), verified by read-back`, "ok");
  },
};

// --------------------------------------------------------- settings backups
/** Values that differ between a backup and the current BMS settings (same rounding as the Settings page). */
function backupDiffs(b) {
  return Object.keys(b.settings).filter((t) => {
    const f = F[t], cur = val(t), old = b.settings[t];
    if (!f || cur === undefined || cur === null) return false;
    if (typeof cur === "number" && typeof old === "number") return Math.abs(cur - old) >= (f.decimals ? 0.5 / 10 ** f.decimals : 0.5);
    return cur !== old;
  });
}

function openWide(html) {
  const box = $("#modalBox");
  box.classList.add("wide");
  box.innerHTML = html;
  $("#modal").hidden = false;
  return () => { $("#modal").hidden = true; box.classList.remove("wide"); };
}

/** Backup list: save (logged in), view, download, delete. */
async function backupsModal() {
  let list;
  try { list = await api("/api/backups"); } catch (e) { toast(e.message, "err"); return; }
  const when = (ts) => (ts ? new Date(ts * 1000).toLocaleString() : "—");
  const rows = list.map((b) => {
    const n = backupDiffs(b).length;
    return `<tr><td>${esc(b.name)}<small class="muted" style="display:block">${esc(b.created_by || "")}</small></td>
      <td>${esc(when(b.created))}</td>
      <td>${n ? `<span class="status warning"><i></i>${n} differ${n > 1 ? "" : "s"}</span>` : '<span class="status good"><i></i>same as now</span>'}</td>
      <td style="white-space:nowrap"><button data-view="${b.id}">View</button>
        <a href="/api/backups/${b.id}/download" download><button type="button">Download</button></a>
        ${AUTH.logged_in ? `<button data-del="${b.id}" class="danger">Delete</button>` : ""}</td></tr>`;
  }).join("");
  const close = openWide(`<h3>Settings backups</h3>
    <p class="muted">A backup keeps every writable setting as last read from the BMS (read every 30 s), so you can see later how things were set. Nothing is written to the BMS from here.</p>
    ${AUTH.logged_in
      ? `<form id="bkForm" class="toolbar"><input id="bkName" maxlength="100" placeholder="Name, e.g. Initial setup" required style="flex:1">
           <button type="submit" class="primary" id="bkSave">Save backup now</button></form>`
      : `<div class="warnbox">Log in to save a backup. Viewing and downloading are open.</div>`}
    ${list.length ? `<table><thead><tr><th>Name</th><th>Saved</th><th>Compared with now</th><th></th></tr></thead><tbody>${rows}</tbody></table>`
                  : `<p class="muted">No backups yet.</p>`}
    <div class="actions"><button id="mCancel">Close</button></div>`);
  $("#mCancel").onclick = close;
  if ($("#bkForm")) {
    $("#bkName").focus();
    $("#bkForm").onsubmit = async (e) => {
      e.preventDefault();
      $("#bkSave").disabled = true;
      try {
        const b = await api("/api/backups", { method: "POST", body: JSON.stringify({ name: $("#bkName").value }) });
        toast(`Backup "${b.name}" saved (${Object.keys(b.settings).length} values)`, "ok");
        close(); backupsModal();
      } catch (err) { toast(err.message, "err"); $("#bkSave").disabled = false; }
    };
  }
  $$("[data-view]").forEach((b) => (b.onclick = () => { close(); backupView(list.find((x) => x.id === Number(b.dataset.view))); }));
  $$("[data-del]").forEach((b) => (b.onclick = async () => {
    const item = list.find((x) => x.id === Number(b.dataset.del));
    close();
    if (await modal({ title: "Delete backup", html: `<p>Delete the backup <b>${esc(item.name)}</b>? This cannot be undone.</p>`, okText: "Delete", danger: true })) {
      try { await api(`/api/backups/${item.id}`, { method: "DELETE" }); toast("Backup deleted"); } catch (e) { toast(e.message, "err"); }
    }
    backupsModal();
  }));
}

/** One backup next to the current values, grouped like the Settings page. */
function backupView(b) {
  const diffs = new Set(backupDiffs(b));
  let onlyDiff = diffs.size > 0;
  const body = () => SETTING_GROUPS.map(([g, title]) => {
    const fs = REG.fields.filter((f) => f.group === g && f.tag in b.settings && (!onlyDiff || diffs.has(f.tag)));
    if (!fs.length) return "";
    return `<tr><th colspan="3" style="text-align:left;padding-top:12px">${esc(title)}</th></tr>` + fs.map((f) => {
      const d = diffs.has(f.tag);
      return `<tr class="${d ? "bk-diff" : ""}"><td>${esc(f.name)}</td><td class="num">${fmt(f.tag, b.settings[f.tag])}</td>
        <td class="num">${d ? "→ " : ""}${fmt(f.tag)}</td></tr>`;
    }).join("");
  }).join("");
  const info = b.bms || {};
  const close = openWide(`<h3>${esc(b.name)}</h3>
    <p class="muted">Saved ${esc(new Date(b.created * 1000).toLocaleString())}${b.created_by ? ` by ${esc(b.created_by)}` : ""}
      · ${esc([info.ManufacturerDeviceID, info.HardwareVersion && `HW ${info.HardwareVersion}`, info.SoftwareVersion && `SW ${info.SoftwareVersion}`].filter(Boolean).join(" · "))}</p>
    <div class="toolbar"><span>${diffs.size ? `<b>${diffs.size}</b> value${diffs.size > 1 ? "s" : ""} differ from the BMS now` : "All values are the same as the BMS now"}</span>
      <span class="spacer"></span>${diffs.size ? `<label><input type="checkbox" id="bkOnly" ${onlyDiff ? "checked" : ""}> Only differences</label>` : ""}</div>
    <table><thead><tr><th>Setting</th><th class="num">In backup</th><th class="num">Now</th></tr></thead><tbody id="bkBody">${body()}</tbody></table>
    <div class="actions"><button id="bkBack">Back</button><a href="/api/backups/${b.id}/download" download><button type="button">Download</button></a><button id="mCancel" class="primary">Close</button></div>`);
  if ($("#bkOnly")) $("#bkOnly").onchange = (e) => { onlyDiff = e.target.checked; $("#bkBody").innerHTML = body(); };
  $("#mCancel").onclick = close;
  $("#bkBack").onclick = () => { close(); backupsModal(); };
}

// ---------------------------------------------------------------- control
const SWITCHES = [
  ["BatChargeEN", "Charge", "Charge MOSFET enable", "Charge"],
  ["BatDisChargeEN", "Discharge", "Discharge MOSFET enable", "Discharge"],
  ["BalanEN", "Balance", "Active balancer enable", "BalanSta"],
  ["HeatEN", "Heating", "Heater output (if fitted)", "Heating"],
  ["ChargingFloatMode", "Charging float mode", "Use RFV after absorption", null],
  ["SmartSleep", "Smart sleep", "Sleep when idle", null],
  ["LCDAlwaysOn", "Display always on", "", null],
];

pages.control = {
  render(root) {
    const sw = SWITCHES.filter(([t]) => F[t]).map(([t, name, sub]) => `<div class="ctl"><div class="lbl">${esc(name)}<small>${esc(sub)}${sub ? " · " : ""}<span data-live="${t}"></span></small></div>
      <label class="switch"><input type="checkbox" data-sw="${t}"><span></span></label></div>`).join("");
    root.innerHTML = `${lockBar("Controls")}
      <h2>Switches</h2><div class="card">${sw}</div>
      <h2>Charge limit</h2>
      <div class="card">
        <div class="ctl"><div class="lbl">Limit charging by state of charge<small id="clStatus">—</small></div>
          <label class="switch"><input type="checkbox" id="clEn"><span></span></label></div>
        <div class="clbar" id="clBar" aria-hidden="true"><div class="band" id="clBand"></div><div class="mark" id="clMark"><span id="clMarkTxt"></span></div></div>
        <div class="clscale"><span>0%</span><span>50%</span><span>100%</span></div>
        <div class="clform">
          <label>Start charging at or below <span class="pct"><input type="number" id="clStart" min="0" max="100" step="1" inputmode="numeric"> %</span></label>
          <label>Stop charging at <span class="pct"><input type="number" id="clStop" min="0" max="100" step="1" inputmode="numeric"> %</span></label>
          <button class="primary" id="clSave">Save limits</button>
        </div>
        <p class="muted" style="font-size:12px;margin:8px 0 0">Runs on the Raspberry Pi (no browser needed). Uses the BMS SOC estimate and switches the charge MOSFET; BMS protections stay active.</p>
      </div>
      <h2>Clock</h2>
      <div class="card"><div class="kv" id="clk"></div>
        <div class="toolbar" style="margin-top:10px"><button id="tSync" class="primary">Sync BMS clock to Raspberry Pi time</button></div></div>
      <h2>Protected actions</h2>
      <div class="card">
        <div class="dangerbox">These commands act on the BMS immediately. Each one needs a typed confirmation.</div>
        <div class="ctl"><div class="lbl">Emergency start<small>Temporarily force discharge on (e.g. after under-voltage shutdown). Remaining: <span data-cur="TimeEmergency"></span></small></div><button class="danger" data-cmd="Emergency">Emergency</button></div>
        <div class="ctl"><div class="lbl">Protection shutdown<small>Turns the BMS output off</small></div><button class="danger" data-cmd="Shutdown">Shutdown</button></div>
        <div class="ctl"><div class="lbl">One-key LiFePO4 defaults<small>Overwrites protection parameters</small></div><button class="danger" data-cmd="LIFEPO4">Apply LFP</button></div>
        <div class="ctl"><div class="lbl">One-key NMC (Li-ion) defaults<small>Overwrites protection parameters</small></div><button class="danger" data-cmd="LIION">Apply NMC</button></div>
        <div class="ctl"><div class="lbl">One-key LTO defaults<small>Overwrites protection parameters</small></div><button class="danger" data-cmd="LTO">Apply LTO</button></div>
      </div>
      <h2>Calibration</h2>
      <div class="card">
        <div class="warnbox">Enter the value measured with a calibrated meter at this moment. BMS now reads <b data-cur="BatVol"></b> and <b data-cur="BatCurrent"></b>.</div>
        <div class="ctl"><div class="lbl">Voltage calibration<small>Actual pack voltage (V)</small></div><input type="number" step="0.001" id="calV" style="max-width:130px"><button class="danger" data-cal="VoltageCalibration">Calibrate</button></div>
        <div class="ctl"><div class="lbl">Current calibration<small>Actual pack current (A)</small></div><input type="number" step="0.001" id="calA" style="max-width:130px"><button class="danger" data-cal="CurrentCalibration">Calibrate</button></div>
      </div>`;
    $$("[data-sw]", root).forEach((cb) => (cb.onchange = () => this.toggle(cb)));
    $("#clEn").onchange = () => this.limitToggle();
    $("#clSave").onclick = () => this.limitSave();
    ["#clStart", "#clStop"].forEach((id) => ($(id).oninput = () => { $(id).dataset.dirty = "1"; this.drawBand(); }));
    $$("[data-cmd]", root).forEach((b) => (b.onclick = () => this.command(b.dataset.cmd)));
    $$("[data-cal]", root).forEach((b) => (b.onclick = () => this.calibrate(b.dataset.cal)));
    $("#tSync").onclick = async () => {
      try { const r = await writeTag("Timecalibration", null, { command: true }); toast(`BMS clock set (${r.value} s since 2020-01-01)`, "ok"); } catch (e) { toast(e.message, "err"); }
    };
    this.applyLock();
  },
  applyLock() {
    const locked = !AUTH.logged_in;
    $("#lockBar").hidden = !locked;
    $$("[data-sw], [data-cmd], [data-cal], #tSync, #calV, #calA, #clEn, #clStart, #clStop, #clSave").forEach((el) => (el.disabled = locked));
  },
  update() {
    const cl = snap.charge_limit;
    const managed = !!(cl && cl.enabled);
    $$("[data-sw]").forEach((cb) => {
      if (cb.dataset.busy) return;
      cb.checked = managed && cb.dataset.sw === "BatChargeEN" ? !!cl.charge_on : !!val(cb.dataset.sw);
    });
    for (const [t, , , live] of SWITCHES) {
      const el = $(`[data-live="${t}"]`);
      if (el && live) el.innerHTML = `actual: ${fmt(live)}`;
    }
    if (managed) $('[data-live="BatChargeEN"]').innerHTML = `managed by charge limit · BMS charge switch ${fmt("BatChargeEN")} · MOS ${fmt("Charge")}`;
    this.updateLimit(cl);
    $$("[data-cur]").forEach((el) => (el.innerHTML = fmt(el.dataset.cur)));
    const bms = snap.derived && snap.derived.bms_time ? new Date(snap.derived.bms_time) : null;
    const now = new Date(snap.ts * 1000);
    const row = (k, html) => `<div class="k">${k}:</div><div class="v">${html}</div>`;
    $("#clk").innerHTML = row("BMS clock", bms ? bms.toLocaleString() : "—") + row("Raspberry Pi", now.toLocaleString())
      + row("Offset", snap.derived.bms_clock_offset != null ? `${snap.derived.bms_clock_offset} s` : "—");
  },
  async toggle(cb) {
    const tag = cb.dataset.sw, want = cb.checked ? 1 : 0, f = F[tag];
    const cl = snap.charge_limit;
    if (tag === "BatChargeEN" && cl && cl.enabled) {
      cb.dataset.busy = "1";
      const ok = await modal({ title: `${want ? "Allow" : "Stop"} charging?`, okText: want ? "Allow charging" : "Stop charging", danger: !want,
        html: want ? `<p>The charge limit will charge until SOC reaches <b>${cl.stop_soc}%</b>, and restart at <b>${cl.start_soc}%</b>.</p>`
                   : "<p>Charging stays off until you turn Charge back on.</p>" });
      if (ok) {
        try { await this.putLimit({ ...cl, charge_on: !!want }); toast(want ? "Charging allowed (charge limit active)" : "Charging off", "ok"); }
        catch (e) { toast(e.message, "err"); cb.checked = !want; }
      } else cb.checked = !want;
      delete cb.dataset.busy;
      return;
    }
    cb.dataset.busy = "1";
    const extra = tag === "BatDisChargeEN" && !want ? '<div class="dangerbox">Turning discharge off cuts power to all loads.</div>' : "";
    const ok = await modal({ title: `${want ? "Enable" : "Disable"} ${f.name}?`, html: `<p>Write <b>${esc(f.enum[want] || want)}</b> to <span class="mono">${esc(tag)}</span>.</p>${extra}`, okText: want ? "Enable" : "Disable", danger: !want });
    if (ok) {
      try { await writeTag(tag, want); toast(`${f.name}: ${f.enum[want] || want} (verified)`, "ok"); }
      catch (e) { toast(e.message, "err"); cb.checked = !want; }
    } else cb.checked = !want;
    delete cb.dataset.busy;
  },
  async putLimit(body) {
    const r = await api("/api/charge-limit", { method: "PUT",
      body: JSON.stringify({ enabled: body.enabled, start_soc: body.start_soc, stop_soc: body.stop_soc, charge_on: body.charge_on }) });
    snap.charge_limit = r;
    delete $("#clStart").dataset.dirty; delete $("#clStop").dataset.dirty;
    this.update();
    return r;
  },
  limitInputs() {
    return { start: Math.round(Number($("#clStart").value)), stop: Math.round(Number($("#clStop").value)) };
  },
  async limitToggle() {
    const cb = $("#clEn"), cl = snap.charge_limit || {}, { start, stop } = this.limitInputs();
    cb.dataset.busy = "1";
    const on = cb.checked;
    const ok = await modal({ title: on ? "Enable charge limit?" : "Disable charge limit?", okText: on ? "Enable" : "Disable",
      html: on ? `<p>The Pi will switch charging <b>off at ${stop}%</b> and back <b>on at ${start}%</b> SOC, while Charge is on.</p>`
               : `<p>The Charge switch becomes manual again and is set back to <b>${cl.charge_on ? "ON" : "OFF"}</b>.</p>` });
    if (ok) {
      try { await this.putLimit({ enabled: on, start_soc: start, stop_soc: stop, charge_on: on ? !!(cl.enabled ? cl.charge_on : val("BatChargeEN")) : !!cl.charge_on }); toast(on ? "Charge limit enabled" : "Charge limit disabled", "ok"); }
      catch (e) { toast(e.message, "err"); cb.checked = !on; }
    } else cb.checked = !on;
    delete cb.dataset.busy;
  },
  async limitSave() {
    const cl = snap.charge_limit || {}, { start, stop } = this.limitInputs();
    try {
      await this.putLimit({ enabled: !!cl.enabled, start_soc: start, stop_soc: stop, charge_on: cl.enabled ? !!cl.charge_on : !!val("BatChargeEN") });
      toast(`Limits saved: start ${start}% / stop ${stop}%`, "ok");
    } catch (e) { toast(e.message, "err"); }
  },
  updateLimit(cl) {
    if (!cl) return;
    if (!$("#clEn").dataset.busy) $("#clEn").checked = !!cl.enabled;
    for (const [id, v] of [["#clStart", cl.start_soc], ["#clStop", cl.stop_soc]]) {
      const el = $(id);
      if (!el.dataset.dirty && document.activeElement !== el) el.value = v;
    }
    const soc = val("SOCStateOfcharge");
    let st;
    if (!cl.enabled) st = "Off — the Charge switch is manual";
    else if (!cl.charge_on) st = "Active — Charge switch is off, so charging stays off";
    else if (cl.phase === "charging") st = `<span class="on">Charging</span> until SOC reaches ${cl.stop_soc}%`;
    else st = `<span class="on">Holding</span> — charging resumes when SOC falls to ${cl.start_soc}%`;
    if (cl.last_error) st += ` <span class="status warning"><i></i>${esc(cl.last_error)}</span>`;
    $("#clStatus").innerHTML = st;
    $("#clMark").style.left = `${Math.max(0, Math.min(100, soc ?? 0))}%`;
    $("#clMarkTxt").textContent = soc != null ? `SOC ${soc}%` : "SOC —";
    $("#clBar").classList.toggle("off", !cl.enabled);
    this.drawBand();
  },
  drawBand() {
    const { start, stop } = this.limitInputs();
    const a = Math.max(0, Math.min(100, start)), b = Math.max(a, Math.min(100, stop));
    $("#clBand").style.left = `${a}%`; $("#clBand").style.width = `${b - a}%`;
    $("#clBand").title = `charge between ${a}% and ${b}%`;
  },
  async command(tag) {
    const f = F[tag];
    const ok = await modal({ title: f.name, html: `<div class="dangerbox">This sends <span class="mono">${esc(tag)}</span> to the BMS immediately.</div>`, okText: "Send command", danger: true, typed: tag });
    if (!ok) return;
    try { await writeTag(tag, 1, { command: true, confirm: tag }); toast(`${f.name} sent`, "ok"); } catch (e) { toast(e.message, "err"); }
  },
  async calibrate(tag) {
    const f = F[tag], inp = tag === "VoltageCalibration" ? $("#calV") : $("#calA");
    const v = Number(inp.value);
    if (!inp.value || Number.isNaN(v)) { toast("Enter the measured value first", "err"); return; }
    const ok = await modal({ title: f.name, html: `<p>Tell the BMS the actual value is <b>${v} ${esc(f.unit)}</b>.</p><div class="dangerbox">Wrong calibration makes SOC, protection and all readings wrong.</div>`, okText: "Calibrate", danger: true, typed: tag });
    if (!ok) return;
    try { await writeTag(tag, v, { command: true, confirm: tag }); toast(`${f.name} sent`, "ok"); } catch (e) { toast(e.message, "err"); }
  },
};

// ---------------------------------------------------------------- alarms
pages.alarms = {
  render(root) {
    root.innerHTML = `
      <h2>Protection &amp; alarm status</h2><div class="card"><div class="alarm-grid" id="aGrid"></div></div>
      <div class="grid2">
        <div><h2>Protection release timers</h2><div class="card"><div class="kv" id="aTimers"></div></div></div>
        <div><h2>Temperature sensors</h2><div class="card"><div class="kv" id="aSensors"></div></div></div>
      </div>
      <h2>Event log</h2>
      <div class="toolbar"><div class="seg" id="evSeg"><button data-k="" class="active">All</button><button data-k="alarm">Alarms</button><button data-k="write">Writes</button><button data-k="comms">Comms</button></div></div>
      <div class="card"><table><thead><tr><th>Time</th><th>Type</th><th>Event</th></tr></thead><tbody id="evBody"></tbody></table></div>`;
    this.kind = "";
    $$("#evSeg button").forEach((b) => (b.onclick = () => { $$("#evSeg button").forEach((x) => x.classList.toggle("active", x === b)); this.kind = b.dataset.k; this.loadEvents(); }));
    this.loadEvents();
    this.timer = setInterval(() => this.loadEvents(), 10000);
  },
  destroy() { clearInterval(this.timer); },
  async loadEvents() {
    try {
      const ev = await api(`/api/events?limit=200${this.kind ? `&kind=${this.kind}` : ""}`);
      const label = { alarm_on: ["critical", "Alarm"], alarm_off: ["good", "Cleared"], write: ["good", "Write"], write_error: ["critical", "Write failed"], comms: ["muted", "Comms"], auth: ["muted", "Login"], charge_limit: ["good", "Charge limit"] };
      $("#evBody").innerHTML = ev.map((e) => {
        const [cls, txt] = label[e.kind] || ["muted", e.kind];
        return `<tr><td class="mono">${new Date(e.ts * 1000).toLocaleString()}</td><td><span class="status ${cls}"><i></i>${txt}</span></td><td>${esc(e.message)}</td></tr>`;
      }).join("") || '<tr><td colspan="3" class="muted">No events yet</td></tr>';
    } catch (e) { /* ignore */ }
  },
  update() {
    const alarms = REG.fields.filter((f) => f.container === "Alarms");
    $("#aGrid").innerHTML = alarms.map((f) => {
      const on = val(f.tag);
      return `<div class="row"><span>${esc(f.name)}</span>${on ? '<span class="status critical"><i></i>FAULT</span>' : '<span class="status good"><i></i>Normal</span>'}</div>`;
    }).join("") + `<div class="row"><span>User alarm / alarm 2</span><span class="mono">0x${(val("UserAlarm") || 0).toString(16)} / 0x${(val("UserAlarm2") || 0).toString(16)}</span></div>`;
    const timers = REG.fields.filter((f) => f.group === "protection_timers");
    const row = (k, html) => `<div class="k">${k}:</div><div class="v">${html}</div>`;
    $("#aTimers").innerHTML = timers.map((f) => row(esc(f.name.replace(" Protection Release Time", "")), fmt(f.tag))).join("");
    const sens = REG.fields.filter((f) => f.container === "SensorFlags");
    $("#aSensors").innerHTML = sens.map((f) => row(esc(f.name.replace(" Missing", "")), val(f.tag) ? '<span class="status good"><i></i>Normal</span>' : '<span class="status warning"><i></i>Missing</span>')).join("");
  },
};

// ---------------------------------------------------------------- history
const RANGES = [["1h", 3600], ["6h", 21600], ["24h", 86400], ["7d", 604800], ["30d", 2592000]];
const TEMP_TAGS = [["TempMos", "MOS"], ["TempBat1", "T1"], ["TempBat2", "T2"], ["TempBat3", "T3"], ["TempBat4", "T4"], ["TempBat5", "T5"]];

pages.history = {
  range: 3600,
  plots: [],
  render(root) {
    root.innerHTML = `<div class="toolbar"><div class="seg" id="hSeg">${RANGES.map(([l, s]) => `<button data-s="${s}" class="${s === this.range ? "active" : ""}">${l}</button>`).join("")}</div>
      <span class="spacer"></span><span class="muted" id="hInfo"></span><a id="hCsv" href="#"><button>Export CSV</button></a></div>
      <div id="hCharts"></div>`;
    $$("#hSeg button").forEach((b) => (b.onclick = () => { this.range = +b.dataset.s; $$("#hSeg button").forEach((x) => x.classList.toggle("active", x === b)); this.load(); }));
    this.load();
    this.timer = setInterval(() => { if (this.range <= 86400) this.load(); }, 30000);
    this.onResize = () => this.plots.forEach((p) => p.setSize({ width: this.width(), height: p.height }));
    window.addEventListener("resize", this.onResize);
  },
  destroy() { clearInterval(this.timer); window.removeEventListener("resize", this.onResize); this.plots.forEach((p) => p.destroy()); this.plots = []; },
  width() { return Math.max(280, ($("#hCharts") || document.body).clientWidth - 14); },
  async load() {
    const end = Date.now() / 1000, start = end - this.range;
    $("#hCsv").href = `/api/history.csv?start=${Math.floor(start)}&end=${Math.ceil(end)}`;
    const metrics = ["BatVol", "BatCurrent", "BatWatt", "SOCStateOfcharge", "CellVdifMax", ...TEMP_TAGS.map((t) => t[0])];
    let res;
    try { res = await api(`/api/history?start=${start}&end=${end}&metrics=${metrics.join(",")}&cells=true`); }
    catch (e) { toast(e.message, "err"); return; }
    $("#hInfo").textContent = `${res.ts.length} points · ${res.table === "samples" ? "10 s samples" : "1 min averages"}`;
    this.plots.forEach((p) => p.destroy()); this.plots = [];
    const wrap = $("#hCharts"); wrap.innerHTML = "";
    if (!res.ts.length) { wrap.innerHTML = '<div class="chart"><div class="empty">No history yet for this range. Samples are stored every 10 s.</div></div>'; return; }
    const S = res.series;
    const mv = (a) => a.map((x) => (x == null ? null : Math.round(x * 1000)));
    this.chart(wrap, "Pack voltage", "V", res.ts, [["Voltage", S.BatVol, 2]]);
    this.chart(wrap, "Current (+ charge / − discharge)", "A", res.ts, [["Current", S.BatCurrent, 2]]);
    this.chart(wrap, "State of charge", "%", res.ts, [["SOC", S.SOCStateOfcharge, 0]], { range: [0, 100] });
    const temps = TEMP_TAGS.filter(([t]) => S[t] && S[t].some((x) => x != null)).map(([t, l]) => [l, S[t], 1]);
    if (temps.length) this.chart(wrap, "Temperatures", "°C", res.ts, temps);
    const cells = res.cells || [];
    if (cells.length && cells.length <= 8) this.chart(wrap, "Cell voltages", "V", res.ts, cells.map((c, i) => [`Cell ${i + 1}`, c, 3]));
    else if (cells.length) {   // >8 cells: fold to min / avg / max instead of inventing hues
      const at = (k) => cells.map((c) => c[k]).filter((x) => x != null);
      const mn = res.ts.map((_, k) => Math.min(...at(k))), mx = res.ts.map((_, k) => Math.max(...at(k)));
      const av = res.ts.map((_, k) => { const a = at(k); return a.reduce((s, x) => s + x, 0) / a.length; });
      this.chart(wrap, "Cell voltages (min / avg / max)", "V", res.ts, [["Max", mx, 3], ["Avg", av, 3], ["Min", mn, 3]]);
    }
    this.chart(wrap, "Cell voltage difference", "mV", res.ts, [["Δ cell", mv(S.CellVdifMax), 0]]);
  },
  chart(wrap, title, unit, ts, series, opts = {}) {
    const div = document.createElement("div");
    div.className = "chart";
    div.innerHTML = `<h3>${esc(title)} <span class="muted">(${esc(unit)})</span></h3>`;
    wrap.appendChild(div);
    const axis = { stroke: css("--text-secondary"), grid: { stroke: "#2a2d2f", width: 1 }, ticks: { stroke: "#2a2d2f", width: 1 }, font: "11px -apple-system, sans-serif" };
    const plot = new uPlot({
      width: this.width(), height: 220,
      legend: { show: true, live: true },
      cursor: { drag: { x: true, y: false }, points: { size: 8 } },
      scales: { x: { time: true }, y: { range: opts.range || ((u, mn, mx) => {
        if (mn == null || mx == null) return [0, 1];
        const pad = Math.max((mx - mn) * 0.1, Math.abs(mx) * 0.002, 10 ** -(series[0][2] || 0));
        return [mn - pad, mx + pad];
      }) } },
      axes: [axis, { ...axis, size: 60 }],
      series: [{ value: (u, v) => v == null ? "—" : new Date(v * 1000).toLocaleString() },
        ...series.map(([label, , dec], i) => ({ label, stroke: SERIES[i], width: 2, points: { show: false }, spanGaps: false,
          value: (u, v) => (v == null ? "—" : `${v.toFixed(dec)} ${unit}`) }))],
    }, [ts, ...series.map((s) => s[1])], div);
    this.plots.push(plot);
  },
  update() {},
};

// ---------------------------------------------------------------- info
pages.info = {
  render(root) {
    root.innerHTML = `
      <div class="grid2">
        <div><h2>Device</h2><div class="card"><div class="kv" id="iDev"></div></div></div>
        <div><h2>Communication</h2><div class="card"><div class="kv" id="iCom"></div></div></div>
      </div>
      <h2>Service log</h2>
      <div class="toolbar"><select id="lLevel" style="max-width:160px"><option value="">All (INFO+)</option><option value="WARNING">Warnings + errors</option><option value="ERROR">Errors only</option></select>
        <button id="lReload">Refresh</button><span class="spacer"></span><span class="muted" id="lInfo"></span></div>
      <div class="card" style="overflow-x:auto;max-height:340px;overflow-y:auto"><table><thead><tr><th>Time</th><th>Level</th><th>Source</th><th>Message</th></tr></thead><tbody id="lRows"><tr><td colspan="4" class="muted">Loading…</td></tr></tbody></table></div>
      <h2>All registers</h2>
      <div class="toolbar"><input type="text" id="iFilter" placeholder="Filter by name, tag or address…" style="max-width:340px">
        <select id="iArea" style="max-width:160px"><option value="">All areas</option><option>settings</option><option>live</option><option>info</option></select></div>
      <div class="card" style="overflow-x:auto"><table><thead><tr><th>Address</th><th>Tag</th><th>Name</th><th class="num">Value</th><th>Access</th></tr></thead><tbody id="iRegs"></tbody></table></div>`;
    const fs = REG.fields.filter((f) => f.area !== "commands");
    $("#iRegs").innerHTML = fs.map((f) => `<tr data-reg="${f.tag}" data-area="${f.area}" data-s="${esc((f.tag + " " + f.name + " 0x" + f.address.toString(16)).toLowerCase())}">
      <td class="mono">0x${f.address.toString(16).toUpperCase()}${f.bit != null ? `.${f.bit}` : f.offset % 2 ? " lo" : f.size === 1 ? " hi" : ""}</td>
      <td class="mono">${esc(f.tag)}</td><td>${esc(f.name)}</td><td class="num" data-v="${f.tag}"></td><td class="mono">${f.access}</td></tr>`).join("");
    const filt = () => {
      const q = $("#iFilter").value.toLowerCase(), a = $("#iArea").value;
      $$("#iRegs tr").forEach((tr) => (tr.hidden = (q && !tr.dataset.s.includes(q)) || (a && tr.dataset.area !== a)));
    };
    $("#iFilter").oninput = filt; $("#iArea").onchange = filt;
    $("#lLevel").onchange = $("#lReload").onclick = () => this.loadLogs();
    this.loadLogs();
  },
  async loadLogs() {
    try {
      const rows = await api(`/api/logs?limit=300${$("#lLevel").value ? `&level=${$("#lLevel").value}` : ""}`);
      const cls = { WARNING: "warning", ERROR: "critical", CRITICAL: "critical" };
      $("#lRows").innerHTML = rows.map((r) => `<tr><td class="mono" style="white-space:nowrap">${new Date(r.ts * 1000).toLocaleString()}</td>
        <td>${cls[r.level] ? `<span class="status ${cls[r.level]}"><i></i>${esc(r.level)}</span>` : esc(r.level)}</td>
        <td class="mono">${esc(r.logger || "")}</td><td style="white-space:pre-wrap">${esc(r.message)}</td></tr>`).join("")
        || '<tr><td colspan="4" class="muted">No log lines (the service log is stored only when history uses PostgreSQL)</td></tr>';
      $("#lInfo").textContent = `${rows.length} lines · stored in the database`;
    } catch (e) {
      $("#lRows").innerHTML = `<tr><td colspan="4" class="muted">${esc(e.message)}</td></tr>`;
    }
  },
  update() {
    const row = (k, html) => `<div class="k">${k}:</div><div class="v">${html}</div>`;
    const v = snap.values, c = snap.comms;
    $("#iDev").innerHTML = [
      row("Model", fmt("ManufacturerDeviceID")), row("Hardware", fmt("HardwareVersion")), row("Software", fmt("SoftwareVersion")),
      row("Total runtime", fmtDuration(v.ODDRunTime)), row("Power-on count", fmt("PWROnTimes")),
      row("Cells configured", fmt("CellCount")), row("Design capacity", fmt("CapBatCell")),
      row("Device address", fmt("DevAddr")), row("UART1 / UART2 / CAN protocol", `${v.UART1MPRTOLNbr ?? "—"} / ${v.UART2MPRTOLNbr ?? "—"} / ${v.CANMPRTOLNbr ?? "—"}`),
      row("Multiplex port", fmt("PortSwitch")),
    ].join("");
    const ago = (t) => (t ? `${Math.max(0, Math.round(snap.ts - t))} s ago` : "—");
    $("#iCom").innerHTML = [
      row("Link", c.ok ? '<span class="status good"><i></i>OK</span>' : `<span class="status critical"><i></i>${esc(c.error || "down")}</span>`),
      row("Port", esc(c.port)), row("Reads / writes", `${c.stats.reads} / ${c.stats.writes}`),
      row("Errors / retries", `${c.stats.errors} / ${c.stats.retries ?? 0}`),
      row("Last error", c.stats.last_error ? `${esc(c.stats.last_error)} <small>(${new Date(c.stats.last_error_ts * 1000).toLocaleTimeString()})</small>` : "—"),
      row("Live data", ago(c.area_ts.live)), row("Settings", ago(c.area_ts.settings)), row("Info", ago(c.area_ts.info)),
    ].join("");
    $$("[data-v]").forEach((td) => (td.innerHTML = fmt(td.dataset.v)));
  },
};

// ---------------------------------------------------------------- raw
pages.raw = {
  render(root) {
    root.innerHTML = `
      <div class="card">
        <p class="muted" style="margin-top:0">Read holding registers directly (function 0x03). JK-BMS addressing: the start address must be even, and word <i>k</i> of the answer is the data at address + 2k (byte offsets). Max ${100} words per read.</p>
        <div class="toolbar"><label>Address <input type="text" id="rAddr" value="0x1200" style="width:110px"></label>
          <label>Words <input type="number" id="rCnt" value="64" min="1" max="100" style="width:80px"></label>
          <button class="primary" id="rGo">Read</button>
          <span class="spacer"></span>
          ${Object.entries(REG.areas).filter(([, a]) => a.readable).map(([k, a]) => `<button data-a="${a.base}">${k} 0x${a.base.toString(16).toUpperCase()}</button>`).join("")}
        </div>
      </div>
      <div class="card" style="overflow-x:auto"><table class="hex"><thead><tr><th>Address</th><th>Words (hex)</th><th>ASCII</th></tr></thead><tbody id="rOut"><tr><td colspan="3" class="muted">—</td></tr></tbody></table></div>
      <h2>Fields in this range</h2>
      <div class="card" style="overflow-x:auto"><table><thead><tr><th>Address</th><th>Tag</th><th>Name</th><th class="num">Decoded</th></tr></thead><tbody id="rFields"></tbody></table></div>`;
    $("#rGo").onclick = () => this.read();
    $$("[data-a]", root).forEach((b) => (b.onclick = () => { $("#rAddr").value = "0x" + (+b.dataset.a).toString(16).toUpperCase(); this.read(); }));
  },
  async read() {
    const addr = parseInt($("#rAddr").value, $("#rAddr").value.trim().toLowerCase().startsWith("0x") ? 16 : 10);
    const cnt = Math.min(100, Math.max(1, +$("#rCnt").value || 1));
    try {
      const r = await api(`/api/raw?address=${addr}&count=${cnt}`);
      const w = r.words, rows = [];
      for (let i = 0; i < w.length; i += 8) {
        const chunk = w.slice(i, i + 8);
        const ascii = chunk.map((x) => x == null ? "••" : [x >> 8, x & 255].map((b) => (b >= 32 && b < 127 ? String.fromCharCode(b) : ".")).join("")).join("");
        rows.push(`<tr><td>0x${(addr + 2 * i).toString(16).toUpperCase()}</td><td>${chunk.map((x) => x == null ? '<span class="muted" title="Serial number / passcode: log in to show">••••</span>' : x.toString(16).toUpperCase().padStart(4, "0")).join(" ")}</td><td>${esc(ascii)}</td></tr>`);
      }
      if (r.masked && r.masked.length) rows.push('<tr><td colspan="3" class="muted">•••• = BMS serial number or passcode, hidden. Log in to show it.</td></tr>');
      $("#rOut").innerHTML = rows.join("");
      // decode the fields covered by this read
      const bytes = []; w.forEach((x) => bytes.push((x ?? 0) >> 8, (x ?? 0) & 255));
      const endAddr = addr + 2 * cnt;
      const fs = REG.fields.filter((f) => f.address >= addr && f.address < endAddr && f.area !== "commands");
      const dv = new DataView(new Uint8Array(bytes).buffer);
      $("#rFields").innerHTML = fs.map((f) => {
        const o = f.address - addr + (f.offset % 2);
        let raw = null;
        try {
          if (f.type === "BIT") { const c = f.size === 1 ? dv.getUint8(o) : f.size === 2 ? dv.getUint16(o) : dv.getUint32(o); raw = (c >> f.bit) & 1; }
          else if (f.type === "UINT8") raw = dv.getUint8(o); else if (f.type === "UINT16") raw = dv.getUint16(o);
          else if (f.type === "INT16") raw = dv.getInt16(o); else if (f.type === "UINT32") raw = dv.getUint32(o);
          else if (f.type === "INT32") raw = dv.getInt32(o); else if (f.type === "FLOAT") raw = dv.getFloat32(o);
          else if (f.type === "ASCII") raw = String.fromCharCode(...bytes.slice(o, o + f.size)).replace(/\0.*$/, "");
        } catch (_) { raw = null; }
        const value = typeof raw === "number" && f.type !== "BIT" && f.type !== "FLOAT" && f.scale !== 1 ? raw * f.scale : raw;
        return `<tr><td class="mono">0x${f.address.toString(16).toUpperCase()}</td><td class="mono">${esc(f.tag)}</td><td>${esc(f.name)}</td><td class="num">${fmt(f.tag, value)} <span class="muted">(${esc(raw)})</span></td></tr>`;
      }).join("") || '<tr><td colspan="4" class="muted">No mapped fields in this range</td></tr>';
    } catch (e) { toast(e.message, "err"); }
  },
  update() {},
};

// ================================================================ shell
function updateHeader() {
  const c = snap.comms, v = snap.values, d = snap.derived || {};
  $("#commsDot").className = `dot ${c.ok ? "ok" : "err"}`;
  $("#commsDot").title = c.ok ? "BMS link OK" : `BMS link down: ${c.error}`;
  if (v.ManufacturerDeviceID) $("#model").textContent = v.ManufacturerDeviceID;
  $("#runtime").textContent = `TIME: ${fmtDuration(v.RunTime)}`;
  $("#stateChip").textContent = d.state ? d.state.toUpperCase() : "";
  const n = (d.alarms || []).length;
  $("#alarmBadge").hidden = !n; $("#alarmBadge").textContent = n;
  const banner = $("#banner");
  if (c.linked === false) { banner.hidden = false; banner.textContent = `${c.error || "No data from the Raspberry Pi"} — showing last known values.`; }
  else if (!c.ok) { banner.hidden = false; banner.textContent = `No communication with the BMS: ${c.error || "connecting…"} — showing last known values.`; }
  else if (!wsOk) { banner.hidden = false; banner.textContent = "Connection to the server lost, reconnecting…"; }
  else banner.hidden = true;
}

function onSnapshot(s) {
  snap = s;
  if (!snap.values) return;
  updateHeader();
  if (current && current.update && Object.keys(snap.values).length) {
    try { current.update(); } catch (e) { console.error(e); }
  }
}

let wsOk = false, ws = null, wsDelay = 1000;
function connect() {
  ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onopen = () => { wsOk = true; wsDelay = 1000; };
  ws.onmessage = (e) => onSnapshot(JSON.parse(e.data));
  ws.onclose = () => {
    wsOk = false;
    if (snap) updateHeader(); else { const b = $("#banner"); b.hidden = false; b.textContent = "Connecting to the server…"; }
    setTimeout(connect, wsDelay); wsDelay = Math.min(wsDelay * 2, 15000);
  };
}

function route() {
  const name = (location.hash.replace(/^#\/?/, "") || "status").split("?")[0];
  const pg = pages[name] ? name : "status";
  if (current && current.destroy) current.destroy();
  hideTip();
  current = pages[pg];
  $$("#tabs a").forEach((a) => a.classList.toggle("active", a.dataset.page === pg));
  const root = $("#page");
  current.render(root);
  if (snap && snap.values && Object.keys(snap.values).length) current.update();
}

(async function init() {
  REG = await api("/api/registers");
  REG.fields.forEach((f) => (F[f.tag] = f));
  try { onSnapshot(await api("/api/snapshot")); } catch (_) { /* ws will deliver */ }
  await refreshAuth();
  $("#authBtn").onclick = authButton;
  document.addEventListener("click", (e) => { if (e.target.closest("[data-login]")) loginModal(); });
  window.addEventListener("hashchange", route);
  route();
  connect();
})();
