// Fraud operations dashboard. Loads state once, then follows /ws/dashboard.
// Never shows a full phone number: the backend only sends a masked one.

const $ = (id) => document.getElementById(id);
let state = null;

// Amounts use the viewer's local currency, worked out from the browser's locale (en-GB -> GBP).
// Only currencies the backend knows; anything else falls back to US dollars.
const LOCALE = navigator.language || "en-US";
const EURO = "AT BE CY DE EE ES FI FR GR HR IE IT LT LU LV MT NL PT SI SK".split(" ");
const REGION_CURRENCY = { US: "USD", GB: "GBP", CA: "CAD", AU: "AUD", NZ: "NZD", ...Object.fromEntries(EURO.map((r) => [r, "EUR"])) };
function localCurrency() {
  try {
    return REGION_CURRENCY[new Intl.Locale(LOCALE).maximize().region] || "USD";
  } catch {
    return "USD";
  }
}
const CURRENCY = localCurrency();
const formatAmount = (minor) => new Intl.NumberFormat(LOCALE, { style: "currency", currency: CURRENCY }).format(minor / 100);

// LiveKit Agent Console, joined to the room the agent is already waiting in (the same link as
// `lk token create --join --open console`). It signs you in with your LiveKit Cloud login, so no token is needed.
// roomName is the room's *name*. Don't add agentName: that makes the console dispatch a second agent.
function agentConsoleUrl(c, roomName, identity) {
  const q = new URLSearchParams({ autoStart: "true", identity, roomName });
  return `https://cloud.livekit.io/projects/${encodeURIComponent(c.project_id)}/agents/console/?${q}`;
}

// ------------------------------------------------------------------ helpers

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const label = (s) => String(s ?? "").replaceAll("_", " ");
const chip = (status) => `<span class="chip ${esc(status)}">${esc(label(status))}</span>`;
const time = (iso) => (iso ? new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "—");

async function api(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.reason || data.detail || res.statusText);
  return data;
}

function toast(message, kind = "error") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  $("toasts").appendChild(el);
  setTimeout(() => el.remove(), 5000);
}

// ------------------------------------------------------------------ scenario builder

function ago(minutes) {
  if (minutes < 60) return `${minutes} min ago`;
  const h = Math.floor(minutes / 60), m = minutes % 60;
  return m ? `${h} hr ${m} min ago` : `${h} hr ago`;
}

// One row per purchase in the single demo scenario. Tick "Flag as fraudulent" for the ones the fraud
// system should decline; the rest are recorded as ordinary purchases that went through.
function renderRows(purchases) {
  $("rows").innerHTML = "";
  for (const p of purchases) {
    const row = document.createElement("div");
    row.className = "row";
    row.dataset.descriptor = p.descriptor;
    row.dataset.minutes = p.minutes_ago;
    row.dataset.amount = p.amount_minor;
    row.innerHTML = `
      <input class="flag-box" type="checkbox" title="Flag as fraudulent" aria-label="Flag ${esc(p.display_merchant)} as fraudulent">
      <div><div class="merchant-name">${esc(p.display_merchant)}</div><div class="when">${esc(ago(p.minutes_ago))}</div></div>
      <span class="amount">${esc(formatAmount(p.amount_minor))}</span>`;
    const box = row.querySelector(".flag-box");
    box.checked = p.flagged;
    row.classList.toggle("flagged", p.flagged);
    box.onchange = () => row.classList.toggle("flagged", box.checked);
    // Clicking anywhere on the row toggles the flag.
    row.onclick = (e) => {
      if (e.target === box || box.disabled) return;
      box.checked = !box.checked;
      box.onchange();
    };
    $("rows").appendChild(row);
  }
}

function readRows() {
  return [...document.querySelectorAll("#rows .row")].map((row) => ({
    descriptor: row.dataset.descriptor,
    amount_minor: parseInt(row.dataset.amount, 10),
    currency: CURRENCY,
    minutes_ago: parseInt(row.dataset.minutes, 10),
    flagged: row.querySelector(".flag-box").checked,
  }));
}

// ------------------------------------------------------------------ rendering

function renderCard(card) {
  $("card-last4").textContent = card.last4;
  const el = $("card-status");
  el.className = `chip chip-xl ${card.status}`;
  el.textContent = card.status;
  $("card-replacement").classList.toggle("hidden", !card.replacement_ordered);
}

