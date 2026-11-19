// The customer's banking app.
//
// In real life, the authentication and unfreeze prompts would arrive as secure mobile push notifications
// (FCM or APNs), and tapping one would open a full-screen approval in the app. In this demo the backend sends
// them over a WebSocket (/ws/app) and this page draws the push banner and the full-screen approval itself.
// The page never shows more than the last four digits of the card.

const $ = (id) => document.getElementById(id);
const customer = new URLSearchParams(location.search).get("customer") || "cust_001";

let current = null; // the request open in the full-screen approval
let lastCardStatus = null;
let notifications = [];
let bankPhone = "";
const seenRequests = new Set();

// Shown if the backend has no FRAUD_TEAM_NUMBER. 020 7946 0xxx is reserved by Ofcom for fiction.
const FALLBACK_BANK_PHONE = "020 7946 0018";

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const shortTime = (iso) => new Date(iso).toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" });

// ------------------------------------------------------------------ clock

function tickClock() {
  const now = new Date();
  $("clock").textContent = now.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }).replace(/\s?[AP]M/i, "");
  const h = now.getHours();
  $("daypart").textContent = h < 12 ? "morning" : h < 18 ? "afternoon" : "evening";
  updateCountdown();
}
setInterval(tickClock, 1000);

// ------------------------------------------------------------------ state

async function loadState() {
  const res = await fetch(`/api/app/state?customer=${encodeURIComponent(customer)}`);
  const s = await res.json();
  $("first-name").textContent = s.customer.first_name;
  $("avatar").textContent = s.customer.first_name[0];
  $("signature").textContent = s.customer.first_name;
  bankPhone = s.bank_phone || FALLBACK_BANK_PHONE;
  $("bank-phone").textContent = bankPhone;
  renderCard(s.card);
  renderTransactions(s.transactions);
  notifications = s.notifications || [];
  renderNotifications();

  // Recover a pending request after a reload or a dropped socket: show its push banner again.
  const pending = s.pending_requests[0];
  if (pending && !seenRequests.has(pending.id)) showPush(pending);
  if (current && !s.pending_requests.some((r) => r.id === current.id) && !$("done")) closeApproval();
}

const STATUS_TEXT = { active: "Active", frozen: "Frozen", cancelled: "Cancelled" };

function renderCard(card) {
  $("last4").textContent = card.last4;
  $("overlay-last4").textContent = card.last4;
  const chip = $("card-chip");
  chip.textContent = STATUS_TEXT[card.status] || card.status;
  $("card").className = `card card-front ${card.status}`;
  $("overlay-text").textContent = card.status === "cancelled" ? "Cancelled · Replacement on its way" : "Frozen for your security";
  if (lastCardStatus && lastCardStatus !== card.status) {
    chip.classList.remove("pop");
    void chip.offsetWidth; // restart the animation
    chip.classList.add("pop");
    if (lastCardStatus === "frozen" && card.status === "active") toast("Card unfrozen. You can retry your purchase now.");
    if (card.status === "cancelled") toast("Your card has been cancelled. A replacement is on its way.");
  }
  lastCardStatus = card.status;
}

function renderTransactions(txns) {
  $("txns").innerHTML = txns
    .map((t) => {
      const flag = !t.needs_review ? "" : t.status === "declined"
        ? `<div class="t-flag">Declined, needs review</div>` : `<div class="t-flag">Flagged, needs review</div>`;
      return `<li class="${t.needs_review ? "flagged" : ""}">
        <span class="merchant-icon">${esc(t.display_merchant[0])}</span>
        <span><div class="t-name">${esc(t.display_merchant)}</div><div class="t-sub">${esc(shortTime(t.occurred_at))} · ${t.channel === "online" ? "Online" : "In person"}</div>${flag}</span>
        <span class="t-amount ${t.status}">${esc(t.amount_display)}</span></li>`;
    })
    .join("");
}

// ------------------------------------------------------------------ recent notifications

const NOTE_STATUS = { pending: "Pending", approved: "Approved", denied: "Denied", expired: "Expired" };

