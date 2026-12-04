import {
  $, $$, actionNames, api, date, empty, esc, icon, isAdmin, modal, number, option,
  page, pill, put, refresh, roles, run, scopeNames, showModal, state, statusPill, toast,
} from "./ui.js";

function accessCell(person, source, grant) {
  if (person.role === "admin") return '<td><span class="muted small">Требуется роль пользователя</span></td>';
  return `<td><div class="matrix-cell" data-person="${esc(person.id)}" data-source="${esc(source.id)}">
    ${[["search", "Поиск"], ["read", "Чтение"]].map(([key, title]) => `<label><input type="checkbox" name="${key}"
      ${grant?.["can_" + key] ? "checked" : ""} ${person.active ? "" : "disabled"}
      aria-label="${esc(title + " · " + person.name + " · " + source.name)}">${title}</label>`).join("")}
  </div></td>`;
}

export async function access(ticket, sourceId) {
  const data = await api("/admin/access");
  const button = isAdmin() ? `<button type="button" class="btn primary" id="new-principal">${icon("plus")}Создать участника</button>` : "";
  const grants = new Map(data.grants.map(item => [item.principal_id + ":" + item.source_id, item]));
  const active = data.principals.filter(person => person.active);
  if (!put(ticket, `${page("Политика доступа", "Доступ задаётся к каждому источнику. Для агента действует пересечение его прав и прав пользователя.", button)}
    ${data.sources.length ? `<section class="panel panel-pad">
      <form class="form-grid" id="access-check">
        <h2>Проверить доступ</h2>
        <div class="form-grid two">
          <label class="field">Источник<select name="source_id" required>
            ${option("", "Выберите источник", "")}${data.sources.map(source => option(source.id, source.name, sourceId)).join("")}
          </select></label>
          <label class="field">Участник<select name="principal_id" required>
            ${option("", "Выберите участника", "")}${active.map(person => option(person.id, person.name + " · " + roles[person.role])).join("")}
          </select></label>
        </div>
        <label class="field" id="access-user" hidden>От имени пользователя<select name="user_id" required disabled>
          ${option("", "Выберите пользователя", "")}${active.filter(person => person.role === "user").map(person => option(person.id, person.name)).join("")}
        </select></label>
        <div><button class="btn" type="submit">Проверить</button></div>
        <p class="form-error" role="alert"></p>
        <div id="access-result" class="stack" role="status" hidden></div>
      </form>
    </section>` : ""}
    <section class="panel"><div class="panel-head"><div><h2>Матрица доступа</h2><p>Поиск даёт доступ к фрагментам, чтение открывает карточку документа.</p></div>${pill("Запрет по умолчанию", "purple")}</div>
    <div class="table-wrap">
      <table class="matrix"><thead><tr><th>Участник и роль</th>
      ${data.sources.map(source => `<th class="wrap">${esc(source.name)}</th>`).join("")}
      ${isAdmin() ? '<th><span class="sr-only">Действия</span></th>' : ""}
      </tr></thead><tbody>
      ${data.principals.map(person => `<tr>
        <td><div class="table-title"><div><strong>${esc(person.name)}</strong><small>${esc(roles[person.role])}${person.active ? "" : " · ключ отозван"}</small></div></div></td>
        ${data.sources.map(source => accessCell(person, source, grants.get(person.id + ":" + source.id))).join("")}
        ${isAdmin() ? `<td>${person.active && ![state.account.id, "admin"].includes(person.id) ? `<button type="button" class="btn ghost compact danger" data-revoke="${esc(person.id)}">Отозвать ключ</button>` : ""}</td>` : ""}
      </tr>`).join("")}
      </tbody></table>
    </div></section>`)) return;
  const clearCheck = data.sources.length ? wireAccessCheck(active) : () => {};
  $(".matrix").onchange = async event => {
    const changed = event.target;
    const cell = changed.closest(".matrix-cell");
    if (!cell) return;
    const search = $("[name=search]", cell), read = $("[name=read]", cell);
    search.disabled = read.disabled = true;
    try {
      await api("/admin/access", {method: "PUT", data: {
        principal_id: cell.dataset.person, source_id: cell.dataset.source, search: search.checked, read: read.checked,
      }});
      clearCheck();
      toast("Права обновлены");
    } catch (error) {
      changed.checked = !changed.checked;
      toast(error.message, true);
    } finally {
      search.disabled = read.disabled = false;
    }
  };
  if ($("#new-principal")) $("#new-principal").onclick = createPrincipal;
  $$("[data-revoke]").forEach(btn => {
    btn.onclick = () => revokePrincipal(data.principals.find(person => person.id === btn.dataset.revoke));
  });
}

