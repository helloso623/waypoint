// Screen tab: read-only view of the local Screenpipe recorder (see screen_activity.py).
// Shows where screen time went, answers "how long did I spend on X", previews/applies the
// hour-grid auto-fill (empty hours only), and lists the raw session log.

let SCREEN_RANGE = "1";          // days: "1" = the selected date only
let SCREEN_DATE = null;          // local YYYY-MM-DD; defaults to CURRENT_DATE
let SCREEN_LOG_FILTER = "";
let SCREEN_STYLES_INJECTED = false;

function scrEnsureStyles() {
  if (SCREEN_STYLES_INJECTED) return;
  SCREEN_STYLES_INJECTED = true;
  const el = document.createElement("style");
  el.id = "scr-styles";
  el.textContent = `
    .scr-wrap { display: grid; gap: 12px; min-width: 0; }
    .scr-controls { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
    .scr-controls input[type=date] { width: auto; }
    .scr-status { font-size: 12px; color: var(--ink-muted); }
    .scr-status.bad { color: #d9534f; }
    .scr-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; }
    .scr-stat { border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; min-width: 0; }
    .scr-stat b { display: block; font-size: 20px; line-height: 1.2; }
    .scr-stat span { font-size: 11px; color: var(--ink-muted); }
    .scr-cols { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 12px; }
    .scr-bars { display: grid; gap: 6px; }
    .scr-bar { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 2px 8px; font-size: 13px; }
    .scr-bar .name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .scr-bar .dur { color: var(--ink-muted); font-variant-numeric: tabular-nums; }
    .scr-bar .track { grid-column: 1 / -1; height: 6px; border-radius: 3px; background: color-mix(in srgb, var(--accent) 12%, transparent); overflow: hidden; }
    .scr-bar .fill { height: 100%; border-radius: 3px; background: var(--accent); }
    .scr-hours { display: grid; grid-template-columns: repeat(24, minmax(0, 1fr)); gap: 2px; align-items: end; height: 80px; }
    .scr-hours div { background: var(--accent); border-radius: 2px 2px 0 0; min-height: 1px; }
    .scr-hour-labels { display: grid; grid-template-columns: repeat(24, minmax(0, 1fr)); font-size: 9px; color: var(--ink-muted); text-align: center; }
    .scr-insights { margin: 0; padding-left: 18px; font-size: 13px; display: grid; gap: 4px; }
    .scr-ask { display: flex; flex-wrap: wrap; gap: 8px; }
    .scr-ask input { flex: 1 1 200px; min-width: 0; }
    .scr-table-wrap { overflow-x: auto; max-height: 480px; overflow-y: auto; }
    .scr-table { width: 100%; border-collapse: collapse; font-size: 12px; }
    .scr-table th, .scr-table td { text-align: left; padding: 4px 6px; border-bottom: 1px solid var(--border); vertical-align: top; }
    .scr-table td.t { white-space: nowrap; font-variant-numeric: tabular-nums; color: var(--ink-muted); }
    .scr-table td.title { max-width: 360px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .scr-cat { display: inline-block; padding: 1px 6px; border-radius: 8px; font-size: 11px; color: #fff; }
    .scr-rules { width: 100%; min-height: 110px; font-family: ui-monospace, monospace; font-size: 12px; }
    .scr-muted { color: var(--ink-muted); font-size: 12px; }
    @media (max-width: 600px) { .scr-hours { height: 56px; } .scr-hour-labels span:nth-child(odd) { visibility: hidden; } }
  `;
  document.head.appendChild(el);
}

async function scrFetch(path, opts) {
  // Like api(), but returns {error} instead of throwing, so one failing panel never blanks the tab.
  try {
    const res = await fetch(path, opts);
    let body = null;
    try { body = await res.json(); } catch (_) { body = { error: `HTTP ${res.status}` }; }
    if (!res.ok) return { error: (body && body.error) || `HTTP ${res.status}`, ...body };
    return body;
  } catch (err) {
    return { error: String(err && err.message || err) };
  }
}