function noteTitle(r) {
  return r.kind === "authenticate" ? "Confirm it's you on a call" : `Unfreeze card ending ${$("last4").textContent}`;
}

function renderNotifications() {
  if (!notifications.length) {
    $("notifications").innerHTML = `<li class="empty">No notifications yet</li>`;
    return;
  }
  $("notifications").innerHTML = notifications
    .map((r) => {
      const icon = r.kind === "authenticate" ? SHIELD_ICON : LOCK_ICON;
      const when = r.status === "pending" ? `${shortTime(r.created_at)} · Tap to respond` : shortTime(r.responded_at || r.created_at);
      return `<li class="note ${r.status}" data-id="${esc(r.id)}" ${r.status === "pending" ? 'role="button" tabindex="0"' : ""}>
        <span class="note-icon">${icon}</span>
        <span><div class="t-name">${esc(noteTitle(r))}</div><div class="t-sub">${esc(when)}</div></span>
        <span class="note-status ${r.status}">${NOTE_STATUS[r.status] || esc(r.status)}</span></li>`;
    })
    .join("");
  $("notifications").querySelectorAll("li.note.pending").forEach((li) => {
    li.onclick = () => openApproval(notifications.find((r) => r.id === li.dataset.id));
  });
}

// ------------------------------------------------------------------ push banner and full-screen approval

const SHIELD_ICON = `<svg viewBox="0 0 24 24" width="22" height="22"><path d="M12 2 4 5v6c0 5 3.4 9.4 8 11 4.6-1.6 8-6 8-11V5l-8-3Z" fill="currentColor"/></svg>`;
const LOCK_ICON = `<svg viewBox="0 0 24 24" width="22" height="22"><rect x="5" y="11" width="14" height="10" rx="2" fill="currentColor"/><path d="M8 11V8a4 4 0 0 1 7.5-2" fill="none" stroke="currentColor" stroke-width="2.2"/></svg>`;

// The push notification banner. Tapping it opens the full-screen approval.
function showPush(req) {
  seenRequests.add(req.id);
  $("notification").dataset.id = req.id;
  $("notif-text").textContent =
    req.kind === "authenticate"
      ? "Are you on a call with Demo Bank? Tap to confirm."
      : `Approve unfreezing card ending ${$("last4").textContent}?`;
  $("notification").classList.add("show");
  clearTimeout(showPush.timer);
  showPush.timer = setTimeout(() => $("notification").classList.remove("show"), 10000);
}

function openApproval(req) {
  if (!req || req.status !== "pending") return;
  current = req;
  $("notification").classList.remove("show");
  const last4 = $("last4").textContent;
  let body;
  if (req.kind === "authenticate") {
    body = `
      <div class="ap-icon">${SHIELD_ICON.replace(/22/g, "34")}</div>
      <h2 id="approval-title">Are you on a call with us?</h2>
      <p>Demo Bank is calling you about recent activity on your card ending ${esc(last4)}. Confirm it's you so we can go through it with you.</p>
      <div class="ap-note">Only approve if you're on a call with us right now. We'll never ask you for your PIN, full card number or any codes.</div>
      <div class="countdown" id="countdown"></div>
      <div class="actions">
        <button class="btn btn-primary" data-approve="true">Yes, it's me</button>
        <button class="btn btn-secondary" data-approve="false">No, I'm not on a call</button>
      </div>`;
  } else {
    const items = (req.confirmed_purchases || [])
      .map((p) => `<li><span>${esc(p.display_merchant)}</span><strong>${esc(p.amount_display)}</strong></li>`)
      .join("");
    body = `
      <div class="ap-icon">${LOCK_ICON.replace(/22/g, "34")}</div>
      <h2 id="approval-title">Unfreeze card ending ${esc(last4)}?</h2>
      <p>You told us these purchases were yours:</p>
      <ul class="confirmed">${items}</ul>
      <div class="countdown" id="countdown"></div>
      <div class="actions">
        <button class="btn btn-primary" data-approve="true">Approve unfreeze</button>
        <button class="btn btn-secondary" data-approve="false">Keep my card frozen</button>
      </div>`;
  }
  $("approval-content").innerHTML = `
    <div class="ap-header">
      <span class="logo"><svg viewBox="0 0 32 32" width="24" height="24"><path d="M16 2 4 8v2h24V8L16 2Z" fill="currentColor"/><path d="M7 12h3v10H7zm7.5 0h3v10h-3zM22 12h3v10h-3z" fill="currentColor" opacity=".75"/><path d="M4 24h24v3H4z" fill="currentColor"/></svg><strong>Demo Bank</strong></span>
      <button class="ap-later" id="later">Not now</button>
    </div>
    <div class="ap-body">${body}</div>`;
  $("approval-content").querySelectorAll("[data-approve]").forEach((b) => (b.onclick = () => answer(b.dataset.approve === "true")));
  $("later").onclick = closeApproval; // the request stays pending in Recent notifications
  $("approval").classList.add("show");
  updateCountdown();
}