function wireAccessCheck(people) {
  const form = $("#access-check");
  const principal = $("[name=principal_id]", form);
  const user = $("[name=user_id]", form);
  const result = $("#access-result", form);
  const peopleById = new Map(people.map(person => [person.id, person]));
  let revision = 0;
  const clear = () => {
    revision++;
    result.replaceChildren();
    result.hidden = true;
    $(".form-error", form).textContent = "";
  };
  form.onchange = () => {
    const agent = peopleById.get(principal.value)?.role === "agent";
    $("#access-user", form).hidden = !agent;
    user.disabled = !agent;
    clear();
  };
  form.onsubmit = event => {
    event.preventDefault();
    clear();
    const submitted = revision;
    const data = Object.fromEntries(new FormData(form));
    run(event.submitter, form, async () => {
      const check = await api("/admin/access/check", {method: "POST", data});
      if (submitted !== revision) return;
      result.hidden = false;
      result.innerHTML = [["search", "Поиск"], ["read", "Чтение"]].map(([action, title]) => {
        const missing = check.decisions.filter(item => item.action === action && item.decision === "deny");
        const details = missing.map(item => {
          const name = peopleById.get(item.principal_id)?.name;
          return (reasonNames[item.reason] || item.reason) + (name ? " у участника «" + name + "»" : "");
        });
        return `<div class="row"><strong>${title}</strong>${pill(check[action] ? "Разрешено" : "Недоступно", check[action] ? "green" : "red")}
          ${details.length ? `<span class="small muted">${esc(details.join(". "))}.</span>` : ""}</div>`;
      }).join("");
    });
  };
  return clear;
}

function revokePrincipal(person) {
  const body = showModal("Отозвать API-ключ", `<div class="form-grid"><p>Ключ участника «${esc(person.name)}» перестанет работать сразу.</p>
    <div class="modal-foot"><button class="btn danger" id="confirm-revoke" type="button">Отозвать</button></div></div>`);
  const btn = $("#confirm-revoke", body);
  btn.onclick = () => run(btn, null, async () => {
    await api("/admin/principals/" + encodeURIComponent(person.id), {method: "DELETE"});
    modal.close();
    toast("Ключ отозван");
    refresh();
  });
}

function createPrincipal() {
  const body = showModal("Создать участника", `<form class="form-grid">
    <label class="field">Имя<input name="name" required minlength="2" maxlength="80"></label>
    <label class="field">Роль<select name="role">${Object.entries(roles).map(([key, label]) => option(key, label, "user")).join("")}</select></label>
    <p class="form-error" role="alert"></p>
    <div class="modal-foot"><button class="btn primary" type="submit">Выпустить ключ</button></div>
  </form>`);
  const form = $("form", body);
  form.onsubmit = event => {
    event.preventDefault();
    run(event.submitter, form, async () => {
      const person = await api("/admin/principals", {method: "POST", data: Object.fromEntries(new FormData(form))});
      const keyBody = showModal("API-ключ выпущен", `<div class="form-grid">
        <p>Скопируйте ключ для «${esc(person.name)}». После закрытия он больше не отображается.</p>
        <input aria-label="Новый API-ключ" class="mono" readonly value="${esc(person.api_key)}">
        <div class="modal-foot"><button class="btn primary" id="copy-key" type="button">Скопировать</button></div>
      </div>`);
      $("#copy-key", keyBody).onclick = async () => {
        const field = $("input", keyBody);
        field.select();
        try {
          await navigator.clipboard.writeText(field.value);
          toast("Ключ скопирован");
        } catch {
          toast("Выделенный ключ можно скопировать вручную");
        }
      };
      modal.addEventListener("close", () => { if (!modal.open) modal.replaceChildren(); }, {once: true});
      refresh();
    });
  };
}

