"use strict";

const $ = id => document.getElementById(id);
const POLL_MS = 3000;

const TOOLS = {
  lookup_contact: "Look up contacts", place_call: "Make calls", send_sms: "Send texts", music_control: "Control music",
  navigate: "Start directions", show_map: "Show places on a map", open_url: "Open websites",
};
const DONE = {
  lookup_contact: "Looked up a contact", place_call: "Call", send_sms: "Text", music_control: "Music",
  navigate: "Directions", show_map: "Map", open_url: "Website",
};
const OUTCOMES = {
  ok: "Done", phone_error: "Cancelled or failed", offline: "Phone was offline", not_allowed: "Not allowed",
  rate_limited: "Too many requests", unknown: "Unknown: may have happened", no_answer: "Phone didn't answer",
  no_conversation: "No conversation open", no_code: "No phone in the conversation", unknown_code: "Unknown conversation",
  unsupported: "App doesn't support it", abandoned: "Assistant gave up waiting",
};

let state = null;       // the latest phones and pairing codes
let editing = null;     // the phone in the edit dialog, or null when adding one
let pairing = null;     // the code in the pairing dialog
let calls = [];
let timer = 0;

function el(tag, className, text) {
  const e = document.createElement(tag);
  if (className) e.className = className;
  if (text !== undefined) e.textContent = text;
  return e;
}

async function api(method, path, body) {
  let response;
  try {
    response = await fetch("api/" + path, {
      method, headers: { "X-Device-Tools": "admin" }, body: body && JSON.stringify(body), signal: AbortSignal.timeout(15000),
    });
  } catch {
    throw Object.assign(new Error("Can't reach the server. Please try again."), { offline: true });
  }
  const data = await response.json().catch(() => ({ error: "The server had a problem. Please try again." }));
  if (response.status === 401) showSignIn();
  if (!response.ok) throw new Error(data.error);
  return data;
}

/** Runs what a button does: one at a time, with any problem shown in the same form. */
async function act(button, box, work) {
  const error = box.querySelector(".error");
  error.textContent = "";
  button.disabled = true;
  try { await work(); } catch (e) { error.textContent = e.message; } finally { button.disabled = false; }
}

function ago(s) {
  if (s === null) return "Never connected";
  if (s < 90) return "Last seen a minute ago";
  if (s < 5400) return `Last seen ${Math.round(s / 60)} minutes ago`;
  if (s < 172800) return `Last seen ${Math.max(2, Math.round(s / 3600))} hours ago`;
  return `Last seen ${Math.round(s / 86400)} days ago`;
}

function minutes(s) {
  return s < 60 ? "less than a minute" : s < 90 ? "1 minute" : `${Math.round(s / 60)} minutes`;
}

function allowed(tools) {
  if (tools.length === state.tools.length) return "May do everything";
  if (!tools.length) return "May do nothing";
  const list = state.tools.filter(t => tools.includes(t)).map(t => (TOOLS[t] || t).toLowerCase());
  return "May " + (list.length > 1 ? list.slice(0, -1).join(", ") + " and " : "") + list.at(-1);
}

function device(p) {
  return [p.model || "Model not reported (older app)", p.app_version && `app ${p.app_version}`].filter(Boolean).join(" · ");
}

// Signing in

const PROBLEMS = {
  not_admin: "You're signed in, but your account isn't allowed to manage phones. Ask an admin to add you to the group.",
  expired: "That sign-in took too long or was started in another window. Please try again.",
  refused: "The sign-in was refused. Please try again.",
  unreachable: "Can't reach the sign-in service right now. Please try again later.",
  setup: "Single sign-on isn't set up correctly. The server's log says what's wrong.",
};

async function showSignIn() {
  clearTimeout(timer);
  for (const d of document.querySelectorAll("dialog[open]")) d.close();
  $("app").hidden = true;
  $("sign-in").hidden = false;
  let session;
  try { session = await api("GET", "session"); } catch (e) { $("problem").textContent = e.message; return; }
  if (session.signed_in) return showApp(session.name);
  const { sso, password } = session;
  $("sso").hidden = !sso?.ready;
  if (sso) $("sso").textContent = `Sign in with ${sso.name}`;
  $("sso-setup").hidden = !sso || sso.ready;
  $("sign-in-form").hidden = password !== "set";
  $("no-password").hidden = password !== "unset" || !!sso;
  (sso?.ready ? $("sso") : $("password")).focus();
}