function closeApproval() {
  $("approval").classList.remove("show");
  current = null;
}

function updateCountdown() {
  const el = document.getElementById("countdown");
  if (!el || !current) return;
  const secs = Math.max(0, Math.round((new Date(current.expires_at) - Date.now()) / 1000));
  el.textContent = `Expires in ${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}`;
}

async function answer(approve) {
  const req = current;
  $("approval-content").querySelectorAll("[data-approve]").forEach((b) => (b.disabled = true));
  const res = await fetch(`/api/app/requests/${req.id}/respond`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ approve }),
  });
  if (!res.ok) {
    closeApproval();
    toast("This request has expired.");
    loadState().catch(console.error);
    return;
  }
  if (req.kind === "authenticate" && !approve) {
    // Anyone can call claiming to be the bank. Send people to a number they already trust.
    $("approval-content").querySelector(".ap-body").innerHTML = `
      <div class="ap-icon warn">${SHIELD_ICON.replace(/22/g, "34")}</div>
      <h2>Thanks for letting us know</h2>
      <div class="warning">If someone claiming to be us called you, hang up and call the number on the back of your card (${esc(bankPhone)}).</div>
      <div class="actions"><button class="btn btn-secondary" id="done">Done</button></div>`;
    $("done").onclick = closeApproval;
    current = null;
    loadState().catch(console.error);
    return;
  }
  closeApproval();
  if (req.kind === "authenticate") toast("Thanks, you're confirmed. You can carry on with your call.");
  loadState().catch(console.error);
}

function toast(message) {
  const el = $("toast");
  el.textContent = message;
  el.classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => el.classList.remove("show"), 4500);
}

$("notification").onclick = () => openApproval(notifications.find((r) => r.id === $("notification").dataset.id) || current);

// ------------------------------------------------------------------ card flip

function flipCard() {
  $("card-flip").classList.toggle("flipped");
}
$("card-flip").onclick = flipCard;
$("card-flip").onkeydown = (e) => (e.key === "Enter" || e.key === " ") && (e.preventDefault(), flipCard());

// ------------------------------------------------------------------ live updates

function connect() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/app?customer=${encodeURIComponent(customer)}`);
  let ping;
  ws.onopen = () => {
    ping = setInterval(() => ws.readyState === 1 && ws.send("ping"), 20000);
    loadState().catch(console.error);
  };
  ws.onmessage = (msg) => {
    const m = JSON.parse(msg.data);
    if (m.type === "app_request_created") {
      notifications = [m.request, ...notifications.filter((r) => r.id !== m.request.id)];
      showPush(m.request);
    } else if (m.type === "app_request_updated" && current && m.request.id === current.id && m.request.status !== "pending") {
      // Answered elsewhere or expired: dismiss.
      if (m.request.status === "expired") toast("The request expired.");
      if (!$("done")) closeApproval();
    }
    loadState().catch(console.error); // card_updated and state_changed both just refresh
  };
  ws.onclose = () => {
    clearInterval(ping);
    setTimeout(connect, 1500);
  };
}

tickClock();
loadState().catch(console.error);
connect();