const blankRule = {name: "", pattern: "", flags: "i", action: "label", label: "REDACTED", scope: "both", priority: 100, exceptions: [], enabled: true};

function ruleEditor(rule) {
  return `<section class="panel panel-pad">
    <form class="form-grid" id="rule-editor">
      <h2>${rule.id ? "Настройки правила" : "Новое правило"}</h2>
      <div class="form-grid two">
        <label class="field">Название<input name="name" value="${esc(rule.name)}" required minlength="2" maxlength="80"></label>
        <label class="field">Этап<select name="scope">${Object.entries(scopeNames).map(([key, text]) => option(key, text, rule.scope)).join("")}</select></label>
      </div>
      <label class="field">Регулярное выражение<span class="regex-editor">
        <span class="regex-preview" aria-hidden="true"></span>
        <textarea name="pattern" rows="2" required maxlength="600" spellcheck="false">${esc(rule.pattern)}</textarea>
      </span></label>
      <div class="form-grid two">
        <label class="field">Действие<select name="action">${Object.entries(actionNames).map(([key, text]) => option(key, text, rule.action)).join("")}</select></label>
        <label class="field" id="rule-label">Метка<input class="mono" name="label" value="${esc(rule.label)}" pattern="[A-Z][A-Z0-9_]{1,39}" maxlength="40"></label>
      </div>
      <details>
        <summary>Флаги, приоритет и исключения</summary>
        <div class="form-grid">
          <div class="form-grid two">
            <label class="field">Флаги i, m, s<input class="mono" name="flags" value="${esc(rule.flags)}" maxlength="3" pattern="[ims]{0,3}"></label>
            <label class="field">Приоритет<input name="priority" type="number" min="0" max="999" value="${rule.priority}" required><small>Меньшее число применяется раньше.</small></label>
          </div>
          <label class="field">Точные исключения<textarea name="exceptions" rows="2" placeholder="По одному значению на строку">${esc(rule.exceptions.join("\n"))}</textarea></label>
        </div>
      </details>
      <p class="form-error" role="alert"></p>
      <p class="small" id="rule-warnings" role="status"></p>
      <div class="row"><label class="check-field"><input name="enabled" type="checkbox" ${rule.enabled ? "checked" : ""}> Правило включено</label>
        <span class="spacer"></span><button class="btn primary" type="submit">Сохранить</button>
      </div>
    </form>
  </section>
  <section class="panel panel-pad stack">
    <div class="row"><div><h2>Тестер выражения</h2><p class="muted small">Тестовый текст остаётся в этом сеансе.</p></div>
    <span class="spacer"></span><button class="btn" type="button" id="test-rule">${icon("search")}Проверить</button></div>
    <div class="sample">
      <div><label class="field">Исходный текст<textarea id="sample-text" rows="4" maxlength="8000">Контакт для теста: support@example.invalid</textarea></label>
      <div class="sample-highlight" id="sample-highlight" hidden></div></div>
      <div class="field"><label class="field" for="sample-result">После обработки</label><div class="sample-output" id="sample-result" aria-live="polite">Запустите проверку.</div>
      <p class="small muted" id="sample-count"></p></div>
    </div>
  </section>`;
}

function ruleData(form) {
  const fields = new FormData(form);
  return {
    name: String(fields.get("name")), pattern: String(fields.get("pattern")), flags: String(fields.get("flags")),
    action: String(fields.get("action")), label: String(fields.get("label") || "REDACTED"),
    scope: String(fields.get("scope")), priority: Number(fields.get("priority")),
    exceptions: String(fields.get("exceptions")).split("\n").map(line => line.trim()).filter(Boolean),
    enabled: fields.has("enabled"),
  };
}

function highlight(text, matches) {
  const chars = Array.from(text);
  let end = 0, output = "";
  matches.forEach(([start, stop]) => {
    output += esc(chars.slice(end, start).join("")) + "<mark>" + esc(chars.slice(start, stop).join("")) + "</mark>";
    end = stop;
  });
  return output + esc(chars.slice(end).join(""));
}

