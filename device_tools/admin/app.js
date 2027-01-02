"use strict";

const $ = id => document.getElementById(id);
const POLL_MS = 3000;

const TOOLS = {
  lookup_contact: "Look up contacts", place_call: "Make calls", send_sms: "Send texts", music_control: "Control music",
  navigate: "Start directions", show_map: "Show places on a map", open_url: "Open websites",
  open_app: "Open apps", set_alarm: "Set alarms", set_timer: "Start timers", set_volume: "Change the volume", flashlight: "Use the flashlight",
  calendar_events: "Read the calendar", add_calendar_event: "Add calendar events", read_notifications: "Read notifications", reply_to_notification: "Answer messages",
  read_screen: "Read the screen", control_screen: "Control apps (experimental)",
};
const DONE = {
  lookup_contact: "Looked up a contact", place_call: "Call", send_sms: "Text", music_control: "Music",
  navigate: "Directions", show_map: "Map", open_url: "Website",
  open_app: "Opened an app", set_alarm: "Alarm", set_timer: "Timer", set_volume: "Volume", flashlight: "Flashlight",
  calendar_events: "Read the calendar", add_calendar_event: "Calendar event", read_notifications: "Read notifications", reply_to_notification: "Reply", read_screen: "Read the screen", control_screen: "Controlled an app",
};
const OUTCOMES = {
  ok: "Done", phone_error: "Cancelled or failed", offline: "Phone was offline", not_allowed: "Not allowed",
  not_its_phone: "Not this assistant's phone", blocked: "Phone is blocked",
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

async function api(method, path, body, timeout = 15000) {
  let response;
  try {
    response = await fetch("api/" + path, {
      method, headers: { "X-Device-Tools": "admin" }, body: body && JSON.stringify(body), signal: AbortSignal.timeout(timeout),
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

/** Null while the server doesn't use certificates. */
function certificate({ certificate: c }) {
  if (!c) return null;
  if (c.days_left === null) return "No certificate yet";
  if (c.revoked) return "Certificate revoked at the CA";
  if (c.days_left < 0) return "Certificate expired";
  return `${c.in_use ? "Verified by its certificate" : "Has a certificate"} · ${c.days_left === 1 ? "1 day" : `${c.days_left} days`} left`;
}

/** What the CA lists this phone's certificate under. The serial number is known once the phone has used it. */
function certificateFacts({ certificate: c }) {
  return !Number.isInteger(c?.days_left) ? [] : [["CN", c.name], ["Serial", c.serial || "Known after its first use"]];
}

function facts(list, pairs) {
  list.replaceChildren(...pairs.map(([name, value]) => {
    const pair = el("div");
    pair.append(el("dt", "", name), el("dd", "", value));
    return pair;
  }));
}

// Signing in

const PROBLEMS = {
  not_member: "Your account isn't allowed to use this page. Ask an admin to add you to the group.",
  expired: "That sign-in took too long or was started in another window. Please try again.",
  refused: "The sign-in was refused. Please try again.",
  unreachable: "Can't reach the sign-in service right now. Please try again later.",
  setup: "Single sign-on isn't set up correctly. The server's log says what's wrong.",
};

const NOT_YET = {
  pending: ["Waiting for approval", "An admin needs to approve your account before you can add phones. This page opens by itself once they do."],
  blocked: ["No access", "An admin hasn't given your account access. If that's a mistake, please ask them."],
};

function show(id) {
  for (const part of ["sign-in", "not-yet", "app"]) $(part).hidden = part !== id;
}

/** Shows what this visitor may see: the sign-in form, a wait for approval, or the phones. */
async function showSignIn() {
  clearTimeout(timer);
  for (const d of document.querySelectorAll("dialog[open]")) d.close();
  state = null;
  calls = [];
  drawn = drawnPeople = drawnCa = drawnAssistants = "";
  let session;
  try { session = await api("GET", "session"); } catch (e) {
    if (!$("not-yet").hidden) { timer = setTimeout(showSignIn, POLL_MS); return; }  // keep waiting
    show("sign-in");
    $("problem").textContent = e.message;
    return;
  }
  if (session.signed_in && NOT_YET[session.role]) return showNotYet(session);
  if (session.signed_in) return showApp(session);
  show("sign-in");
  const { sso, password } = session;
  $("sso").hidden = !sso?.ready;
  if (sso) $("sso").textContent = `Sign in with ${sso.name}`;
  $("sso-setup").hidden = !sso || sso.ready;
  $("sign-in-form").hidden = password !== "set";
  $("no-password").hidden = password !== "unset";
  $("no-way-in").hidden = !!sso || session.console || password !== "off";
  $("use-console").hidden = !session.console;
  (sso?.ready ? $("sso") : $("password")).focus();
}

function showNotYet({ role, name }) {
  const [title, text] = NOT_YET[role];
  $("problem").textContent = "";
  // Only on a change, so screen readers don't repeat it.
  if ($("not-yet").hidden || $("not-yet-title").textContent !== title) {
    $("not-yet-title").textContent = title;
    $("not-yet-text").textContent = text;
    $("not-yet-who").textContent = `Signed in as ${name}`;
    show("not-yet");
  }
  if (!document.hidden) timer = setTimeout(showSignIn, POLL_MS);
}

function showApp({ name, role }) {
  $("problem").textContent = "";
  $("who").textContent = name || "";
  showRole(role);
  show("app");
  route();
  refresh();
}

let admin = false;
function showRole(role) {
  admin = role === "admin";
  $("people-link").hidden = $("assistants-link").hidden = $("ca-link").hidden = $("owner-row").hidden = !admin;
  $("phones-title").textContent = admin ? "Phones" : "Your phones";
}

$("sign-in-form").onsubmit = e => {
  e.preventDefault();
  act(e.submitter, e.target, async () => {
    await api("POST", "session", { password: $("password").value });
    $("password").value = "";
    await showSignIn();
  });
};

for (const b of document.querySelectorAll(".sign-out")) b.onclick = async () => {
  try { await api("DELETE", "session"); showSignIn(); } catch { $("offline").hidden = false; }
};

// Phones

async function refresh() {
  clearTimeout(timer);
  try {
    state = await api("GET", "state");
    $("offline").hidden = true;
    if (admin !== (state.role === "admin")) {  // an admin just changed this person's role
      showRole(state.role);
      route();
    }
    drawPhones();
    drawAssistants();
    drawPeople();
    drawCa();
    checkPairing();
  } catch (e) {
    if ($("app").hidden) return;  // signed out
    $("offline").hidden = !e.offline;
  }
  clearTimeout(timer);
  if (!$("app").hidden && !document.hidden) timer = setTimeout(refresh, POLL_MS);
}
document.onvisibilitychange = () => {
  if (document.hidden) return;
  if (!$("app").hidden) refresh();
  else if (!$("not-yet").hidden) showSignIn();
};

const person = id => state.people?.find(p => p.id === id);

/** For admins: who manages a phone besides them. */
function managedBy(owner) {
  return !admin ? null : owner === null ? "Managed by admins only" : `Managed by ${owner === state.me ? "you" : person(owner)?.name ?? "someone in the console"}`;
}

function usedBy(names) {
  if (names.length) return `Used by ${names.join(", ")}`;
  return state.shared_key ? null : "No assistant may use it yet" + (admin ? ". Choose one under Assistants" : ". Ask an admin");
}

function details(...lines) {
  return lines.filter(Boolean).map(l => el("p", "detail", l));
}

let drawn = "";
function drawPhones() {
  const rows = state.phones.map(p => ({ ...p, seen: p.blocked ? "Blocked, as its owner has no access" : p.online ? "Online" : ago(p.seen_s_ago), may: allowed(p.tools), cert: certificate(p), cn: admin && certificateFacts(p).map(f => f.join(" ")).join(" · "), device: device(p), by: managedBy(p.owner), used: usedBy(p.assistants) }));
  const waiting = state.pairings.map(p => ({ id: p.id, name: p.name, by: managedBy(p.owner), left: `Code works for ${minutes(p.expires_in_s)} more` }));
  // Redraw only on a change, so buttons keep the keyboard focus.
  const now = JSON.stringify([rows.map(({ seen_s_ago, ...r }) => r), waiting]);
  if (now === drawn) return;
  drawn = now;
  const focused = document.activeElement?.dataset?.key;

  $("phone-list").replaceChildren(...(rows.length ? rows.map(p => row(p.name, [
    el("p", "status" + (p.online ? " online" : ""), p.seen), ...details(p.device, p.by, p.used, p.may, p.cert, p.cn),
  ], ["Edit", `Edit ${p.name}`, "edit" + p.id, () => openEdit(state.phones.find(x => x.id === p.id))]))
    : [el("p", "empty", "No phones yet. Choose “Add phone” to pair the first one.")]));
  $("waiting").hidden = !waiting.length;
  $("pairing-list").replaceChildren(...waiting.map(p => row(p.name, details(p.by, p.left),
    ["Cancel code", `Cancel the code for ${p.name}`, "cancel" + p.id,
      async () => { try { await api("DELETE", "pairings/" + p.id); } catch { /* used or expired: the list shows it */ } refresh(); }])));
  refocus(focused);

  const select = $("activity-phone"), chosen = select.value;
  select.replaceChildren(new Option("All phones", ""), ...state.phones.map(p => new Option(p.name, p.id)));
  select.value = state.phones.some(p => p.id === chosen) ? chosen : "";
}

function refocus(key) {
  if (key) document.querySelector(`[data-key="${key}"]`)?.focus();
}

/** Each button is [text, full label, key for keeping the focus, what it does, class]. */
function row(title, details, ...buttons) {
  const r = el("div", "row"), text = el("div");
  text.append(el("p", "title", title), ...details);
  r.append(text, ...buttons.map(([name, label, key, onclick, className]) => {
    const b = el("button", className, name);
    b.setAttribute("aria-label", label);
    b.dataset.key = key;
    b.onclick = onclick;
    return b;
  }));
  return r;
}

function openEdit(phone) {
  editing = phone;
  $("edit-title").textContent = phone ? `Edit ${phone.name}` : "Add a phone";
  $("edit-device").textContent = phone ? device(phone) : "";
  $("name").value = phone ? phone.name : "";
  if (admin) {
    const owner = phone ? phone.owner : state.me;
    // The current owner stays in the list even if they have lost their access.
    const choices = state.people.filter(p => ["user", "admin"].includes(p.role) || p.id === owner);
    $("owner").replaceChildren(new Option("Admins only", ""), ...choices.map(p =>
      new Option((p.id === state.me ? `${p.name} (you)` : p.name) + (p.email ? ` – ${p.email}` : ""), p.id)));
    if (owner && !person(owner)) $("owner").append(new Option("Someone in the console", owner));
    $("owner").value = owner ?? "";
  }
  $("save").textContent = phone ? "Save" : "Get pairing code";
  $("remove").hidden = !phone;
  $("cert-row").hidden = !Number.isInteger(phone?.certificate?.days_left);
  $("cert").textContent = phone ? certificate(phone) : "";
  facts($("cert-facts"), phone ? certificateFacts(phone) : []);
  $("edit").querySelector(".error").textContent = "";
  $("tool-list").replaceChildren(...state.tools.map(t => {
    const label = el("label", "tool"), box = el("input");
    box.type = "checkbox";
    box.value = t;
    box.checked = !phone || phone.tools.includes(t);
    label.append(box, (TOOLS[t] || t) + (t === "control_screen" ? ": use at your own risk" : ""));
    return label;
  }));
  $("edit").showModal();
}
$("add").onclick = () => state && openEdit(null);

$("edit").querySelector("form").onsubmit = e => {
  e.preventDefault();
  act($("save"), e.target, async () => {
    const body = { name: $("name").value, tools: [...$("tool-list").querySelectorAll(":checked")].map(b => b.value) };
    if (admin) body.owner = $("owner").value || null;
    if (editing) await api("PUT", "phones/" + editing.id, body);
    else openPairing(body.name.trim(), await api("POST", "pairings", body));
    $("edit").close();
    refresh();
  });
};

$("reset-cert").onclick = e => act(e.target, $("edit"), async () => {
  await api("DELETE", `phones/${editing.id}/certificate`);
  $("cert").textContent = "Reset. The phone gets a new one when it connects.";
  facts($("cert-facts"), []);
  $("name").focus();
  refresh();
});

$("remove").onclick = askToRemove;
function askToRemove() {
  $("confirm-title").textContent = `Remove ${editing.name}?`;
  $("confirm").querySelector(".error").textContent = "";
  const cert = editing.certificate?.revoked ? [] : certificateFacts(editing);
  $("confirm-cert").hidden = !admin || !cert.length;
  facts($("confirm-cert-facts"), cert);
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

// Assistants

let drawnAssistants = "";
let assistant = null;  // the one in the dialog, or null when adding one

function drawAssistants() {
  if (!admin) return;
  const name = Object.fromEntries(state.phones.map(p => [p.id, p.name]));
  const rows = state.assistants.map(a => ({ id: a.id, name: a.name,
    phones: a.phones.length ? "May use " + a.phones.map(p => name[p]).join(", ") : "May not use any phone",
    used: a.used_s_ago === null ? "Key not used yet" : ago(a.used_s_ago).replace("Last seen", "Last connected") }));
  const now = JSON.stringify([rows, state.shared_key]);
  if (now === drawnAssistants) return;
  drawnAssistants = now;
  const focused = document.activeElement?.dataset?.key;
  $("shared-key").hidden = !state.shared_key;
  $("assistant-list").replaceChildren(...(rows.length ? rows.map(a => row(a.name, details(a.phones, a.used),
    ["Edit", `Edit ${a.name}`, "assistant" + a.id, () => openAssistant(state.assistants.find(x => x.id === a.id))]))
    : [el("p", "empty", "No assistants yet. Choose “Add assistant” to make the first key.")]));
  refocus(focused);
}

function openAssistant(a) {
  assistant = a;
  $("assistant-title").textContent = a ? `Edit ${a.name}` : "Add an assistant";
  $("assistant-name").value = a ? a.name : "";
  $("save-assistant").textContent = a ? "Save" : "Get key";
  $("remove-assistant").hidden = $("new-key-row").hidden = !a;
  $("assistant").querySelector(".error").textContent = "";
  $("assistant-phones").replaceChildren(...(state.phones.length ? state.phones.map(p => {
    const label = el("label", "tool"), box = el("input");
    box.type = "checkbox";
    box.value = p.id;
    box.checked = !!a && a.phones.includes(p.id);
    label.append(box, p.name);
    return label;
  }) : [el("p", "hint", "No phones yet. You can choose them later.")]));
  $("assistant").showModal();
}
$("add-assistant").onclick = () => state && openAssistant(null);

$("assistant").querySelector("form").onsubmit = e => {
  e.preventDefault();
  act($("save-assistant"), e.target, async () => {
    const body = { name: $("assistant-name").value, phones: [...$("assistant-phones").querySelectorAll(":checked")].map(b => b.value) };
    if (assistant) await api("PUT", "assistants/" + assistant.id, body);
    else showKey(body.name.trim(), (await api("POST", "assistants", body)).key);
    $("assistant").close();
    refresh();
  });
};

function showKey(name, key) {
  $("key-title").textContent = `Key for ${name}`;
  $("key-text").textContent = key;
  $("copied").textContent = "";
  $("key").showModal();
}
$("copy-key").onclick = async () => {
  try {
    await navigator.clipboard.writeText($("key-text").textContent);
    $("copied").textContent = "Copied.";
  } catch {
    getSelection().selectAllChildren($("key-text"));
    $("copied").textContent = "Selected. Copy it with Ctrl+C.";
  }
};
$("key").onclose = () => { $("key-text").textContent = ""; };

function askIfSure(title, button, work) {
  $("sure-title").textContent = title;
  $("sure-yes").textContent = button;
  $("sure").querySelector(".error").textContent = "";
  $("sure-yes").onclick = e => act(e.target, $("sure"), async () => {
    await work();
    $("sure").close();
    $("assistant").close();
    refresh();
  });
  $("sure").showModal();
}
$("remove-assistant").onclick = () => askIfSure(`Remove ${assistant.name}?`, "Remove assistant",
  () => api("DELETE", "assistants/" + assistant.id));
$("new-key").onclick = () => askIfSure(`Make a new key for ${assistant.name}?`, "Make a new key",
  async () => showKey(assistant.name, (await api("POST", `assistants/${assistant.id}/key`)).key));

// People

const ROLES = { user: "User", admin: "Admin", blocked: "No access" };
let drawnPeople = "";
let changing = null;  // the person in the dialog

function drawPeople() {
  if (!admin) return;
  const asking = state.people.filter(p => p.role === "pending"), known = state.people.filter(p => p.role !== "pending");
  $("people-count").hidden = !asking.length;
  $("people-count").textContent = asking.length;
  $("people-count").setAttribute("aria-label", `${asking.length} waiting for approval`);
  const rows = known.map(p => {
    const phones = state.phones.filter(x => x.owner === p.id).length;
    return { ...p, signed_in_s_ago: 0, detail: [
      ROLES[p.role] + (p.id === state.me ? " (you)" : "") + (p.in_admin_group ? ", set in the sign-in service" : ""),
      phones === 1 ? "1 phone" : `${phones || "No"} phones`,
      ago(p.signed_in_s_ago).replace("Last seen", "signed in"),
    ].join(" · ") };
  });
  const now = JSON.stringify([asking.map(p => [p.id, p.name, p.email]), rows]);
  if (now === drawnPeople) return;
  drawnPeople = now;
  const focused = document.activeElement?.dataset?.key;
  $("asking").hidden = !asking.length;
  $("asking-list").replaceChildren(...asking.map(p => row(p.name, details(p.email || "No email address"),
    ["Decline", `Decline ${p.name}`, "decline" + p.id, e => decide(e.target, p.id, "blocked")],
    ["Approve", `Approve ${p.name}`, "approve" + p.id, e => decide(e.target, p.id, "user"), "primary"])));
  $("people-list").replaceChildren(...(rows.length ? rows.map(p => row(p.name, details(p.email, p.detail),
    ...(p.in_admin_group || p.id === state.me ? [] : [["Change access", `Change access for ${p.name}`, "person" + p.id, () => openPerson(p)]])))
    : asking.length ? [] : [el("p", "empty", "Nobody has signed in with single sign-on yet.")]));
  refocus(focused);
}

function decide(button, id, role) {
  act(button, $("people"), async () => {
    try { await api("PUT", "people/" + id, { role }); } finally { refresh(); }
  });
}

function openPerson(p) {
  changing = p;
  $("person-title").textContent = p.name;
  $("person-email").textContent = p.email || "";
  $("person").querySelector(".error").textContent = "";
  $("person").querySelector(`[value=${p.role}]`).checked = true;
  $("person").showModal();
}
$("person").querySelector("form").onsubmit = e => {
  e.preventDefault();
  act(e.submitter, e.target, async () => {
    await api("PUT", "people/" + changing.id, { role: new FormData(e.target).get("role") });
    $("person").close();
    refresh();
  });
};

// Certificates

const CA = {  // [text, class]
  off: ["Turned off", ""], checking: ["Checking…", ""], working: ["Working", "good"],
  limited: ["Working, with something to look at", "warn"], untested: ["Connected, but not fully tested yet", "warn"],
  problem: ["Something isn't right", "bad"],
};
const MARKS = { ok: ["✓", "OK"], warn: ["!", "Note"], fail: ["✕", "Problem"] };
let drawnCa = "";

function tested(s) {
  if (s === null) return "The full test hasn't been run with these settings.";
  return "Full test: " + (s < 90 ? "just now" : ago(s).replace("Last seen ", ""));
}

function drawCa() {
  const ca = state.ca;
  if (!ca) return;
  const [text, look] = CA[ca.status], on = ca.status !== "off";
  const using = state.phones.filter(p => p.certificate?.in_use).length;
  const note = on ? tested(ca.tested_s_ago) : "Phones prove themselves with their token only. The setup guide explains how to turn certificates on (MTLS).";
  const rows = !on ? [] : [["CA", ca.issuer || "Not known yet"], ["Address", ca.url], ["Trusted through", ca.roots.join(", ")],
    ["Provisioner", ca.provisioner], ["Phones", `${using} of ${state.phones.length} verified right now`],
    ["Phones without one", ca.mtls === "required" ? "Can't connect" : "Can still connect"]];
  const now = JSON.stringify([text, note, rows, ca.checks]);
  if (now === drawnCa) return;
  drawnCa = now;
  $("ca-dot").className = "dot " + look;
  $("ca-dot").setAttribute("aria-label", text);
  $("ca-dot").title = text;
  $("ca-status").className = "status " + look;
  if ($("ca-status").textContent !== text) $("ca-status").textContent = text;
  $("ca-note").textContent = note;
  $("ca-test").hidden = $("ca-hint").hidden = !on;
  facts($("ca-facts"), rows);
  $("ca-checks").replaceChildren(...(ca.checks || []).map(c => {
    const li = el("li"), what = el("div"), [mark, meaning] = MARKS[c.state], sign = el("span", "mark " + c.state, mark);
    sign.setAttribute("role", "img");
    sign.setAttribute("aria-label", meaning);
    what.append(el("p", "title", c.name), el("p", "detail", c.detail));
    li.append(sign, what);
    return li;
  }));
}

$("ca-test").onclick = e => act(e.target, $("certificates"), async () => {
  e.target.textContent = "Testing…";
  try { state.ca = await api("POST", "ca/test", undefined, 90000); drawCa(); } finally { e.target.textContent = "Run full test"; }
});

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
    const where = [c.phone && `on ${c.phone}`, c.assistant && `by ${c.assistant}`].filter(Boolean).join(" ");
    if (where) what.append(" ", el("span", "phone", where));
    li.append(time, what, el("span", "result " + (c.outcome === "ok" ? "ok" : "failed"), OUTCOMES[c.outcome] || c.outcome));
    return li;
  }));
  if (!calls.length) $("calls").append(el("li", "hint", "Nothing yet."));
}
$("activity-phone").onchange = () => loadCalls(false);
$("more").onclick = () => loadCalls(true);

function route() {
  const page = location.hash === "#activity" ? "activity" : ["#assistants", "#people", "#certificates"].includes(location.hash) && admin ? location.hash.slice(1) : "phones";
  for (const p of ["phones", "activity", "assistants", "people", "certificates"]) $(p).hidden = p !== page;
  for (const a of document.querySelectorAll("nav a")) {
    if (a.hash === "#" + page) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  if (page === "activity") loadCalls(false);
}
window.onhashchange = () => { if (!$("app").hidden) route(); };

const problem = new URLSearchParams(location.search).get("problem");
if (problem) {
  $("problem").textContent = PROBLEMS[problem] || PROBLEMS.refused;
  history.replaceState(null, "", location.pathname);
}
showSignIn();
