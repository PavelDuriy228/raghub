export const $ = (selector, root = document) => root.querySelector(selector);
export const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
export const main = $("#main");
export const modal = $("#modal");

export const state = {
  demo: false, presets: [], account: null, auth: {}, ticket: 0,
  period: 7, ranking: "sources", ruleId: "email", messages: [],
  chatRole: "demo-engineer", chatGeneration: 0, chatSource: "", chatPending: false,
};

const paths = {
  overview: '<rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/><rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/>',
  chat: '<path d="M21 11.5a8.4 8.4 0 0 1-8.8 8.1H4l1.5-3.4a7.7 7.7 0 0 1-1.6-4.7 8.6 8.6 0 0 1 17.1 0Z"/><path d="M8.5 11.5h.01m3.7 0h.01m3.7 0h.01" stroke-width="2.7"/>',
  sources: '<ellipse cx="12" cy="5.5" rx="8" ry="3"/><path d="M4 5.5v13c0 1.7 3.6 3 8 3s8-1.3 8-3v-13M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/>',
  catalog: '<path d="M4 19V5a1 1 0 0 1 1-1h5l2 2h7a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1Z"/><path d="M8 11h8m-8 4h6"/>',
  access: '<path d="M12 22s7-3.5 7-10.5V5l-7-3-7 3v6.5C5 18.5 12 22 12 22Z"/><path d="m9 12 2 2 4-4"/>',
  rules: '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 1 1 8 0v3m-4 5v2"/>',
  audit: '<path d="M8 4H5v17h14V4h-3M8 3h8v4H8zM8 11h8m-8 4h8"/>',
  code: '<path d="m8 6-6 6 6 6m8-12 6 6-6 6m-2-15-4 18"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  check: '<path d="m5 12 4 4L19 6"/>',
  chevron: '<path d="m9 18 6-6-6-6"/>',
  down: '<path d="m6 9 6 6 6-6"/>',
  menu: '<path d="M4 6h16M4 12h16M4 18h16"/>',
  close: '<path d="m6 6 12 12M18 6 6 18"/>',
  sync: '<path d="M20 6v5h-5M4 18v-5h5m-4.8-2a8 8 0 0 1 13.5-4.9L20 9M4 15l2.3 2.9A8 8 0 0 0 19.8 13"/>',
  yandex_disk: '<path d="M4 7h16v12H4zM7 7V4h10v3M7 15h10"/>',
  github: '<circle cx="6" cy="5" r="2"/><circle cx="6" cy="19" r="2"/><circle cx="18" cy="7" r="2"/><path d="M6 7v10M18 9v1a5 5 0 0 1-5 5H6"/>',
  upload: '<path d="M4 20h16v-6h-4l-2 2h-4l-2-2H4zM12 3v9m-4-5 4-4 4 4"/>',
  search: '<circle cx="10.5" cy="10.5" r="5.5"/><path d="m15 15 4 4"/>',
  clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7v5l3 2"/>',
  send: '<path d="m3 11 18-8-7 18-3-8-8-2Zm8 2 10-10"/>',
  spark: '<path d="m12 3 2.3 6.7L21 12l-6.7 2.3L12 21l-2.3-6.7L3 12l6.7-2.3L12 3Zm7 .5v4m-2-2h4"/>',
  link: '<path d="M14 3h7v7m0-7L10 14m9-1v7H4V5h7"/>',
  user: '<circle cx="12" cy="7.5" r="3.5"/><path d="M4.5 21v-2a5 5 0 0 1 5-5h5a5 5 0 0 1 5 5v2"/>',
  key: '<circle cx="8" cy="12" r="4"/><path d="M12 12h9m-2 0v3m-3-3v2"/>',
};

export function icon(name) {
  return `<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths[name] || paths.catalog}</svg>`;
}