function renderAlert(alert) {
  $("call-now").disabled = !alert;
  if (!alert) {
    $("alert-status").className = "chip";
    $("alert-status").textContent = "none";
    $("alert-id").textContent = "";
    $("resolution").textContent = "";
    $("txns").innerHTML = `<tr><td colspan="4" class="muted">No alert yet. Flag a purchase and press Freeze.</td></tr>`;
    return;
  }
  $("alert-status").className = `chip ${alert.status}`;
  $("alert-status").textContent = label(alert.status);
  $("alert-id").textContent = alert.id;
  $("txns").innerHTML = alert.transactions
    .map((t) => {
      const a = t.answer;
      const answer = !a
        ? `<span class="answer-pending">Pending</span>`
        : a.recognised
          ? `<span class="answer-yes">Recognised</span> <span class="muted">(${esc(a.via)})</span>`
          : `<span class="answer-no">Not recognised</span> <span class="muted">(${esc(a.via)})</span>`;
      const disputed = alert.disputes.some((d) => d.transaction_id === t.id) ? ` <span class="chip denied">disputed</span>` : "";
      return `<tr>
        <td>${esc(t.display_merchant)}<div class="desc">${esc(t.descriptor)} · ${esc(label(t.channel))} · ${esc(t.city)}</div></td>
        <td class="mono">${esc(t.amount_display)}</td>
        <td>${chip(t.status)}${disputed}</td>
        <td>${answer}</td></tr>`;
    })
    .join("");
  $("resolution").textContent = alert.resolution || "";
}

function renderRequests(requests) {
  if (!requests.length) {
    $("requests").innerHTML = "None";
    $("requests").classList.add("muted");
    return;
  }
  $("requests").classList.remove("muted");
  $("requests").innerHTML = requests
    .map(
      (r) => `<div class="req">
        <span><strong>${r.kind === "authenticate" ? "Authenticate" : "Unfreeze"}</strong> <span class="mono muted">${esc(r.id)}</span></span>
        <span>${r.status === "pending" ? `<span class="countdown" data-expires="${esc(r.expires_at)}"></span> ` : ""}${chip(r.status)}</span>
      </div>`
    )
    .join("");
  tickCountdowns();
}

// Live call status (from LiveKit webhooks and the agent). The Outcome column says how the call ended.
const STATUS_TEXT = {
  dispatched: "Agent dispatched",
  starting: "Starting",
  agent_joined: "Agent joined",
  waiting_for_customer: "Waiting for customer",
  dialling: "Dialling",
  ringing: "Ringing",
  answered: "Answered",
  customer_joined: "Customer joined",
  screening: "Checking for voicemail",
  talking: "Talking",
  leaving_voicemail: "Leaving voicemail",
  customer_left: "Customer left",
  ended: "Ended",
};
const statusChip = (status) =>
  `<span class="call-status ${status === "ended" || status === "customer_left" ? "done" : "live"}">${esc(STATUS_TEXT[status] || label(status))}</span>`;

function renderAttempts(attempts, compliance, dispatching) {
  $("attempts-used").textContent = `${attempts.length} attempt${attempts.length === 1 ? "" : "s"}`;
  const project = state?.agent_console?.project_id || "p_";
  // The room ID links to the session in LiveKit Cloud (transcript, traces, logs).
  const sessionLink = (sid) =>
    `<a class="session-link" href="https://cloud.livekit.io/projects/${encodeURIComponent(project)}/sessions/${encodeURIComponent(sid)}" target="_blank" rel="noopener" title="Open this session in LiveKit Cloud">${esc(sid)}</a>`;
  const room = (name, sid) => `${esc(name)}${sid ? `<div class="desc">${sessionLink(sid)}</div>` : ""}`;
  const rows = attempts.map(
    (a) => `<tr><td class="mono">${a.attempt_no}</td><td class="mono">${room(a.room_name, a.room_sid)}</td>
      <td class="mono">${time(a.started_at)}</td><td>${statusChip(a.status)}</td>
      <td>${a.outcome === "in_progress" ? `<span class="muted">—</span>` : chip(a.outcome)}</td></tr>`
  );
  if (dispatching) {
    // Dispatched, but the agent hasn't asked the compliance gate yet, so there's no attempt row.
    rows.push(`<tr><td class="mono muted">–</td><td class="mono">${room(dispatching.room_name, dispatching.room_sid)}</td>
      <td class="mono">${time(dispatching.dispatched_at)}</td><td>${statusChip("dispatched")}</td><td><span class="muted">—</span></td></tr>`);
  }
  $("attempts").innerHTML = rows.length ? rows.join("") : `<tr><td colspan="5" class="muted">No calls yet</td></tr>`;
}

function renderCompliance(customer, c) {
  $("t-customer").textContent = customer.first_name;
  $("t-customer-id").textContent = customer.id;
  $("t-phone").textContent = customer.phone_masked;
  $("c-optout").innerHTML = customer.opted_out ? `<span class="bad">Yes</span>` : "No";
  $("clear-optout").classList.toggle("hidden", !customer.opted_out);
  const open = c.in_calling_window;
  $("c-window").innerHTML =
    `<span class="kv-value">${esc(c.calling_window)} · now ${esc(c.customer_local_time)}` +
    (open ? `<span class="ok">open</span>` : `<span class="bad">closed</span>`) +
    `</span>`;
}

