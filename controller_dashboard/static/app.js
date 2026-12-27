"use strict";
const EVERY_MS = 5000;
const $ = id => document.getElementById(id);
const el = (tag, props = {}, ...kids) => {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) key in node ? node[key] = value : node.setAttribute(key, value);
  node.append(...kids.flat(Infinity).filter(kid => kid != null));      // Strings become text, never HTML.
  return node;
};

let data = null, picked = null, view = "apps", lost = false, timer = 0, busy = false, again = false;

const STATES = {running: ["good", "● Running"], paused: ["warn", "Ⅱ Paused"], stopped: ["dimc", "■ Stopped"],
  not_initialized: ["warn", "… Not initialized"], unknown: ["warn", "? Unknown"]};
const RESULTS = {pending: ["warn", "Waiting for reply"], acknowledged: ["good", "Node reported success"],
  nacked: ["bad", "Node reported failure"], timed_out: ["bad", "No reply in time"], sent: ["dimc", "Sent, no reply requested"]};

// Old data must never look current: no colour, and the words say so.
const old = () => lost || !data || !["connected", "connecting"].includes(data.connection.state);
const mark = (cls, text) => el("span", {className: "s " + (old() ? "dimc" : cls)}, text);
const was = text => old() ? text + " at last update" : text;
const br = () => el("br");
const small = (...kids) => el("small", {}, ...kids);

function clock(seconds) {
  const date = new Date(seconds * 1000);
  if (seconds == null || isNaN(date)) return "unknown";
  const text = date.toISOString();
  return (text.slice(0, 10) === new Date().toISOString().slice(0, 10) ? "" : text.slice(0, 10) + " ") + text.slice(11, 19);
}
const time = seconds => el("time", {}, clock(seconds));

function appState(app) {
  if (app.state === "stopped" && app.failures) return mark("bad", was("■ Stopped, failure recorded"));
  const [cls, text] = Object.hasOwn(STATES, app.state) ? STATES[app.state] : ["warn", "? " + app.state];
  return mark(cls, was(text));
}
function loop(app) {
  if (app.state !== "running") return "Not running";
  if (old() || !app.loop) return "Unknown";
  const {count, seconds} = app.loop;
  return count ? `Ran ${count} ${count === 1 ? "time" : "times"} in ${Math.round(seconds)} s` : `No runs seen in ${Math.round(seconds)} s`;
}

// Times here are when the dashboard saw a sample. The controller gives no sample time.
function sample(row, state) {
  const seen = row.last_seen ? `Last one seen ${clock(row.last_seen)}.` : "None seen yet.";
  switch (row.kind) {
    case "changed": return [mark("good", old() ? "Last buffered sample" : "Buffered sample"), `Changed since the check before. Seen ${clock(row.since)}.`];
    case "same": return [mark("warn", old() ? "Last buffered sample" : "Buffered sample"), `Same values since ${clock(row.since)}. This can be one old sample or repeated readings.`];
    case "first": return [mark("dimc", old() ? "Last buffered sample" : "Buffered sample"), "Already there at the first check. Age unknown."];
    case "held": return [mark("warn", "Buffered sample, may be old"), `Held while the app is ${state}. Age unknown.`];
    case "empty": return [mark("dimc", was("No sample this poll")), state === "running"
      ? `Normal while the app reads its samples. ${seen}` : `This app is not collecting samples. ${seen}`];
    case "absent": return [mark("warn", "Not in the answer"), `The controller did not list this node. ${seen}`];
    case "error": return [mark("bad", "Could not read"), `${row.error}. ${seen}`];
    case "not_ready": return [mark("dimc", "Not available yet"), "The app is not initialized."];
    default: return [mark("dimc", "Not read yet"), ""];
  }
}

const table = (heads, rows) => el("table", {}, el("thead", {}, el("tr", {}, heads.map(text => el("th", {scope: "col"}, text)))),
  el("tbody", {}, rows.map(cells => el("tr", {}, cells.map((cell, i) => el("td", {"data-l": heads[i]}, el("div", {}, cell)))))));
const values = row => row.values ? [el("dl", {className: "vals"}, row.values.map(([key, value]) => [el("dt", {}, key), el("dd", {}, value)])),
  row.values.length ? null : "No values", row.more ? small(`${row.more} more not shown`) : null] : "–";
const fact = (name, text) => el("div", {}, el("dt", {}, name), el("dd", {}, text));
const part = (app, name, have) => app.errors[name] ? el("p", {}, mark("bad", `Could not read at the last check: ${app.errors[name]}.`), have ? " Showing the answer before that." : "") : null;

