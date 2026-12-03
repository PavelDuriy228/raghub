import {access, audit, rules} from "./admin.js";
import {apiDocs, catalog, chat, clearChat, documentDetail} from "./knowledge.js";
import {overview, sources} from "./sources.js";
import {
  $, api, canAudit, empty, esc, icon, main, modal, option, page, pill,
  put, refresh, roles, run, showModal, state,
} from "./ui.js";

const screens = {
  overview: {label: "Обзор", icon: "overview", show: overview, allowed: canAudit},
  chat: {label: "Ассистент", icon: "chat", show: chat},
  sources: {label: "Источники", icon: "sources", show: sources},
  catalog: {label: "Каталог знаний", icon: "catalog", show: catalog},
  access: {label: "Права доступа", icon: "access", show: access, allowed: canAudit},
  rules: {label: "Маскирование", icon: "rules", show: rules, allowed: canAudit},
  audit: {label: "Журнал аудита", icon: "audit", show: audit, allowed: canAudit},
  api: {label: "API и MCP", icon: "code", show: apiDocs},
  document: {label: "Документ", icon: "catalog", show: documentDetail},
};

function route() {
  const hash = location.hash.slice(1);
  if (!hash && location.pathname === "/docs") return ["api"];
  const [name, id] = hash.split("/");
  return [Object.hasOwn(screens, name) ? name : canAudit() ? "overview" : "chat", id];
}

function link(name, current) {
  const item = screens[name];
  if (item.allowed && !item.allowed()) return "";
  const active = name === current || (name === "catalog" && current === "document");
  return `<a class="navlink" href="#${name}" ${active ? 'aria-current="page"' : ""}>${icon(item.icon)}${item.label}</a>`;
}

function chrome(current) {
  const account = state.account;
  const nav = $("#navigation");
  nav.innerHTML = account ? `
    <div class="nav-group"><span class="nav-caption">Рабочее пространство</span>
      ${["overview", "chat", "sources", "catalog"].map(name => link(name, current)).join("")}
    </div>
    ${canAudit() ? `<div class="nav-group"><span class="nav-caption">Управление</span>
      ${["access", "rules", "audit"].map(name => link(name, current)).join("")}</div>` : ""}` : "";
  $(".brand").href = canAudit() ? "#overview" : "#chat";
  $("#session").innerHTML = `${link("api", current)}
    <button class="session-button" id="account" type="button" aria-label="Сменить сеанс">
      <span class="avatar">${account ? esc(account.name.slice(0, 1)) : icon("user")}</span>
      <span class="session-label"><strong>${esc(account?.name || "Вход в платформу")}</strong><small>${esc(roles[account?.role] || "API-ключ")}</small></span>${icon("down")}
    </button>`;
  $("#account").onclick = accountDialog;
  $("#topbar").innerHTML = `
    <div class="breadcrumbs">
      <button class="btn ghost icon-only mobile-menu" type="button" id="menu-button" aria-label="Меню" aria-expanded="false">${icon("menu")}</button>
      <span class="wide">Рабочее пространство</span><span class="wide">${icon("chevron")}</span>
      <strong>${account || current === "api" ? screens[current].label : "Вход"}</strong>
    </div>
    <div class="top-actions">${state.demo ? pill("Локальное демо", "purple", true) : ""}</div>`;
  $("#menu-button").onclick = event => {
    const active = $("#shell").classList.toggle("menu-open");
    event.currentTarget.setAttribute("aria-expanded", active);
    if (active) $("#sidebar a").focus();
  };
}

async function connect(key, userKey = "", {persistDemo = true} = {}) {
  const auth = {key, userKey};
  const account = await api("/me", {auth});
  state.auth = auth;
  state.account = account;
  state.chatRole = account.id === "demo-guest" ? "demo-guest" : "demo-engineer";
  state.chatSource = "";
  clearChat();
  if (state.demo && persistDemo && state.presets.some(item => item.id === account.id)) {
    sessionStorage.setItem("raghub-demo-role", account.id);
  }
}

function loginFields() {
  return `<label class="field">API-ключ<input name="key" type="password" maxlength="160" autocomplete="off" required></label>
    <label class="field">Ключ пользователя<input name="userKey" type="password" maxlength="160" autocomplete="off">
    <small>Нужен при входе с ключом агента.</small></label>`;
}

function openDefault() {
  const next = canAudit() ? "#overview" : "#chat";
  if (location.hash === next) refresh();
  else location.hash = next;
}