export function esc(value = "") {
  return String(value ?? "").replace(/[&<>"']/g, char => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
}

export const kinds = {notion: "Notion", yandex_disk: "Яндекс Диск", github: "GitHub", jira: "Jira", confluence: "Confluence", gitlab: "GitLab", internal_api: "Внутренний API", upload: "Файлы"};
export const roles = {admin: "Администратор", owner: "Владелец знаний", security: "Специалист ИБ", agent: "Агент", user: "Пользователь"};
export const scopeNames = {both: "Индекс и выдача", index: "Индекс", response: "Выдача"};
export const actionNames = {label: "Замена меткой", last4: "Последние 4 символа", remove: "Удаление", hash: "Хеширование"};
export const isAdmin = () => state.account?.role === "admin";
export const canManage = () => ["admin", "owner"].includes(state.account?.role);
export const canAudit = () => ["admin", "security"].includes(state.account?.role);

export function number(value) {
  return new Intl.NumberFormat("ru-RU").format(value);
}

export function date(value, time = true) {
  if (!value) return "—";
  const options = {day: "numeric", month: "short"};
  if (time) Object.assign(options, {hour: "2-digit", minute: "2-digit"});
  return new Intl.DateTimeFormat("ru-RU", options).format(new Date(value));
}

export function sourceIcon(kind) {
  return `<span class="source-icon ${esc(kind)}">${icon(kind)}</span>`;
}

export function pill(text, tone = "", showDot = false) {
  return `<span class="pill ${tone}">${showDot ? '<i class="dot" aria-hidden="true"></i>' : ""}${esc(text)}</span>`;
}

export function statusPill(status) {
  const info = {
    ready: ["Готов", "green"], empty: ["Нет документов", "amber"], new: ["Не подключён", ""], syncing: ["Синхронизация", "amber"],
    error: ["Ошибка", "red"], ok: ["Успешно", "green"], answered: ["Ответ", "green"],
    no_answer: ["Нет ответа", "amber"], no_results: ["Нет результатов", "amber"], denied: ["Отказ", "red"],
  };
  const [label, tone] = info[status] || [status, ""];
  return pill(label, tone, true);
}

export function page(title, subtitle, actions = "") {
  return `<div class="page-head"><div><h1>${esc(title)}</h1>${subtitle ? '<p>' + esc(subtitle) + '</p>' : ""}</div>${actions ? '<div class="actions">' + actions + '</div>' : ""}</div>`;
}

export function empty(title, text, glyph = "catalog", action = "") {
  return `<div class="empty"><span class="tile-icon">${icon(glyph)}</span><h3>${esc(title)}</h3><p class="muted">${esc(text)}</p>${action}</div>`;
}

export function option(value, label, selected) {
  return `<option value="${esc(value)}" ${value === selected ? "selected" : ""}>${esc(label)}</option>`;
}

export function safeHref(value) {
  if (/^\/#document\/[0-9a-f]{32}$/.test(value)) return value;
  try {
    const url = new URL(value);
    if (["https:", "http:"].includes(url.protocol)) return url.href;
  } catch {
    return "";
  }
  return "";
}

export async function api(path, {method = "GET", data, auth = state.auth, form} = {}) {
  const headers = {};
  headers["X-Client-Id"] = "raghub-web";
  if (auth?.key) headers["X-API-Key"] = auth.key;
  if (auth?.userKey) headers["X-User-Key"] = auth.userKey;
  if (data !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch('/api/v1' + path, {method, headers, body: form || (data === undefined ? undefined : JSON.stringify(data))});
  if (res.status === 204) return null;
  const result = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(typeof result.detail === "string" ? result.detail : "Запрос не выполнен (" + res.status + ").");
    err.status = res.status;
    throw err;
  }
  return result;
}

export function toast(text, error = false) {
  const item = document.createElement("div");
  item.className = "toast" + (error ? " error" : "");
  item.textContent = text;
  $("#toasts").append(item);
  setTimeout(() => item.remove(), 3900);
}

export function put(ticket, html) {
  if (ticket !== state.ticket) return false;
  main.innerHTML = html;
  main.setAttribute("aria-busy", "false");
  return true;
}

export function showModal(title, html) {
  modal.innerHTML = `<div class="modal-head"><h2 id="modal-title">${esc(title)}</h2><button class="btn ghost icon-only" aria-label="Закрыть" type="button" data-close>${icon("close")}</button></div><div class="modal-content">${html}</div>`;
  modal.setAttribute("aria-labelledby", "modal-title");
  $("[data-close]", modal).onclick = () => modal.close();
  if (!modal.open) modal.showModal();
  return $(".modal-content", modal);
}

export function refresh() {
  window.dispatchEvent(new Event("hub:refresh"));
}

export async function run(buttonElement, form, work) {
  const message = form ? $(".form-error", form) : null;
  if (message) message.textContent = "";
  if (buttonElement) buttonElement.disabled = true;
  try {
    return await work();
  } catch (error) {
    if (message) message.textContent = error.message;
    else toast(error.message, true);
  } finally {
    if (buttonElement) buttonElement.disabled = false;
  }
}