function renderSettings(s) {
  $("s-call-mode").value = s.call_mode;
}

const ALARMS = new Set(["guardrail_triggered", "call_refused", "call_not_placed", "unfreeze_refused", "resolve_fraud_refused",
  "details_refused", "dispatch_failed", "authenticate_denied", "unfreeze_denied", "customer_opted_out", "transfer_failed"]);

function describe(e) {
  const d = e.data || {};
  switch (e.type) {
    case "alert_raised": return `${d.flagged} purchase(s) flagged, ${d.declined} declined (${d.total})`;
    case "card_frozen": return `Card ending ${d.card_last4} frozen`;
    case "agent_dispatched": return `Agent dispatched to ${d.room}${d.room_sid ? ` (room ID ${d.room_sid})` : ""}, attempt ${d.attempt_no}, ${label(d.trigger)}${d.call_mode === "web" ? ", web testing" : ""}`;
    case "call_refused": return `Compliance gate refused the call: ${label(d.reason)}`;
    case "call_not_placed": return `Agent did not dial: ${label(d.reason)}`;
    case "call_attempt_started": return `Attempt ${d.attempt_no} started in ${d.room}${d.room_sid ? ` (room ID ${d.room_sid})` : ""}`;
    case "call_attempt_ended": return `Attempt ${d.attempt_no} ended: ${label(d.outcome)}`;
    case "amd_result": return `Answering machine detection: ${d.category}`;
    case "app_request_sent": return `${d.kind === "authenticate" ? "Authentication" : "Unfreeze"} push sent to the banking app`;
    case "app_request_expired": return `${d.kind} request expired`;
    case "authenticate_approved": return "Customer confirmed it's them in the app";
    case "authenticate_denied": return "Customer said they're not on a call";
    case "unfreeze_approved": return "Customer approved the unfreeze in the app";
    case "unfreeze_denied": return "Customer chose to keep the card frozen";
    case "details_refused": return `Backend refused purchase details: ${label(d.reason)}`;
    case "transaction_answered": return `${d.transaction_id}: ${d.recognised ? "recognised" : "not recognised"} (${d.via})`;
    case "unfreeze_refused": return `Backend refused the unfreeze: ${label(d.reason)}`;
    case "card_unfrozen": return "Card unfrozen by the backend after app approval";
    case "card_cancelled": return `Card cancelled, replacement ordered, ${d.disputes_opened} dispute(s) opened`;
    case "guardrail_triggered": return `Guardrail blocked a reply: ${label(d.rule)}`;
    case "customer_opted_out": return "Customer opted out: no more calls";
    case "transfer_started": return `Warm transfer started: ${d.summary || ""}`;
    case "call_status": return `Attempt ${d.attempt_no}: ${STATUS_TEXT[d.status] || label(d.status)}`;
    case "livekit_participant_left": return `Customer left ${d.room}`;
    case "livekit_room_finished": return `Room ${d.room} closed`;
    case "settings_changed": return Object.entries(d).map(([k, v]) => `${label(k)} = ${v}`).join(", ");
    case "demo_reset": return "Demo reset to seed data";
    default: return Object.entries(d).map(([k, v]) => `${label(k)}: ${v}`).join(" · ");
  }
}

function eventItem(e) {
  const li = document.createElement("li");
  li.className = `${e.source}${ALARMS.has(e.type) ? " alarm" : ""}`;
  li.innerHTML = `<div class="ev-top"><span class="ev-type">${esc(e.type)}</span>
    <span><span class="src src-${esc(e.source)}">${esc(e.source)}</span> <span class="ev-time">${time(e.created_at)}</span></span></div>
    <div class="ev-desc">${esc(describe(e))}</div>`;
  return li;
}

function renderEvents(events) {
  const list = $("events");
  list.innerHTML = "";
  events.forEach((e) => list.appendChild(eventItem(e)));
}

function render(s) {
  state = s;
  renderCard(s.card);
  renderAlert(s.alert);
  renderRequests(s.app_requests);
  renderAttempts(s.attempts, s.compliance, s.dispatching);
  renderCompliance(s.customer, s.compliance);
  renderSettings(s.settings);
  renderConsoleButton(s);
  renderFreezeButton(s);
}

// The call that's in progress (in web mode, the agent is waiting in its room).
function liveAttempt(s) {
  return (s.alert && s.attempts.find((a) => a.outcome === "in_progress")) || null;
}