function bindLogin(form) {
  form.onsubmit = event => {
    event.preventDefault();
    run(event.submitter, form, async () => {
      const fields = new FormData(form);
      await connect(String(fields.get("key")).trim(), String(fields.get("userKey")).trim());
      if (modal.open) modal.close();
      openDefault();
    });
  };
}

function loginPage(ticket) {
  if (!put(ticket, `<div class="login-wrap">
    ${page("Вход в RAG Hub", "Введите API-ключ своей роли, чтобы открыть рабочее пространство.")}
    <form id="login" class="panel panel-pad form-grid">
      ${loginFields()}<p class="form-error" role="alert"></p>
      <button class="btn primary" type="submit">Войти</button>
    </form></div>`)) return;
  bindLogin($("#login"));
}

function demoKey(id) {
  const chosen = state.presets.find(item => item.id === id);
  const user = chosen.role === "agent" ? state.presets.find(item => item.id === "demo-engineer").key : "";
  return [chosen.key, user];
}

function accountDialog() {
  const body = showModal("Сеанс доступа", `<div class="stack">
    ${state.demo ? `<form id="demo-login" class="form-grid">
      <label class="field">Участник демо<select name="demo">${state.presets.map(person => option(person.id, person.name, state.account?.id)).join("")}</select></label>
      <p class="form-error" role="alert"></p><div class="modal-foot"><button class="btn primary" type="submit">Переключить участника</button></div>
    </form>` : ""}
    <details ${state.demo ? "" : "open"}><summary>Войти с API-ключом</summary>
      <form class="form-grid" id="manual-login">${loginFields()}<p class="form-error" role="alert"></p>
        <div class="modal-foot"><button class="btn" type="submit">Войти</button></div></form>
    </details>
    ${state.account && !state.demo ? '<button class="btn danger" id="logout" type="button">Завершить сеанс</button>' : ""}
  </div>`);
  bindLogin($("#manual-login", body));
  const preset = $("#demo-login", body);
  if (preset) preset.onsubmit = event => {
    event.preventDefault();
    run(event.submitter, preset, async () => {
      await connect(...demoKey(new FormData(preset).get("demo")));
      modal.close();
      openDefault();
    });
  };
  const logout = $("#logout", body);
  if (logout) logout.onclick = () => {
    state.auth = {};
    state.account = null;
    clearChat();
    modal.close();
    refresh();
  };
}

async function render() {
  const ticket = ++state.ticket;
  const [name, id] = route();
  $("#shell").classList.remove("menu-open");
  chrome(name);
  main.setAttribute("aria-busy", "true");
  // Remove the previous view before resolving asynchronous data for the next identity.
  main.innerHTML = '<p class="muted" role="status">Загрузка…</p>';
  if (!state.account && name !== "api") {
    loginPage(ticket);
    return;
  }
  const screen = screens[name];
  if (screen.allowed && !screen.allowed()) {
    put(ticket, `<section class="panel">${empty("Нужны дополнительные права", "Этот раздел доступен администратору и специалисту ИБ.", "access")}</section>`);
    return;
  }
  try {
    await screen.show(ticket, id);
  } catch (error) {
    put(ticket, `<section class="panel">${empty("Раздел недоступен", error.message, "access",
      '<button class="btn" id="retry" type="button">Повторить</button>')}</section>`);
    if (ticket === state.ticket) $("#retry").onclick = refresh;
  }
}

document.addEventListener("keydown", event => {
  if (event.key === "Escape" && $("#shell").classList.contains("menu-open")) {
    $("#shell").classList.remove("menu-open");
    $("#menu-button").setAttribute("aria-expanded", "false");
    $("#menu-button").focus();
  }
});
document.addEventListener("click", event => {
  if ($("#shell").classList.contains("menu-open") && !event.target.closest("#sidebar, #menu-button")) {
    $("#shell").classList.remove("menu-open");
    $("#menu-button").setAttribute("aria-expanded", "false");
  }
});
window.addEventListener("hashchange", render);
window.addEventListener("hub:refresh", render);

try {
  const demo = await api("/demo", {auth: {}});
  state.demo = demo.enabled;
  state.presets = demo.presets;
  if (state.demo) {
    const id = sessionStorage.getItem("raghub-demo-role");
    try {
      await connect(...demoKey(state.presets.some(item => item.id === id) ? id : "demo-admin"));
    } catch {
      await connect(...demoKey("demo-admin"));
    }
  }
  await render();
} catch (error) {
  put(state.ticket, `<section class="panel">${empty("Не удалось открыть приложение", error.message, "access")}</section>`);
}