function receipts(app) {
  if (data.unsupported.includes("commands")) return el("p", {}, "Not offered by this controller version.");
  if (!app.receipts) return el("p", {}, app.state === "not_initialized" ? "Not available yet." : "Not read yet.");
  return [app.receipts.length ? table(["Command", "Node ID", "Result", "Sent", "Updated"], app.receipts.map(item => {
      const [cls, text] = Object.hasOwn(RESULTS, item.status) ? RESULTS[item.status] : ["warn", "Unknown: " + item.status];
      const more = [item.reason, item.details].filter(Boolean).join(" ");
      return [[item.command || "Unknown", br(), small(item.id)], item.node || "Unknown",
        [mark(cls, item.status === "pending" ? was(text) : text), more ? [br(), small(more)] : null], time(item.created), time(item.updated)];
    })) : el("p", {}, "No stored receipts."),
    app.receipts_skipped ? el("p", {}, `${app.receipts_skipped} records could not be read.`) : null,
    el("p", {className: "dim"}, "Success is what the node’s command handler reported. It does not confirm that the setting changed. "
      + "Only stored receipts are listed, up to 50: commands not sent yet or refused before sending have none, and old ones are removed. "
      + "Times come from the controller’s clock.")];
}

function detail() {
  const app = data?.detail;
  if (!app) return [el("p", {className: "dim"}, picked === null ? "" : "This app is not in the current list.")];
  const info = app.info, nodes = [...new Set([...app.nodes, ...Object.keys(info?.reads || {}), ...Object.keys(info?.commands || {})])];
  const asks = {true: "App asks for them", false: "App does not ask"};
  return [el("h2", {}, app.name), el("p", {}, appState(app)),
    el("dl", {className: "facts"}, fact("Control loop", info?.interval != null ? `Every ${info.interval} s` : "Unknown"), fact("Activity", loop(app)),
      fact("Failures since controller start", app.failures == null ? "Unknown" : String(app.failures)),
      fact("Command replies", asks[info?.acknowledgments] || "Unknown")),
    el("h3", {}, "Buffered samples"), app.samples.length ? table(["Node ID", "Sample", "Values"], app.samples.map(row => {
      const [tag, note] = sample(row, app.state);
      return [row.node, [tag, br(), small(note)], values(row)];
    })) : el("p", {}, "This app has no configured nodes."),
    el("h3", {}, "Configured scope"), part(app, "info", info), info ? table(["Node ID", "Reads", "Commands"], nodes.map(node =>
      [node, (info.reads[node] || []).join(", ") || "None", (info.commands[node] || []).join(", ") || "None"])) : el("p", {}, "Not read yet."),
    el("p", {className: "dim"}, "This is configuration. It does not show that a node is registered."),
    el("h3", {}, "Stored command receipts"), part(app, "commands", app.receipts), receipts(app)];
}

function list() {
  const text = $("find").value.trim().toLowerCase(), state = $("pick").value, all = data?.apps || [];
  const shown = all.filter(app => (!state || app.state === state) && (!text || app.name.toLowerCase().includes(text) || app.nodes.includes(text)));
  const none = $("none");
  none.hidden = shown.length > 0;
  none.textContent = !data || data.connection.state === "connecting" ? "Loading apps…" : data.connection.state === "refused" ? "No data shown."
    : all.length ? "No app matches this filter." : old() ? "No data yet." : "The controller has no apps.";
  return shown.map(app => {
    const nodes = app.nodes.slice(0, 12).join(", ") + (app.nodes.length > 12 ? ` and ${app.nodes.length - 12} more` : "");
    return el("li", {}, el("button", {type: "button", "aria-pressed": String(app.name === picked), "data-app": app.name}, el("b", {}, app.name), appState(app),
      small(app.nodes.length ? `${app.nodes.length === 1 ? "Node" : "Nodes"} ${nodes}` : "No nodes", app.state === "running" ? `. Loop: ${loop(app).toLowerCase()}` : "")));
  });
}

function nodes() {
  if (!data?.nodes.length) return [el("p", {}, "No node IDs to show.")];
  return [table(["Node ID", "Registration", "Samples by app", "Last command reply"], data.nodes.map(row => [row.node, "Not reported",
    row.apps.map(app => { const [tag, note] = sample(app, app.state); return el("div", {}, app.app + ": ", tag, " ", small(note)); }).concat(row.apps_total > row.apps.length ? small(`${row.apps_total - row.apps.length} more apps not shown`) : []),
    row.last_reply ? [time(row.last_reply.at), br(), small(`${row.last_reply.command} from ${row.last_reply.app}, `
      + (row.last_reply.status === "acknowledged" ? "reported success" : "reported failure"))] : "None stored"])),
    data.nodes_total > data.nodes.length ? el("p", {}, `${data.nodes_total - data.nodes.length} more not shown.`) : null];
}