export async function rules(ticket) {
  const rules = await api("/admin/rules");
  const active = rules.find(rule => rule.id === state.ruleId) || blankRule;
  if (!put(ticket, `${page("Обфускация", "Настраивайте обработку чувствительных данных и проверяйте правила на примерах.",
    `<button class="btn primary" type="button" id="new-rule">${icon("plus")}Добавить правило</button>`)}
    <div class="rule-layout">
      <aside class="panel"><div class="panel-head"><h2>Правила</h2>${pill(number(rules.length))}</div>
      <div class="rule-list">${rules.map(rule => `<button class="rule-choice" type="button" data-rule="${esc(rule.id)}" aria-pressed="${rule.id === active.id}">
        <span>${esc(rule.name)}</span>${pill(rule.enabled ? "Вкл" : "Выкл", rule.enabled ? "green" : "")}</button>`).join("")}</div></aside>
      <div class="stack">${ruleEditor(active)}</div>
    </div>`)) return;
  $("#new-rule").onclick = () => { state.ruleId = ""; refresh(); };
  $$("[data-rule]").forEach(btn => {
    btn.onclick = () => { state.ruleId = btn.dataset.rule; refresh(); };
  });
  const form = $("#rule-editor");
  const pattern = form.elements.pattern;
  const preview = $(".regex-preview", form);
  const paint = () => {
    const tokens = pattern.value.split(/(\\[\s\S]|\{\d+(?:,\d*)?\}|[()[\]^$|?*+.])/u);
    preview.innerHTML = tokens.map((token, index) => index % 2 ? "<b>" + esc(token) + "</b>" : esc(token)).join("") + "\n";
    preview.scrollTop = pattern.scrollTop;
  };
  pattern.oninput = paint;
  pattern.onscroll = () => { preview.scrollTop = pattern.scrollTop; };
  paint();
  form.onsubmit = event => {
    event.preventDefault();
    run(event.submitter, form, async () => {
      const data = await api("/admin/rules" + (active.id ? "/" + encodeURIComponent(active.id) : ""), {
        method: active.id ? "PUT" : "POST", data: ruleData(form),
      });
      state.ruleId = data.id;
      for (const warning of data.warnings || []) toast(warning);
      toast("Правило сохранено");
      refresh();
    });
  };
  $("#test-rule").onclick = event => {
    if (!form.reportValidity()) return;
    run(event.currentTarget, form, async () => {
      const text = $("#sample-text").value;
      const result = await api("/admin/rules/test", {method: "POST", data: {rule: ruleData(form), text}});
      $("#sample-result").textContent = result.output || "⟨пусто⟩";
      $("#sample-count").textContent = "Совпадений: " + result.count;
      $("#rule-warnings").textContent = (result.warnings || []).join(" ");
      $("#sample-highlight").innerHTML = highlight(text, result.matches);
      $("#sample-highlight").hidden = !result.count;
    });
  };
}

const operationNames = {
  answer: "Ответ", search: "Поиск", document: "Документ", sources: "Список источников", catalog: "Каталог",
  authentication: "Аутентификация", authorization: "Проверка роли", "source.create": "Подключение источника",
  "source.sync": "Синхронизация", "source.schedule": "Настройка расписания", "source.schedule.check": "Проверка источника", "source.schedule.run": "Обновление по расписанию", "grant.update": "Изменение прав", "grant.check": "Проверка прав", "rule.update": "Изменение правила",
  "principal.create": "Выпуск ключа", "principal.revoke": "Отзыв ключа", feedback: "Оценка ответа",
};

const reasonNames = {separate_reader_required: "Требуется отдельная роль для чтения", explicit_grant: "Выдано право", default_deny: "Нет права", source_unavailable: "Источник недоступен", not_found: "Запись не найдена", invalid_credentials: "Нет действующего ключа", role_forbidden: "Роль не допускает операцию"};
const denies = event => event.outcome === "denied" || event.decisions.some(item => item.decision === "deny");