function renderConsoleButton(s) {
  const btn = $("launch-console");
  const web = s.settings.call_mode === "web";
  const live = liveAttempt(s);
  btn.disabled = !(web && live);
  btn.title = !web
    ? "Set 'Reach the customer by' to Web (agent console) first"
    : btn.disabled
      ? "Available once the agent is waiting in a room: press Freeze or Call now"
      : `Open the Agent Console in ${live.room_name}${live.room_sid ? ` (room ID ${live.room_sid})` : ""}`;
}

function tickCountdowns() {
  document.querySelectorAll(".countdown[data-expires]").forEach((el) => {
    const secs = Math.max(0, Math.round((new Date(el.dataset.expires) - Date.now()) / 1000));
    el.textContent = `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}`;
  });
}
setInterval(tickCountdowns, 1000);

// ------------------------------------------------------------------ live updates

async function loadState(firstLoad = false) {
  const s = await api("GET", "/api/dashboard/state");
  if (firstLoad) {
    renderRows(s.demo_purchases);
    renderEvents(s.events);
  }
  render(s);
}

let refreshTimer = null;
function scheduleRefresh() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => loadState().catch(console.error), 80);
}

function connect() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/dashboard`);
  let ping;
  ws.onopen = () => {
    $("conn").className = "conn hidden"; // connected: nothing to show
    ping = setInterval(() => ws.readyState === 1 && ws.send("ping"), 20000);
    // Catch up on anything missed while disconnected.
    api("GET", "/api/dashboard/state").then((s) => { render(s); renderEvents(s.events); }).catch(console.error);
  };
  ws.onmessage = (msg) => {
    const m = JSON.parse(msg.data);
    if (m.type === "event") {
      $("events").prepend(eventItem(m.event));
      if (m.event.type === "demo_reset") renderEvents([m.event]);
      if (m.event.type === "call_refused" || m.event.type === "guardrail_triggered") toast(describe(m.event));
    }
    scheduleRefresh();
  };
  ws.onclose = () => {
    clearInterval(ping);
    $("conn").textContent = "Lost connection to the backend, reconnecting…";
    $("conn").className = "conn bad";
    setTimeout(connect, 1500);
  };
}

// ------------------------------------------------------------------ controls

// Freeze works once per demo: it's disabled while there's an alert, until Reset demo.
function renderFreezeButton(s) {
  const frozen = !!s.alert;
  $("run").disabled = frozen;
  $("run").title = frozen ? "Already frozen. Reset the demo to run it again." : "";
  document.querySelectorAll("#rows .flag-box").forEach((b) => (b.disabled = frozen));
  $("rows").classList.toggle("locked", frozen);
}

$("run").onclick = async () => {
  const transactions = readRows();
  if (!transactions.some((t) => t.flagged)) return toast("Flag at least one purchase as fraudulent.", "info");
  try {
    const r = await api("POST", "/api/scenarios/run", {
      customer_id: state?.customer.id || "cust_001",
      transactions,
      auto_call: $("auto-call").checked,
    });
    if (r.refusal_reason) toast(`Call not placed: ${label(r.refusal_reason)}`);
    else if (r.dispatched && state?.settings.call_mode === "web") toast("Agent dispatched. Press Launch agent console to join the call.", "info");
  } catch (err) {
    toast(err.message);
  }
};
$("call-now").onclick = async () => {
  if (!state?.alert) return;
  try {
    await api("POST", `/api/alerts/${state.alert.id}/call-now`);
    toast("Agent dispatched", "info");
  } catch (err) {
    // The refusal is toasted from the event log; this catches anything else.
    if (!/attempt_limit|opted_out|calling_window|alert_|in_progress|pending/.test(err.message)) toast(err.message);
  }
};
$("reset").onclick = async () => {
  if (!confirm("Reset the demo to seed data?")) return;
  // The seed purchase history is recreated in the viewer's currency.
  await api("POST", "/api/reset", { currency: CURRENCY }).catch((e) => toast(e.message));
};
$("launch-app").onclick = () => {
  const id = state?.customer.id || "cust_001";
  // A phone-sized window; the app draws its own phone frame.
  window.open(`/app?customer=${encodeURIComponent(id)}`, "customer-app", "popup,width=460,height=920");
};
$("clear-optout").onclick = () => api("POST", `/api/customers/${state.customer.id}/clear-opt-out`).catch((e) => toast(e.message));

const patch = (body) => api("PATCH", "/api/settings", body).catch((e) => toast(e.message));
$("s-call-mode").onchange = (e) => patch({ call_mode: e.target.value });
$("launch-console").onclick = () => {
  const live = state && liveAttempt(state);
  if (!live) return toast("No call in progress. Press Freeze (or Call now) first.", "info");
  window.open(agentConsoleUrl(state.agent_console, live.room_name, `customer-${state.alert.id}`), "_blank");
};

loadState(true).catch((e) => toast(e.message));
connect();