function showApp(name) {
  $("problem").textContent = "";
  $("who").textContent = name || "";
  $("sign-in").hidden = true;
  $("app").hidden = false;
  route();
  refresh();
}

$("sign-in-form").onsubmit = e => {
  e.preventDefault();
  act(e.submitter, e.target, async () => {
    await api("POST", "session", { password: $("password").value });
    $("password").value = "";
    showApp();
  });
};

$("sign-out").onclick = async () => {
  try { await api("DELETE", "session"); showSignIn(); } catch { $("offline").hidden = false; }
};

// Phones

async function refresh() {
  clearTimeout(timer);
  try {
    state = await api("GET", "state");
    $("offline").hidden = true;
    drawPhones();
    checkPairing();
  } catch (e) {
    if ($("app").hidden) return;  // signed out
    $("offline").hidden = !e.offline;
  }
  clearTimeout(timer);
  if (!$("app").hidden && !document.hidden) timer = setTimeout(refresh, POLL_MS);
}
document.onvisibilitychange = () => { if (!document.hidden && !$("app").hidden) refresh(); };

let drawn = "";
function drawPhones() {
  const rows = state.phones.map(p => ({ ...p, seen: p.online ? "Online" : ago(p.seen_s_ago), may: allowed(p.tools), device: device(p) }));
  const waiting = state.pairings.map(p => ({ id: p.id, name: p.name, left: `Code works for ${minutes(p.expires_in_s)} more` }));
  // Redraw only on a change, so buttons keep the keyboard focus.
  const now = JSON.stringify([rows.map(({ seen_s_ago, ...r }) => r), waiting]);
  if (now === drawn) return;
  drawn = now;
  const focused = document.activeElement?.dataset?.key;

  $("phone-list").replaceChildren(...(rows.length ? rows.map(p => row(p.name, [
    el("p", "status" + (p.online ? " online" : ""), p.seen), el("p", "detail", p.device), el("p", "detail", p.may),
  ], "Edit", `Edit ${p.name}`, "edit" + p.id, () => openEdit(state.phones.find(x => x.id === p.id))))
    : [el("p", "empty", "No phones yet. Choose “Add phone” to pair the first one.")]));
  $("waiting").hidden = !waiting.length;
  $("pairing-list").replaceChildren(...waiting.map(p => row(p.name, [el("p", "detail", p.left)],
    "Cancel code", `Cancel the code for ${p.name}`, "cancel" + p.id,
    async () => { try { await api("DELETE", "pairings/" + p.id); } catch { /* used or expired: the list shows it */ } refresh(); })));
  if (focused) document.querySelector(`[data-key="${focused}"]`)?.focus();

  const select = $("activity-phone"), chosen = select.value;
  select.replaceChildren(new Option("All phones", ""), ...state.phones.map(p => new Option(p.name, p.id)));
  select.value = state.phones.some(p => p.id === chosen) ? chosen : "";
}

function row(title, details, button, label, key, onclick) {
  const r = el("div", "row"), text = el("div"), b = el("button", "", button);
  text.append(el("p", "title", title), ...details);
  b.setAttribute("aria-label", label);
  b.dataset.key = key;
  b.onclick = onclick;
  r.append(text, b);
  return r;
}

function openEdit(phone) {
  editing = phone;
  $("edit-title").textContent = phone ? `Edit ${phone.name}` : "Add a phone";
  $("edit-device").textContent = phone ? device(phone) : "";
  $("name").value = phone ? phone.name : "";
  $("save").textContent = phone ? "Save" : "Get pairing code";
  $("remove").hidden = !phone;
  $("edit").querySelector(".error").textContent = "";
  $("tool-list").replaceChildren(...state.tools.map(t => {
    const label = el("label", "tool"), box = el("input");
    box.type = "checkbox";
    box.value = t;
    box.checked = !phone || phone.tools.includes(t);
    label.append(box, TOOLS[t] || t);
    return label;
  }));
  $("edit").showModal();
}
$("add").onclick = () => state && openEdit(null);

$("edit").querySelector("form").onsubmit = e => {
  e.preventDefault();
  act($("save"), e.target, async () => {
    const body = { name: $("name").value, tools: [...$("tool-list").querySelectorAll(":checked")].map(b => b.value) };
    if (editing) await api("PUT", "phones/" + editing.id, body);
    else openPairing(body.name.trim(), await api("POST", "pairings", body));
    $("edit").close();
    refresh();
  });
};