function auditRows(events) {
  return events.map(event => `<tr>
    <td class="nowrap">${date(event.ts)}</td>
    <td><strong>${esc(operationNames[event.operation] || event.operation)}</strong>
      ${event.query ? `<p class="muted small wrap">${esc(event.query.slice(0, 110))}</p>` : ""}</td>
    <td>${esc(event.actor_name || "—")}${event.user_name && event.user_name !== event.actor_name ? `<p class="small muted">${esc(event.user_name)}</p>` : ""}</td>
    <td>${denies(event) ? pill("Есть отказ", "red") : statusPill(event.outcome)}</td>
    <td>${number(event.hits.reduce((sum, hit) => sum + hit.count, 0))}</td>
    <td><button class="btn ghost compact" type="button" data-event="${esc(event.id)}">Детали</button></td>
  </tr>`).join("");
}

function auditDetail(event) {
  const models = [event.model, event.tokens === null ? "" : event.tokens + " токенов", event.duration_ms + " мс"].filter(Boolean);
  showModal("Событие аудита", `<div class="stack">
    <div><h3>${esc(operationNames[event.operation] || event.operation)}</h3><p class="muted small">${date(event.ts)} · ${esc(event.actor_name || "Не определён")} · ${esc(models.join(" · "))}</p></div>
    <p class="small muted wrap">Клиент: ${esc(event.client_id || "—")} · Поиск: ${esc(event.strategy || "—")} · Reranking: ${esc(event.rerank || "—")}</p>
    ${event.query ? `<p class="wrap">${esc(event.query)}</p>` : ""}
    <div><h3>Решения политики</h3>
    ${event.decisions.length ? `<ul class="detail-list">${event.decisions.map(item => `<li class="small">
      ${pill(item.decision === "allow" ? "Разрешено" : "Отказ", item.decision === "allow" ? "green" : "red")}
      ${esc(reasonNames[item.reason] || item.reason)}
      <div class="muted mono wrap">${esc([item.source_id, item.principal_id, item.action, item.rule].filter(Boolean).join(" · "))}</div>
    </li>`).join("")}</ul>` : '<p class="small muted">Нет решений по источникам.</p>'}</div>
    ${event.matches.length ? `<div><h3>Источники и фрагменты</h3><ul class="detail-list">
      ${event.matches.map(item => `<li class="small mono">${esc(item.source_id)}${item.chunk_id ? ' · #' + item.chunk_id + ' · ' + item.score + ' · ' + esc(item.strategy) : ""}</li>`).join("")}
    </ul></div>` : ""}
    ${event.hits.length ? `<div><h3>Маскирование</h3><ul class="detail-list">
      ${event.hits.map(item => `<li class="small wrap">${esc(item.rule_id + " · " + item.field + " · " + (actionNames[item.action] || item.action))} × ${item.count}</li>`).join("")}
    </ul></div>` : ""}
    ${event.feedback ? `<p class="small">Оценка: ${event.feedback === "useful" ? "Полезно" : "Не полезно"} ${esc(event.comment || "")}</p>` : ""}
  </div>`);
}

export async function audit(ticket) {
  const events = await api("/admin/audit?limit=120");
  if (!put(ticket, `${page("Журнал аудита", "Запросы к знаниям, решения политики и срабатывания правил.")}
    <section class="panel"><div class="panel-head"><h2>Последние события</h2>
      <select id="audit-filter" aria-label="Тип событий"><option value="">Все события</option><option value="request">Запросы</option><option value="deny">Отказы</option><option value="mask">Маскирование</option></select>
    </div><div class="table-wrap"><table><thead><tr>
      <th>Время</th><th>Операция</th><th>Участник</th><th>Результат</th><th>Маски</th><th><span class="sr-only">Детали</span></th>
    </tr></thead><tbody id="audit-rows"></tbody></table></div></section>`)) return;
  const filter = $("#audit-filter");
  const rows = $("#audit-rows");
  function draw() {
    const filtered = events.filter(event => {
      if (filter.value === "deny") return denies(event);
      if (filter.value === "mask") return event.hits.length;
      if (filter.value === "request") return ["answer", "search", "document", "catalog", "sources"].includes(event.operation);
      return true;
    });
    rows.innerHTML = auditRows(filtered) || `<tr><td colspan="6">${empty("Событий нет", "Новые запросы появятся в журнале после обработки.", "audit")}</td></tr>`;
  }
  filter.onchange = draw;
  rows.onclick = event => {
    const id = event.target.closest("[data-event]")?.dataset.event;
    if (id) auditDetail(events.find(item => item.id === id));
  };
  draw();
}
