"use strict";
// uapi explorer. No framework, no build step. Every element is built with the
// DOM API (never innerHTML), so names and values from the scanned project are
// always shown as text.

const TOKEN = document.querySelector('meta[name="uapi-token"]').content;
const S = {
  data: null,          // /api/state
  selected: null,      // endpoint id
  filter: "",
  // Auth lives in this tab's memory only. It is never written to disk.
  auth: { type: "none", value: "", name: "X-API-Key", where: "header" },
  inputs: {},          // per endpoint: {params: {"in:name": value}, body: string}
  lastResponse: {},    // per endpoint
};

// ---------------------------------------------------------------- helpers
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

async function api(path, body) {
  const opts = { headers: { "X-UAPI-Token": TOKEN } };
  if (body !== undefined) {
    opts.method = "POST";
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const r = await fetch(path, opts);
  let data = null;
  try { data = await r.json(); } catch { /* non-JSON */ }
  if (!r.ok) {
    const err = new Error((data && data.error) || `HTTP ${r.status}`);
    err.status = r.status; err.data = data;
    throw err;
  }
  return data;
}

let toastTimer;
function toast(msg, ms = 4000) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), ms);
}

const methodClass = (m) => "method m-" + (["GET", "POST", "PUT", "PATCH", "DELETE"].includes(m) ? m : "OTHER");
const currentTarget = () => (S.data.targets || []).find((t) => t.name === document.getElementById("target-select").value);
const fmtSize = (n) => n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(2)} MB`;

// ---------------------------------------------------------------- loading
async function load() {
  S.data = await api("/api/state");
  document.getElementById("project-name").textContent = S.data.project.name || "";
  renderTargets();
  renderSidebar();
  const fromHash = decodeURIComponent(location.hash.slice(1));
  if (fromHash && S.data.endpoints.some((e) => e.id === fromHash)) S.selected = fromHash;
  renderDetail();
}

function renderTargets() {
  const sel = document.getElementById("target-select");
  const prev = sel.value;
  sel.replaceChildren();
  const targets = S.data.targets || [];
  if (!targets.length) sel.append(h("option", { value: "" }, "(no target — add one)"));
  for (const t of targets) sel.append(h("option", { value: t.name }, `${t.name} · ${t.url}${t.production ? " · PRODUCTION" : ""}`));
  if (targets.some((t) => t.name === prev)) sel.value = prev;
  updateTargetStyle();
}

function updateTargetStyle() {
  const t = currentTarget();
  document.querySelector(".target-picker").classList.toggle("prod", !!(t && t.production));
  const preview = document.getElementById("url-preview");
  if (preview) preview.textContent = previewUrl();
}

// ---------------------------------------------------------------- sidebar
function renderSidebar() {
  const nav = document.getElementById("endpoint-list");
  nav.replaceChildren();
  const q = S.filter.toLowerCase();
  const eps = S.data.endpoints.filter((e) => !q ||
    e.id.toLowerCase().includes(q) || (e.summary || "").toLowerCase().includes(q) ||
    (e.tags || []).some((t) => t.toLowerCase().includes(q)));
  const groups = new Map();
  for (const e of eps) {
    const g = (e.service ? e.service + " / " : "") + ((e.tags && e.tags[0]) || "other");
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push(e);
  }
  for (const [g, list] of [...groups.entries()].sort((a, b) => a[0].localeCompare(b[0]))) {
    nav.append(h("div", { class: "group-title" }, g));
    for (const e of list) {
      nav.append(h("button", {
        class: "ep" + (e.id === S.selected ? " active" : "") + (e.mounted === false ? " unmounted" : ""),
        type: "button", title: e.summary || e.id,
        onclick: () => { S.selected = e.id; location.hash = encodeURIComponent(e.id); renderSidebar(); renderDetail(); },
      }, h("span", { class: methodClass(e.method) }, e.method), h("span", { class: "path" }, e.path),
         (e.auth && e.auth.required) ? h("span", { class: "muted small", title: "Auth required" }, "🔒") : null));
    }
  }
  const total = S.data.endpoints.length;
  const meta = document.getElementById("sidebar-meta");
  meta.replaceChildren(
    `${eps.length === total ? total : `${eps.length} of ${total}`} endpoints`,
    S.data.lastSyncAt ? ` · synced ${new Date(S.data.lastSyncAt).toLocaleTimeString()}` : " · not synced",
  );
  if (S.data.warnings.length) {
    meta.append(" · ", h("a", { href: "#", onclick: (ev) => { ev.preventDefault(); S.selected = null; location.hash = ""; renderDetail(); } },
      `${S.data.warnings.length} warning(s)`));
  }
  if (!total) nav.append(h("p", { class: "muted" }, "No endpoints yet. Run Sync, or import a spec with `uapi import`."));
}

// ---------------------------------------------------------------- detail
function provBadge(p) { return p ? h("span", { class: "badge " + p, title: provTitle(p) }, p) : null; }
function provTitle(p) {
  return { declared: "From types, decorators or an imported spec", inferred: "Guessed by static analysis; may be incomplete",
    ai: "Suggested by AI", observed: "Seen at runtime" }[p] || "";
}

function epInputs(ep) {
  if (!S.inputs[ep.id]) S.inputs[ep.id] = { params: {}, body: null };
  return S.inputs[ep.id];
}

function renderDetail() {
  const main = document.getElementById("detail");
  main.replaceChildren();
  const ep = S.data.endpoints.find((e) => e.id === S.selected);
  if (!ep) return main.append(renderOverview());
  const inp = epInputs(ep);

  const src = ep.source || {};
  const where = src.file ? `${src.file}${src.line ? ":" + src.line : ""}` : src.location || "";
  main.append(
    h("div", { class: "title" }, h("span", { class: methodClass(ep.method) }, ep.method), h("h1", {}, ep.path)),
    ep.summary ? h("p", { class: "summary" }, ep.summary) : null,
    h("div", { class: "badges" },
      ...(ep.tags || []).map((t) => h("span", { class: "badge" }, t)),
      ep.auth ? h("span", { class: "badge " + (ep.auth.provenance || ""), title: provTitle(ep.auth.provenance) },
        ep.auth.required ? `auth: ${(ep.auth.schemes || []).join(", ") || "required"}` : "auth: optional") : h("span", { class: "badge" }, "no auth detected"),
      ep.mounted === false ? h("span", { class: "badge err", title: "This router is never mounted; the endpoint is probably unreachable" }, "not mounted") : null,
      ep.conditional ? h("span", { class: "badge warn", title: "Registered inside a condition or loop" }, "conditional") : null,
      ep.deprecated ? h("span", { class: "badge warn" }, "deprecated") : null,
      ep.service ? h("span", { class: "badge" }, "service: " + ep.service) : null,
      where ? h("span", { class: "badge", title: "Source" }, where) : null),
    ep.description && ep.description !== ep.summary ? h("p", { class: "muted" }, ep.description) : null,
    (ep.warnings || []).length ? h("div", { class: "warnings" }, ...ep.warnings.map((w) => h("div", {}, "⚠ " + w))) : null,
  );

  // Parameters
  const params = ep.parameters || [];
  if (params.length) {
    const rows = params.map((p) => {
      const key = `${p.in}:${p.name}`;
      const sch = p.schema || {};
      const type = Array.isArray(sch.type) ? sch.type.join("|") : sch.type || (sch.$ref ? sch.$ref.split("/").pop() : "");
      const input = sch.enum
        ? h("select", { onchange: (ev) => { inp.params[key] = ev.target.value; updateTargetStyle(); } },
            h("option", { value: "" }, "—"), ...sch.enum.map((v) => h("option", { value: String(v) }, String(v))))
        : h("input", { value: inp.params[key] ?? "", placeholder: sch.default !== undefined ? String(sch.default) : type,
            oninput: (ev) => { inp.params[key] = ev.target.value; updateTargetStyle(); }, "aria-label": p.name });
      if (sch.enum && inp.params[key]) input.value = inp.params[key];
      return h("tr", {},
        h("td", {}, h("code", {}, p.name), p.required ? h("span", { class: "req", title: "required" }, " *") : null,
          h("div", { class: "muted small" }, `${p.in}${type ? " · " + type : ""}`), provBadge(p.provenance)),
        h("td", {}, input, p.description ? h("div", { class: "muted small" }, p.description) : null));
    });
    main.append(h("section", {}, h("h2", {}, "Parameters"), h("table", { class: "params" }, h("tbody", {}, ...rows))));
  }

  // Body
  const rb = ep.requestBody;
  if (rb) {
    const ta = h("textarea", { spellcheck: "false", "aria-label": "Request body", oninput: (ev) => { inp.body = ev.target.value; } });
    if (inp.body !== null) ta.value = inp.body;
    else api("/api/example?id=" + encodeURIComponent(ep.id)).then((r) => {
      if (inp.body === null && r.example !== null && r.example !== undefined) {
        inp.body = rb.contentType && !rb.contentType.includes("json") ? "" : JSON.stringify(r.example, null, 2);
        ta.value = inp.body;
      }
    }).catch(() => {});
    main.append(h("section", {},
      h("h2", {}, "Body ", h("span", { class: "muted small" }, rb.contentType || ""), " ", provBadge(rb.provenance)),
      ta,
      h("details", {}, h("summary", {}, "Schema"), h("pre", { class: "schema" }, JSON.stringify(rb.schema, null, 2)))));
  }

  // Auth (session only)
  main.append(renderAuth(ep));

  // Send
  const sendBtn = h("button", { type: "button", onclick: () => doSend(ep, sendBtn) }, "Send");
  main.append(h("div", { class: "send-row" }, sendBtn, h("span", { id: "url-preview", class: "urlpreview mono" }, previewUrl())));

  // Response
  main.append(h("section", { id: "response" }, renderResponse(ep)));

  // Documented responses
  const codes = Object.entries(ep.responses || {});
  if (codes.length) {
    main.append(h("section", {}, h("h2", {}, "Documented responses"),
      ...codes.map(([code, r]) => h("details", {},
        h("summary", {}, h("b", {}, code), " ", r.description || "", " ", provBadge(r.provenance)),
        r.schema ? h("pre", { class: "schema" }, JSON.stringify(r.schema, null, 2)) : h("div", { class: "muted small" }, "No schema recorded")))));
  }
}

function renderOverview() {
  const d = S.data;
  const box = h("div", {});
  box.append(h("h2", {}, d.project.name || "Project"),
    h("p", { class: "muted" }, `Frameworks: ${(d.project.frameworks || []).join(", ") || "none detected"}. `,
      `${d.endpoints.length} endpoints. `, d.detectedPort ? `Detected port ${d.detectedPort}.` : ""));
  if (d.imports.length) box.append(h("p", { class: "muted" }, "Imported specs: ", d.imports.map((i) => i.source).join(", ")));
  if (!d.targets.length) box.append(h("p", {}, "Add a target (the backend's base URL) to send requests. ",
    h("button", { type: "button", class: "ghost", onclick: addTargetDialog }, "+ Target")));
  if (d.unsupported.length) box.append(h("section", {}, h("h2", {}, "Not supported yet"),
    ...d.unsupported.map((u) => h("div", { class: "muted" }, `${u.kind} — ${u.file || ""}${u.line ? ":" + u.line : ""} ${u.detail || ""}`))));
  if (d.warnings.length) box.append(h("section", {}, h("h2", {}, "Warnings"),
    h("div", { class: "warnings" }, ...d.warnings.map((w) => h("div", {}, w)))));
  return box;
}

function renderAuth(ep) {
  const a = S.auth;
  // Pre-fill the API key header name from a declared apiKey scheme.
  const schemes = (S.data.components || {}).securitySchemes || {};
  for (const n of (ep.auth && ep.auth.schemes) || []) {
    const s = schemes[n];
    if (s && s.type === "apiKey" && a.type === "none") { a.name = s.name || a.name; a.where = s.in || "header"; }
  }
  const valueInput = h("input", { type: "password", value: a.value, autocomplete: "off",
    placeholder: a.type === "basic" ? "user:password" : "token", oninput: (ev) => { a.value = ev.target.value; } });
  const nameInput = h("input", { value: a.name, placeholder: "Header name", hidden: a.type !== "apikey",
    oninput: (ev) => { a.name = ev.target.value; } });
  const typeSel = h("select", { "aria-label": "Auth type", onchange: (ev) => { a.type = ev.target.value; renderDetail(); } },
    ...[["none", "No auth"], ["bearer", "Bearer token"], ["apikey", "API key header"], ["basic", "Basic"]]
      .map(([v, l]) => h("option", { value: v }, l)));
  typeSel.value = a.type;
  return h("section", {}, h("h2", {}, "Auth ", h("span", { class: "muted small" }, "(kept in this tab only)")),
    h("div", { class: "row auth-row" }, typeSel, a.type === "none" ? null : nameInput, a.type === "none" ? null : valueInput));
}

function buildRequest(ep) {
  const inp = epInputs(ep);
  let path = ep.path;
  const query = [], headers = {}, cookies = [], missing = [];
  for (const p of ep.parameters || []) {
    const v = inp.params[`${p.in}:${p.name}`];
    const empty = v === undefined || v === "";
    if (empty && p.required) missing.push(`${p.in} parameter "${p.name}"`);
    if (p.in === "path") path = path.replace(`{${p.name}}`, empty ? `{${p.name}}` : encodeURIComponent(v));
    else if (empty) continue;
    else if (p.in === "query") {
      const isArray = p.schema && (p.schema.type === "array" || (Array.isArray(p.schema.type) && p.schema.type.includes("array")));
      if (isArray && p.explode !== false) for (const part of v.split(",")) query.push([p.name, part.trim()]);
      else query.push([p.name, v]);
    } else if (p.in === "header") headers[p.name] = v;
    else if (p.in === "cookie") cookies.push(`${p.name}=${encodeURIComponent(v)}`);
  }
  if (cookies.length) headers["Cookie"] = cookies.join("; ");
  let body = null;
  if (ep.requestBody) {
    body = inp.body ?? "";
    if (body !== "") headers["Content-Type"] = ep.requestBody.contentType || "application/json";
    if (ep.requestBody.required && body === "") missing.push("request body");
  }
  const a = S.auth;
  if (a.type !== "none" && a.value) {
    if (a.type === "bearer") headers["Authorization"] = `Bearer ${a.value}`;
    else if (a.type === "basic") headers["Authorization"] = `Basic ${btoa(unescape(encodeURIComponent(a.value)))}`;
    else if (a.type === "apikey") headers[a.name || "X-API-Key"] = a.value;
  }
  return { path, query, headers, body, missing };
}

function previewUrl() {
  const ep = S.data && S.data.endpoints.find((e) => e.id === S.selected);
  const t = currentTarget();
  if (!ep) return "";
  const r = buildRequest(ep);
  const qs = r.query.length ? "?" + new URLSearchParams(r.query).toString() : "";
  return `${t ? t.url : "{target}"}${r.path}${qs}`;
}

async function doSend(ep, btn, confirmed = false) {
  const t = currentTarget();
  if (!t) { toast("Add a target first (+ Target)."); return; }
  const r = buildRequest(ep);
  if (r.missing.length && !confirmed && !window.confirm(`Missing: ${r.missing.join(", ")}.\nSend anyway?`)) return;
  if (r.body && (ep.requestBody.contentType || "").includes("json")) {
    try { JSON.parse(r.body); } catch (e) {
      if (!window.confirm(`The body is not valid JSON (${e.message}). Send anyway?`)) return;
    }
  }
  btn.disabled = true;
  try {
    const res = await api("/api/send", { target: t.name, method: ep.method, path: r.path, query: r.query,
      headers: r.headers, body: r.body, endpointId: ep.id, confirmed });
    S.lastResponse[ep.id] = res;
  } catch (e) {
    if (e.data && e.data.needsConfirmation) {
      btn.disabled = false;
      if (window.confirm(`${e.message}.\n\nSend ${ep.method} ${r.path} to ${t.url}?`)) return doSend(ep, btn, true);
      return;
    }
    S.lastResponse[ep.id] = { error: e.message };
  } finally {
    btn.disabled = false;
  }
  const sec = document.getElementById("response");
  if (sec) sec.replaceChildren(renderResponse(ep));
}

function renderResponse(ep) {
  const res = S.lastResponse[ep.id];
  if (!res) return h("div", {});
  const box = h("div", {}, h("h2", {}, "Response"));
  if (res.error && res.status === undefined) {
    box.append(h("div", { class: "error-box" }, res.error));
    return box;
  }
  box.append(h("div", { class: "row" },
    h("span", { class: `status s${String(res.status)[0]}` }, `${res.status} ${res.reason || ""}`),
    h("span", { class: "muted" }, `${res.timeMs} ms · ${fmtSize(res.size)}${res.truncated ? " (truncated at 2 MB)" : ""}`),
    h("span", { class: "muted small mono" }, res.contentType || "")));
  if (res.redirect) box.append(h("p", { class: "muted" }, `Redirect to ${res.redirect} (not followed)`));
  const v = res.validation;
  if (v) {
    const cls = v.status === "ok" ? "ok" : v.status === "mismatch" ? "mismatch" : "";
    const head = { ok: `✓ Matches the documented ${v.matched} schema`,
      mismatch: v.maybeFalseAlarm ? "Possible mismatch (schema was inferred; may be a false alarm)" : "✗ Does not match the documented schema",
      undocumented: "Undocumented status", unchecked: "Not validated" }[v.status] || v.status;
    box.append(h("div", { class: "validation " + cls }, h("b", {}, head), " ", provBadge(v.provenance),
      v.message ? h("div", { class: "muted small" }, v.message) : null,
      v.errors ? h("ul", {}, ...v.errors.map((e) => h("li", {}, h("code", {}, e.path || "/"), " ", e.message))) : null));
  }
  box.append(h("details", {}, h("summary", {}, `Headers (${res.headers.length})`),
    h("pre", {}, res.headers.map(([k, val]) => `${k}: ${val}`).join("\n"))));
  if (res.imageDataUrl) box.append(h("img", { src: res.imageDataUrl, alt: "Response image", class: "resp-img" }));
  else if (res.binary) box.append(h("p", { class: "muted" }, "Binary response not shown."));
  else box.append(h("pre", {}, res.json !== undefined ? JSON.stringify(res.json, null, 2) : (res.body || "(empty body)")));
  return box;
}

// ---------------------------------------------------------------- actions
async function doSync(btn) {
  btn.disabled = true;
  try {
    const r = await api("/api/sync", {});
    S.data = r.state;
    const d = r.report.diff;
    const lines = [`${r.report.endpoints} endpoints in ${r.report.duration_ms} ms`];
    if (d.added.length) lines.push(`+ ${d.added.length} added`);
    if (d.removed.length) lines.push(`- ${d.removed.length} removed`);
    if (d.changed.length) lines.push(`~ ${d.changed.length} changed`);
    toast(lines.join("\n"));
    renderTargets(); renderSidebar(); renderDetail();
  } catch (e) {
    toast("Sync failed: " + e.message);
  } finally {
    btn.disabled = false;
  }
}

function addTargetDialog() {
  const url = h("input", { type: "url", required: true, placeholder: "http://localhost:" + (S.data.detectedPort || 3000),
    value: S.data.detectedPort ? `http://localhost:${S.data.detectedPort}` : "" });
  const name = h("input", { placeholder: "Name (optional)" });
  const prod = h("input", { type: "checkbox" });
  const insecure = h("input", { type: "checkbox" });
  const err = h("div", { class: "req small" });
  const dlg = h("dialog", {}, h("form", { method: "dialog" },
    h("b", {}, "Add target"),
    h("span", { class: "muted small" }, "The explorer only sends requests to targets on this list."),
    url, name,
    h("label", {}, prod, " Production (always confirm before sending)"),
    h("label", {}, insecure, " Allow self-signed TLS"),
    err,
    h("div", { class: "row" },
      h("button", { type: "button", class: "ghost", onclick: () => dlg.close() }, "Cancel"),
      h("button", { type: "submit", onclick: async (ev) => {
        ev.preventDefault();
        try {
          const r = await api("/api/targets", { url: url.value, name: name.value, production: prod.checked, insecureTls: insecure.checked });
          S.data.targets = r.targets;
          renderTargets();
          document.getElementById("target-select").value = r.target.name;
          updateTargetStyle();
          dlg.close();
        } catch (e) { err.textContent = e.message; }
      } }, "Add"))));
  dlg.addEventListener("close", () => dlg.remove());
  document.body.append(dlg);
  dlg.showModal();
}

document.getElementById("search").addEventListener("input", (ev) => { S.filter = ev.target.value; renderSidebar(); });
document.getElementById("sync-btn").addEventListener("click", (ev) => doSync(ev.currentTarget));
document.getElementById("add-target-btn").addEventListener("click", addTargetDialog);
document.getElementById("target-select").addEventListener("change", updateTargetStyle);
document.addEventListener("keydown", (ev) => {
  if (ev.key === "/" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) {
    ev.preventDefault();
    document.getElementById("search").focus();
  }
});
window.addEventListener("hashchange", () => {
  const id = decodeURIComponent(location.hash.slice(1));
  if (id !== S.selected) { S.selected = id || null; renderSidebar(); renderDetail(); }
});

load().catch((e) => {
  document.getElementById("detail").replaceChildren(h("div", { class: "error-box" }, "Could not load: " + e.message));
});