function scrDur(seconds) {
  const s = Math.max(0, Math.round(seconds || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  if (h) return `${h}h ${String(m).padStart(2, "0")}m`;
  if (m) return `${m}m`;
  return `${s}s`;
}

function scrCategory(key) {
  const cats = (CONFIG && CONFIG.categories) || [];
  const found = cats.find(c => c.key === key);
  if (found) return found;
  return { key, label: key === "unclassified" ? "Unclassified" : (key || "—"), color: "#888" };
}

function scrCatChip(key) {
  if (!key) return `<span class="scr-muted">—</span>`;
  const c = scrCategory(key);
  return `<span class="scr-cat" style="background:${escapeHtml(c.color)}">${escapeHtml(c.label)}</span>`;
}

function scrRange() {
  const end = SCREEN_DATE || CURRENT_DATE || localYmd();
  const days = Math.max(1, parseInt(SCREEN_RANGE, 10) || 1);
  const d = new Date(end + "T12:00:00");
  d.setDate(d.getDate() - (days - 1));
  return { start: localYmd(d), end };
}

function scrBars(items, colorFor) {
  if (!items || !items.length) return `<p class="scr-muted">Nothing recorded.</p>`;
  const max = Math.max(...items.map(i => i.seconds), 1);
  return `<div class="scr-bars">${items.map(i => {
    const color = colorFor ? colorFor(i.name) : null;
    const label = colorFor ? scrCategory(i.name).label : i.name;
    return `<div class="scr-bar" title="${escapeHtml(i.name)}">
      <span class="name">${escapeHtml(label)}</span><span class="dur">${escapeHtml(i.duration || scrDur(i.seconds))}</span>
      <div class="track"><div class="fill" style="width:${(100 * i.seconds / max).toFixed(1)}%;${color ? `background:${escapeHtml(color)}` : ""}"></div></div>
    </div>`;
  }).join("")}</div>`;
}

function scrHourChart(byHour) {
  const max = Math.max(...byHour.map(h => h.seconds), 1);
  const bars = byHour.map(h =>
    `<div style="height:${Math.max(1, 100 * h.seconds / max).toFixed(1)}%" title="${h.hour}:00 — ${scrDur(h.seconds)}"></div>`).join("");
  const labels = byHour.map(h => `<span>${h.hour}</span>`).join("");
  return `<div class="scr-hours">${bars}</div><div class="scr-hour-labels">${labels}</div>`;
}

async function renderScreen() {
  scrEnsureStyles();
  if (!SCREEN_DATE) SCREEN_DATE = CURRENT_DATE || localYmd();
  const status = await scrFetch("/api/screen/status");
  const { start, end } = scrRange();

  const statusLine = status.error && !status.db_found
    ? `<p class="scr-status bad">${escapeHtml(status.error)}</p>`
    : `<p class="scr-status">Reading <code>${escapeHtml(status.db_path || "")}</code> locally (read-only, no network).
       ${status.last_capture ? `Last capture: ${escapeHtml(new Date(status.last_capture).toLocaleString())}.` : ""}
       ${status.enabled === false ? "<strong>Screen tracking is off in Waypoint.</strong>" : ""}</p>`;

  const controls = `
    <div class="scr-controls">
      <input type="date" id="scr-date" value="${escapeHtml(SCREEN_DATE)}">
      <select id="scr-range">
        ${[["1", "This day"], ["7", "Last 7 days"], ["30", "Last 30 days"], ["90", "Last 90 days"]]
          .map(([v, l]) => `<option value="${v}" ${SCREEN_RANGE === v ? "selected" : ""}>${l}</option>`).join("")}
      </select>
      <button type="button" class="secondary" id="scr-refresh">Refresh</button>
      <label class="scr-muted" style="display:flex;gap:6px;align-items:center;margin-left:auto;">
        <input type="checkbox" id="scr-enabled" ${status.enabled !== false ? "checked" : ""}> Use screen data in Waypoint
      </label>
    </div>`;

  if (!status.db_found || status.enabled === false) {
    return `<div class="scr-wrap"><div class="card">${controls}${statusLine}
      <p class="scr-muted">${status.db_found
        ? "Tick “Use screen data in Waypoint” to show your time log here, fill empty hours on Today, and let the Agent/Companion answer “how long did I spend on…” questions. While it is off, no screen data is read or sent to any AI."
        : "Screenpipe records which app and site is in front of you. Once its database exists, this tab shows your time log, fills empty hours on Today, and lets the Agent/Companion answer “how long did I spend on…” questions."}</p></div></div>`;
  }

  const [summary, log] = await Promise.all([
    scrFetch(`/api/screen/summary?start=${start}&end=${end}`),
    scrFetch(`/api/screen/log?start=${start}&end=${end}&min_seconds=5&limit=1500`),
  ]);

  const err = summary.error ? `<p class="scr-status bad">${escapeHtml(summary.error)}</p>` : "";
  const s = summary.error ? null : summary;
  const longest = s && s.longest_session;

  const cards = s ? `
    <div class="scr-cards">
      <div class="scr-stat"><b>${escapeHtml(s.total)}</b><span>active screen time</span></div>
      <div class="scr-stat"><b>${s.session_count}</b><span>sessions</span></div>
      <div class="scr-stat"><b>${s.switches_per_active_hour}</b><span>switches / active hour</span></div>
      <div class="scr-stat"><b>${s.focus_blocks}</b><span>focus blocks (25+ min)</span></div>
      <div class="scr-stat"><b>${longest ? escapeHtml(longest.duration) : "—"}</b>
        <span>longest: ${longest ? escapeHtml(longest.target) : "—"}</span></div>
    </div>` : "";

  const panels = s ? `
    <div class="scr-cols">
      <div class="card"><h3>Apps</h3>${scrBars(s.by_app)}</div>
      <div class="card"><h3>Sites &amp; windows</h3>${scrBars(s.by_target)}</div>
      <div class="card"><h3>Categories</h3>${scrBars(s.by_category, k => scrCategory(k).color)}
        <p class="scr-muted">Categories come from the rules below and match your Today hour categories.</p></div>
    </div>
    <div class="scr-cols">
      <div class="card"><h3>By hour of day</h3>${scrHourChart(s.by_hour)}</div>
      <div class="card"><h3>Where time goes</h3>
        ${s.insights.length ? `<ul class="scr-insights">${s.insights.map(i => `<li>${escapeHtml(i)}</li>`).join("")}</ul>` : `<p class="scr-muted">Nothing recorded in this range.</p>`}
      </div>
    </div>` : "";

  const ask = `
    <div class="card">
      <h3>How long did I spend on…</h3>
      <div class="scr-ask">
        <input type="text" id="scr-ask-q" placeholder="youtube, VS Code, homework_6, gradescope…">
        <button type="button" class="primary" id="scr-ask-go">Measure</button>
        <button type="button" class="secondary" id="scr-ask-agent" title="Ask the Agent in plain language; it can call the screen-time tools">Ask agent</button>
      </div>
      <div id="scr-ask-result" class="scr-muted" style="margin-top:8px;"></div>
    </div>`;

  const autofill = `
    <div class="card">
      <h3>Auto-fill the hour grid</h3>
      <p class="scr-muted">Suggests a category for each finished hour of <strong>${escapeHtml(SCREEN_DATE)}</strong>
        with 10+ classified minutes. Only <em>empty</em> hours are written — anything you set yourself is never overwritten.</p>
      <div class="scr-controls">
        <button type="button" class="secondary" id="scr-fill-preview">Preview</button>
        <button type="button" class="primary" id="scr-fill-apply">Fill empty hours</button>
      </div>
      <div id="scr-fill-result" style="margin-top:8px;"></div>
    </div>`;

  const rules = `
    <details class="card">
      <summary><strong>Category rules</strong> <span class="scr-muted">— regex on "app | domain | window title", first match wins; yours run before the defaults</span></summary>
      <textarea id="scr-rules" class="scr-rules" spellcheck="false">${escapeHtml(scrPrettyRules(status.rules))}</textarea>
      <div class="scr-controls" style="margin-top:6px;">
        <button type="button" class="primary" id="scr-rules-save">Save rules</button>
        <span class="scr-muted">Example: [{"match": "linkedin", "category": "work_with_people"}]. Category keys:
          ${((CONFIG && CONFIG.categories) || []).map(c => `<code>${escapeHtml(c.key)}</code>`).join(" ")}</span>
      </div>
      <details style="margin-top:6px;"><summary class="scr-muted">Default rules</summary>
        <pre class="scr-muted" style="white-space:pre-wrap;">${escapeHtml(JSON.stringify(status.default_rules || [], null, 1))}</pre></details>
    </details>`;

  return `<div class="scr-wrap">
    <div class="card">${controls}${statusLine}${err}</div>
    ${cards}${panels}${ask}${autofill}
    <div class="card"><h3>Activity log</h3>
      <div class="scr-controls" style="margin-bottom:6px;">
        <input type="search" id="scr-log-filter" placeholder="Filter log…" value="${escapeHtml(SCREEN_LOG_FILTER)}" style="flex:1 1 200px;min-width:0;">
        <span class="scr-muted" id="scr-log-count"></span>
      </div>
      <div class="scr-table-wrap" id="scr-log">${scrLogTable(log)}</div>
    </div>
    ${rules}
  </div>`;
}

function scrPrettyRules(raw) {
  try { return JSON.stringify(JSON.parse(raw || "[]"), null, 2); } catch (_) { return raw || "[]"; }
}

let SCREEN_LOG_CACHE = null;

function scrLogTable(log) {
  if (log) SCREEN_LOG_CACHE = log;
  log = SCREEN_LOG_CACHE;
  if (!log) return "";
  if (log.error) return `<p class="scr-status bad">${escapeHtml(log.error)}</p>`;
  const needle = SCREEN_LOG_FILTER.trim().toLowerCase();
  const rows = (log.sessions || []).filter(s => !needle ||
    [s.app, s.target, s.title, s.domain, s.category].some(v => String(v || "").toLowerCase().includes(needle)));
  setTimeout(() => {
    const c = document.getElementById("scr-log-count");
    if (c) c.textContent = `${rows.length} of ${log.count} sessions${log.truncated ? " (most recent shown)" : ""}`;
  }, 0);
  if (!rows.length) return `<p class="scr-muted">No sessions.</p>`;
  const multiDay = (log.start_date !== log.end_date);
  const fmt = iso => {
    const d = new Date(iso);
    const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    return multiDay ? `${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${t}` : t;
  };
  return `<table class="scr-table"><thead><tr><th>Start</th><th>Length</th><th>App</th><th>Site / window</th><th>Category</th></tr></thead>
    <tbody>${rows.slice().reverse().map(s => `<tr>
      <td class="t">${escapeHtml(fmt(s.start))}</td>
      <td class="t">${escapeHtml(s.duration)}</td>
      <td>${escapeHtml(s.app)}</td>
      <td class="title" title="${escapeHtml(s.title || s.target)}">${escapeHtml(s.domain ? `${s.domain} — ${s.title || ""}` : (s.title || s.target))}</td>
      <td>${scrCatChip(s.category)}</td>
    </tr>`).join("")}</tbody></table>`;
}

function scrFillTable(res) {
  if (res.error) return `<p class="scr-status bad">${escapeHtml(res.error)}</p>`;
  if (!res.hours.length) return `<p class="scr-muted">No screen activity recorded on ${escapeHtml(res.date)}.</p>`;
  const head = res.applied
    ? `<p><strong>Filled ${res.filled} hour(s).</strong> Open Today to see them.</p>`
    : `<p class="scr-muted">${res.filled} hour(s) would be filled.</p>`;
  return head + `<div class="scr-table-wrap"><table class="scr-table"><thead><tr><th>Hour</th><th>Active</th><th>Suggested</th><th>Action</th><th>Top activity</th></tr></thead><tbody>
    ${res.hours.map(h => `<tr>
      <td class="t">${String(h.hour).padStart(2, "0")}:00</td>
      <td class="t">${scrDur(h.active_seconds)}</td>
      <td>${scrCatChip(h.category)}</td>
      <td>${h.action === "fill" ? (res.applied ? "filled" : "<strong>fill</strong>") : `<span class="scr-muted">${escapeHtml(h.reason || "skip")}</span>`}</td>
      <td class="title">${escapeHtml((h.note || "").replace(/^\[screen\]\s*/, ""))}</td>
    </tr>`).join("")}</tbody></table></div>`;
}

function wireScreen() {
  const rerender = () => (typeof render === "function" ? render() : null);
  const byId = id => document.getElementById(id);

  const date = byId("scr-date");
  if (date) date.onchange = () => { SCREEN_DATE = date.value || localYmd(); rerender(); };
  const range = byId("scr-range");
  if (range) range.onchange = () => { SCREEN_RANGE = range.value; rerender(); };
  const refresh = byId("scr-refresh");
  if (refresh) refresh.onclick = rerender;

  const enabled = byId("scr-enabled");
  if (enabled) enabled.onchange = async () => {
    await scrFetch("/api/screen/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: enabled.checked }),
    });
    rerender();
  };

  const filter = byId("scr-log-filter");
  if (filter) {
    let timer = null;
    filter.oninput = () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        SCREEN_LOG_FILTER = filter.value;
        const box = byId("scr-log");
        if (box) box.innerHTML = scrLogTable();
      }, 150);
    };
  }

  const askQ = byId("scr-ask-q"), askOut = byId("scr-ask-result");
  const measure = async () => {
    const q = (askQ.value || "").trim();
    if (!q) return;
    const { start, end } = scrRange();
    askOut.textContent = "Measuring…";
    const res = await scrFetch(`/api/screen/time-spent?q=${encodeURIComponent(q)}&start=${start}&end=${end}`);
    if (res.error) { askOut.innerHTML = `<span class="scr-status bad">${escapeHtml(res.error)}</span>`; return; }
    const days = res.per_day.length > 1
      ? `<div>${res.per_day.map(d => `${escapeHtml(d.date)}: ${escapeHtml(d.duration)}`).join(" · ")}</div>` : "";
    const titles = res.top_titles.length
      ? `<div>Mostly: ${res.top_titles.slice(0, 5).map(t => `${escapeHtml(t.name)} (${escapeHtml(t.duration)})`).join(", ")}</div>` : "";
    askOut.innerHTML = `<div><strong>${escapeHtml(res.total)}</strong> on “${escapeHtml(res.query)}” between
      ${escapeHtml(res.start_date)} and ${escapeHtml(res.end_date)} across ${res.sessions} session(s).</div>${days}${titles}`;
  };
  if (askQ) askQ.onkeydown = e => { if (e.key === "Enter") measure(); };
  const askGo = byId("scr-ask-go");
  if (askGo) askGo.onclick = measure;
  const askAgent = byId("scr-ask-agent");
  if (askAgent) askAgent.onclick = () => {
    const q = (askQ.value || "").trim() || "Where am I losing time this week?";
    const text = /\?$|how|where|what|when/i.test(q) ? q : `How long did I spend on ${q} this week?`;
    askAgentAbout(text);  // core.js: switches to Agent and pre-fills the input (you still press Send)
  };

  const fillOut = byId("scr-fill-result");
  const runFill = async apply => {
    fillOut.innerHTML = `<p class="scr-muted">${apply ? "Filling" : "Checking"}…</p>`;
    const res = await scrFetch("/api/screen/autofill", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ date: SCREEN_DATE, apply }),
    });
    fillOut.innerHTML = scrFillTable(res);
  };
  const prev = byId("scr-fill-preview");
  if (prev) prev.onclick = () => runFill(false);
  const apply = byId("scr-fill-apply");
  if (apply) apply.onclick = () => runFill(true);

  const save = byId("scr-rules-save");
  if (save) save.onclick = async () => {
    let rules;
    try { rules = JSON.parse(byId("scr-rules").value || "[]"); }
    catch (e) { showToast("Rules must be valid JSON: " + e.message, "error"); return; }
    const res = await scrFetch("/api/screen/settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rules }),
    });
    if (res.error) { showToast(res.error, "error"); return; }
    showToast("Screen rules saved", "success");
    rerender();
  };
}