function words() {
  if (lost) return ["Dashboard program not answering.", "bad", "The dashboard program on this machine is not answering. Everything below is the last known data. Start it again, or wait for the next try."];
  if (!data) return ["Connecting…"];
  const {state, detail, since, retry_in} = data.connection, next = retry_in == null ? "" : ` Next try in ${Math.ceil(retry_in)} s.`;
  const keeps = data.updated_at ? " Everything below is the last known data, not the current state." : "";
  switch (state) {
    case "connecting": return ["Connecting…"];
    case "idle": return ["Resuming.", "", "Checking stopped while no page was open." + keeps];
    case "disconnected": return ["Disconnected.", "bad", `Cannot reach the controller since ${clock(since)} (${detail}).${keeps}${next}`];
    case "failing": return ["Unexpected answer.", "bad", `This address does not answer like a controller since ${clock(since)} (${detail}).${keeps}${next}`];
    case "refused": return ["Access refused.", "bad", `Access refused at ${clock(since)} (${detail}). Checking has stopped and earlier data was cleared. Check the controller address or the proxy in front of it, then refresh.`];
  }
  const notes = [];
  if (data.apps.length && data.apps.every(app => app.state === "not_initialized")) notes.push("The controller answers, but its apps are not ready yet.");
  if (data.missing.length) {
    const shown = data.missing.slice(0, 5).map(item => item.app === null ? "metrics" : `${item.part} for ${item.app}`).join(", ");
    notes.push(`Some data could not be read: ${shown}${data.missing.length > 5 ? ` and ${data.missing.length - 5} more` : ""}. The rest is from the last check.`);
  }
  if (data.unsupported.includes("metrics")) notes.push("This controller version does not offer metrics, so loop activity and failures are unknown.");
  if (data.skipped_apps) notes.push(`${data.skipped_apps} apps are not shown, because the list is limited to 200 or their record could not be read.`);
  if (data.restarted_at) notes.push(`The controller restarted. Sample history starts at ${clock(data.restarted_at)}.`);
  return [data.missing.length ? "Connected, some data missing." : "Connected.", "", notes.join(" ")];
}

const put = (node, text) => { if (node.textContent !== text) node.textContent = text; };     // Avoids repeated announcements.
function fill(box, kids) {
  // Leave an unchanged area alone, so that a text selection survives.
  const next = el("div", {}, kids);
  if (next.childNodes.length === box.childNodes.length && [...next.childNodes].every((node, i) => node.isEqualNode(box.childNodes[i]))) return;
  const focused = box.contains(document.activeElement) ? document.activeElement.dataset.app : undefined;
  box.replaceChildren(...next.childNodes);
  if (focused !== undefined) [...box.querySelectorAll("[data-app]")].find(node => node.dataset.app === focused)?.focus({preventScroll: true});
}

function draw() {
  const [state, cls, note] = words();
  put($("state"), state);
  put($("updated"), `${data?.updated_at ? `Updated ${clock(data.updated_at)} UTC. ` : ""}${data ? `Source: ${data.source}` : ""}`);
  $("notice").hidden = !note;
  $("notice").className = "notice " + (cls || "");
  put($("notice"), note || "");
  const states = [...new Set([...Object.keys(STATES).slice(0, 3), ...(data?.apps || []).map(app => app.state)])];
  for (const name of states) if (![...$("pick").options].some(option => option.value === name)) $("pick").append(el("option", {value: name}, name));
  for (const button of document.querySelectorAll("nav button"))
    button.dataset.view === view ? button.setAttribute("aria-current", "page") : button.removeAttribute("aria-current");
  $("apps").hidden = view !== "apps";
  $("nodes").hidden = view !== "nodes";
  if (view === "apps") { fill($("rows"), list()); fill($("body"), detail()); } else fill($("nodeBody"), nodes());
}

async function load(refresh = false) {
  if (busy) { again = again || refresh || "app"; return; }
  busy = true;
  clearTimeout(timer);
  const asked = picked;
  try {
    const query = new URLSearchParams();
    if (asked !== null) query.set("app", asked);
    if (refresh === true) query.set("refresh", "1");
    const answer = await fetch("api/snapshot?" + query, {signal: AbortSignal.timeout(5000), cache: "no-store"});
    if (!answer.ok) throw new Error(answer.status);
    data = await answer.json();
    lost = false;
  } catch { lost = true; }
  busy = false;
  if (!lost && picked === null && data.apps.length && innerWidth > 820) { picked = data.apps[0].name; again = again || "app"; }
  draw();
  if (again) { const next = again; again = false; return load(next); }
  // The first answers arrive before the first round has finished.
  const soon = !lost && (refresh === true || ["connecting", "idle"].includes(data.connection.state) || data.detail?.samples.some(row => row.kind === "pending"));
  if (!document.hidden) timer = setTimeout(load, soon ? 700 : EVERY_MS);
}

$("rows").onclick = event => {
  const button = event.target.closest("[data-app]");
  if (!button) return;
  picked = button.dataset.app;
  if (data.detail?.name !== picked) data.detail = null;
  $("apps").classList.add("open");
  draw();
  $("detail").focus({preventScroll: innerWidth > 820});
  load();
};
$("back").onclick = () => { $("apps").classList.remove("open"); $("rows").querySelector("[aria-pressed=true]")?.focus(); };
$("find").oninput = $("pick").onchange = draw;
$("refresh").onclick = () => load(true);
for (const button of document.querySelectorAll("nav button")) button.onclick = () => { view = button.dataset.view; draw(); };
// A hidden page stops asking, which lets the dashboard program stop checking too.
document.onvisibilitychange = () => document.hidden ? clearTimeout(timer) : load();
draw();
load();