$("remove").onclick = askToRemove;
function askToRemove() {
  $("confirm-title").textContent = `Remove ${editing.name}?`;
  $("confirm").querySelector(".error").textContent = "";
  $("confirm").showModal();
}
$("wrong-phone").onclick = () => {
  editing = state.phones.find(p => p.id === pairing.phone);
  $("pair").close();
  if (editing) askToRemove();
};
$("confirm-remove").onclick = e => act(e.target, $("confirm"), async () => {
  await api("DELETE", "phones/" + editing.id);
  $("confirm").close();
  $("edit").close();
  refresh();
});

// Pairing

function openPairing(name, made) {
  pairing = { ...made, name, until: Date.now() + made.expires_in_s * 1000, before: new Set(state.phones.map(p => p.id)), phone: null };
  $("pair-title").textContent = `Pair ${name}`;
  $("qr").hidden = !made.qr;
  $("no-qr").hidden = !!made.qr;
  if (made.qr) $("qr").src = made.qr;
  $("server-row").hidden = !made.server;
  $("pair-server").textContent = made.server;
  $("pair-code").textContent = made.code;
  $("pair-left").textContent = `Works once, for ${minutes(made.expires_in_s)}.`;
  $("pair-result").textContent = "";
  $("pair").querySelector(".error").textContent = "";
  $("pair-check").hidden = true;
  $("pair-waiting").hidden = $("pair-cancel").hidden = false;
  $("pair").showModal();
}

function checkPairing() {
  if (!pairing) return;
  const waiting = state.pairings.find(p => p.id === pairing.id);
  if (waiting) {
    $("pair-left").textContent = `Works once, for ${minutes(waiting.expires_in_s)} more.`;
    return;
  }
  const phone = state.phones.find(p => p.id === pairing.phone)
    || state.phones.find(p => !pairing.before.has(p.id) && p.name === pairing.name);
  $("pair-waiting").hidden = $("pair-cancel").hidden = true;
  $("pair-result").textContent = !phone ? "This code can't be used any more. Add the phone again to get a new one."
    : phone.online ? `A ${phone.model || "phone"} is now paired and online as “${phone.name}”.` : `${phone.name} is paired. Waiting for it to connect…`;
  $("pair-check").hidden = !phone?.online;
  pairing.phone = phone?.id;
}

$("pair-cancel").onclick = e => act(e.target, $("pair"), async () => {
  await api("DELETE", "pairings/" + pairing.id);
  $("pair").close();
  refresh();
});
$("pair").onclose = () => { pairing = null; $("qr").removeAttribute("src"); $("pair-code").textContent = ""; };
for (const b of document.querySelectorAll("dialog .close")) b.onclick = () => b.closest("dialog").close();

// Activity

async function loadCalls(earlier) {
  const query = new URLSearchParams();
  if ($("activity-phone").value) query.set("phone", $("activity-phone").value);
  if (earlier && calls.length) query.set("before", calls.at(-1).at);
  try {
    const page = await api("GET", "activity?" + query);
    calls = earlier ? calls.concat(page.calls) : page.calls;
    $("more").hidden = !page.more;
    drawCalls();
  } catch (e) { if (!$("app").hidden) $("offline").hidden = false; }
}

function drawCalls() {
  const format = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  $("calls").replaceChildren(...calls.map(c => {
    const li = el("li"), what = el("span", "", DONE[c.tool] || c.tool), time = el("time", "", format.format(c.at * 1000));
    time.dateTime = new Date(c.at * 1000).toISOString();
    if (c.phone) what.append(" ", el("span", "phone", `on ${c.phone}`));
    li.append(time, what, el("span", "result " + (c.outcome === "ok" ? "ok" : "failed"), OUTCOMES[c.outcome] || c.outcome));
    return li;
  }));
  if (!calls.length) $("calls").append(el("li", "hint", "Nothing yet."));
}
$("activity-phone").onchange = () => loadCalls(false);
$("more").onclick = () => loadCalls(true);

function route() {
  const activity = location.hash === "#activity";
  $("activity").hidden = !activity;
  $("phones").hidden = activity;
  for (const a of document.querySelectorAll("nav a")) {
    if (a.hash === (activity ? "#activity" : "#phones")) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  if (activity) loadCalls(false);
}
window.onhashchange = () => { if (!$("app").hidden) route(); };

const problem = new URLSearchParams(location.search).get("problem");
if (problem) {
  $("problem").textContent = PROBLEMS[problem] || PROBLEMS.refused;
  history.replaceState(null, "", location.pathname);
}
showSignIn();
