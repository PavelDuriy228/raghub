import {
  $, $$, api, canAudit, canManage, date, empty, esc, icon, kinds, number, option,
  page, pill, put, refresh, run, showModal, modal, sourceIcon, state, statusPill, toast,
} from "./ui.js";
import {driveFields, wireDriveFields} from "./yandex-disk.js";

const descriptions = {
  notion: "Страницы Notion напрямую: текст, вложенные блоки, таблицы и ссылки",
  yandex_disk: "Файлы на Яндекс Диске: вход через Яндекс, пути и публичные ссылки",
  github: "Документация и файлы из ветки репозитория",
  jira: "Задачи Jira Cloud или Data Center по запросу JQL",
  confluence: "Страницы пространства Confluence Cloud или Data Center",
  gitlab: "Документация GitLab.com или собственного GitLab",
  internal_api: "Документы из JSON API с настройкой полей и пагинацией",
  upload: "Загрузка PDF, DOCX, Markdown, TXT и HTML",
};
const MAX_UPLOAD_FILES = 50;
const UPLOAD_BATCH_SIZE = 5;
const MAX_UPLOAD_BYTES = 5 * 1024 * 1024;
const MIN_REFRESH_INTERVAL_MINUTES = 60;

function sourceRows(sources, actions) {
  return sources.map(item => `
    <tr>
      <td><div class="table-title">${sourceIcon(item.kind)}
        <div><strong class="wrap">${esc(item.name)}</strong><small>${esc(kinds[item.kind])}${item.fixture ? " · Демо" : ""}</small></div>
      </div></td>
      <td>${statusPill(item.status)}${item.detail ? '<p class="small muted wrap">' + esc(item.detail) + '</p>' : ""}
        ${item.warning ? '<p class="small wrap">' + esc(item.warning) + '</p>' : ""}
        ${item.schedule?.check_error ? '<p class="small muted wrap">Ошибка проверки. ' + esc(item.schedule.check_error) + '</p>' : ""}
        ${item.status === "error" && item.last_sync ? '<p class="small muted">Доступен последний успешный индекс</p>' : ""}</td>
      <td>${number(item.documents)}</td>
      <td>${number(item.chunks)}</td>
      <td class="nowrap">${date(item.last_sync)}${item.schedule ? `
        ${item.schedule.last_checked ? `<small>Проверен ${date(item.schedule.last_checked)}</small>` : ""}
        <small>Проверка ${date(item.schedule.next_run)}</small>
        ${item.schedule.next_refresh ? `<small>Обновление ${date(item.schedule.next_refresh)}</small>` : ""}
      ` : ""}</td>
      ${actions ? `<td><div class="actions">
        ${item.manageable ? `<button class="btn compact" type="button" data-sync="${esc(item.id)}">
          ${icon(item.kind === "upload" && !item.fixture ? "upload" : "sync")}
          ${item.kind === "upload" && !item.fixture ? "Загрузить" : "Синхронизировать"}
        </button>` : ""}
        ${item.manageable && item.kind !== "upload" ? `<button class="btn ghost compact" type="button" data-schedule="${esc(item.id)}">Расписание</button>` : ""}
        ${canAudit() ? `<a class="btn ghost compact" href="#access/${encodeURIComponent(item.id)}" aria-label="Права доступа к источнику ${esc(item.name)}">Права</a>` : ""}
      </div></td>` : ""}
    </tr>`).join("");
}

function sourceTable(sources, actions = false) {
  if (!sources.length) return empty("Источников пока нет", "Подключите источник или запросите право доступа.", "sources");
  return `<div class="table-wrap"><table aria-label="Источники знаний"><thead><tr>
    <th>Источник</th><th>Статус</th><th>Документы</th><th>Фрагменты</th><th>Последняя синхронизация</th>
    ${actions ? '<th><span class="sr-only">Действия</span></th>' : ""}
  </tr></thead><tbody>${sourceRows(sources, actions)}</tbody></table></div>`;
}

const connectButton = () => `<button class="btn primary" type="button" id="new-source">${icon("plus")}Подключить источник</button>`;

function metric(title, value, note, glyph, tone = "") {
  return `<div class="panel metric"><div class="metric-top"><span>${title}</span><span class="tile-icon ${tone}">${icon(glyph)}</span></div>
    <div class="metric-value">${number(value)}</div><p class="metric-foot">${note}</p></div>`;
}

function activityChart(series) {
  const width = 620, baseline = 155, top = 14;
  const max = Math.max(1, ...series.flatMap(item => [item.requests, item.denials, item.masks]));
  const group = (width - 30) / Math.max(1, series.length);
  const barWidth = Math.max(2, Math.min(20, group / 4));
  const colors = {requests: "#101114", denials: "#b3231b", masks: "#a9adb5"};
  return `<figure class="chart"><svg role="img" aria-label="Запросы, отказы и маскирование по дням" viewBox="0 0 ${width} 195">
    ${series.map((item, index) => {
      const x = 15 + index * group + group / 2;
      const bars = Object.entries(colors).map(([key, color], offset) => {
        const height = item[key] / max * (baseline - top);
        return `<rect x="${x + (offset - 1.5) * (barWidth + 2)}" y="${baseline - height}" width="${barWidth}" height="${height}" rx="3" fill="${color}"><title>${item.date}: ${item[key]}</title></rect>`;
      }).join("");
      const label = series.length <= 8 || index % Math.ceil(series.length / 7) === 0;
      return bars + (label ? `<text x="${x}" y="180" text-anchor="middle">${item.date.slice(8)}.${item.date.slice(5, 7)}</text>` : "");
    }).join("")}
  </svg><figcaption class="legend"><span><i></i>Запросы</span><span><i class="amber"></i>Отказы</span><span><i class="green"></i>Маскирование</span></figcaption></figure>`;
}

function rankingPanel(metrics) {
  const options = {sources: ["Источники", "Источники по запросам"], agents: ["Агенты", "Запросы по агентам"], users: ["Пользователи", "Запросы по пользователям"]};
  const items = metrics[state.ranking];
  const total = Math.max(1, ...items.map(item => item.count));
  return `<div class="panel-head"><div><h2>${options[state.ranking][1]}</h2><p>За выбранный период</p></div></div>
  <div class="bars"><div class="segmented" aria-label="Группа показателей">
    ${Object.entries(options).map(([key, [tab]]) => `<button type="button" data-ranking="${key}" aria-pressed="${key === state.ranking}">${tab}</button>`).join("")}
  </div>
  ${items.length ? items.map(item => `<div class="bar-row"><strong>${esc(item.name)}</strong><small>${number(item.count)}</small>
    <progress max="${total}" value="${item.count}" aria-label="${esc(item.name)}"></progress></div>`).join("") : '<p class="muted small">За этот период данных нет.</p>'}
  </div>`;
}

export async function overview(ticket) {
  const [metrics, sources] = await Promise.all([
    api("/admin/dashboard?days=" + state.period), canManage() ? api("/admin/sources") : Promise.resolve([]),
  ]);
  const actions = `<select id="period" aria-label="Период">${[7, 14, 30].map(days => option(days, days + " дней", state.period)).join("")}</select>${canManage() ? connectButton() : ""}`;
  const shown = put(ticket, `
    ${page("Мониторинг", "Использование корпоративных знаний и состояние источников.", actions)}
    <div class="stack">
      <div class="kpis">
        ${metric("Запросы", metrics.requests, "За выбранный период", "chat")}
        ${metric("Документы в индексе", metrics.documents, number(metrics.chunks) + " фрагментов", "catalog", "blue")}
        ${metric("Отказы в доступе", metrics.denials, Math.round(metrics.denial_rate * 100) + "% запросов к знаниям затронуто", "access", "amber")}
        ${metric("Маскирование", metrics.masks, "Срабатывания правил", "rules", "green")}
      </div>
      <div class="dashboard-grid">
        <section class="panel">
          <div class="panel-head"><div><h2>Активность</h2><p>Динамика за ${state.period} дней</p></div>${pill(metrics.avg_ms + " мс в среднем")}</div>
          ${activityChart(metrics.series)}
        </section>
        <section class="panel leaderboard" id="ranking">${rankingPanel(metrics)}</section>
      </div>
      <div class="split">
        <section class="panel panel-pad stack"><h2>Популярные темы</h2><p class="small muted">Ключевые слова поисковых запросов, без автоматической группировки синонимов.</p>
          ${metrics.top_topics.length ? `<ul class="detail-list">${metrics.top_topics.map(item => `<li>${esc(item.name)} · ${number(item.count)}</li>`).join("")}</ul>` : '<p class="small muted">Пока нет запросов.</p>'}
        </section>
        <section class="panel panel-pad stack"><h2>Вопросы без ответа</h2>
          ${metrics.unanswered_questions.length ? `<ul class="detail-list">${metrics.unanswered_questions.map(item => `<li class="wrap">${esc(item.query)} · ${number(item.count)}</li>`).join("")}</ul>` : '<p class="small muted">За период таких вопросов нет.</p>'}
        </section>
      </div>
      <section class="panel panel-pad stack"><h2>Популярные документы</h2>
        ${metrics.top_documents.length ? `<ul class="detail-list">${metrics.top_documents.map(item => `<li>${esc(item.name)} · ${number(item.count)}</li>`).join("")}</ul>` : '<p class="small muted">Нет данных за период.</p>'}
        <p class="small muted">Уникальных агентов: ${number(metrics.unique_agents)} · пользователей: ${number(metrics.unique_users)} · средняя релевантность: ${metrics.avg_relevance ?? "—"}</p>
        ${metrics.denial_reasons.length ? `<p class="small muted">Причины отказов: ${metrics.denial_reasons.map(item => esc(item.reason) + " (" + number(item.count) + ")").join(", ")}</p>` : ""}
      </section>
      ${canManage() ? `<section class="panel">
        <div class="panel-head"><div><h2>Источники знаний</h2><p>Состояние синхронизации и размер индекса</p></div>
        <a class="btn ghost compact" href="#sources">Все источники</a></div>
        ${sourceTable(sources)}
      </section>` : ""}
      <section class="panel">
        <div class="panel-head"><div><h2>Качество ответов</h2><p>Результаты ассистента за выбранный период</p></div><a class="btn ghost compact" href="#audit">Журнал событий</a></div>
        <div class="table-wrap"><table><thead><tr><th>Ответы с цитатами</th><th>Без ответа</th><th>Полезно</th><th>Не полезно</th></tr></thead>
        <tbody><tr><td>${number(metrics.cited)} из ${number(metrics.answers)}</td><td>${number(metrics.no_answer)}</td>
        <td>${number(metrics.feedback.useful || 0)}</td><td>${number(metrics.feedback.not_useful || 0)}</td></tr></tbody></table></div>
      </section>
    </div>`);
  if (!shown) return;
  $("#period").onchange = event => {
    state.period = Number(event.target.value);
    refresh();
  };
  $("#ranking").onclick = event => {
    const target = event.target.closest("[data-ranking]");
    if (target) {
      state.ranking = target.dataset.ranking;
      $("#ranking").innerHTML = rankingPanel(metrics);
      $('[data-ranking="' + state.ranking + '"]').focus();
    }
  };
  if ($("#new-source")) $("#new-source").onclick = wizard;
}

export async function sources(ticket) {
  const items = await api(canManage() ? "/admin/sources" : "/sources");
  if (!put(ticket, `${page("Источники", "Подключайте документы и обновляйте индекс знаний.", canManage() ? connectButton() : "")}
    <section class="panel"><div class="panel-head"><div><h2>Подключения</h2><p>${items.length} в текущем рабочем пространстве</p></div></div>
    ${sourceTable(items, canManage() || canAudit())}</section>`)) return;
  if ($("#new-source")) $("#new-source").onclick = wizard;
  $$("[data-schedule]").forEach(btn => {
    btn.onclick = () => scheduleSource(items.find(item => item.id === btn.dataset.schedule));
  });
  $$("[data-sync]").forEach(btn => {
    btn.onclick = () => syncSource(items.find(item => item.id === btn.dataset.sync), btn);
  });
}

function connectorFields(kind) {
  if (kind === "notion") return `<label class="field">Ссылки или ID страниц Notion<textarea name="documents" rows="3" required placeholder="https://www.notion.so/Название-0123456789abcdef0123456789abcdef"></textarea><small>До 12 страниц, по одной на строку. Предоставьте интеграции доступ к каждой выбранной странице. Дочерние страницы выбираются отдельно.</small></label>
    <label class="field">Токен интеграции Notion<input name="token" type="password" autocomplete="off" required maxlength="4096"></label>`;
  if (kind === "yandex_disk") return driveFields(true);
  if (["jira", "confluence", "gitlab", "internal_api"].includes(kind)) return enterpriseFields(kind);
  if (kind === "github") return `<div class="form-grid two">
    <label class="field">Репозиторий<input name="repository" placeholder="owner/repository" required maxlength="200"></label>
    <label class="field">Ветка, тег или SHA<input name="ref" placeholder="Ветка по умолчанию" maxlength="150"></label>
  </div><label class="field">Токен GitHub<input name="token" type="password" autocomplete="off" placeholder="Для закрытого репозитория"></label>`;
  return uploadField();
}

function enterpriseFields(kind) {
  const atlassian = ["jira", "confluence"].includes(kind);
  const server = `<label class="field">${kind === "internal_api" ? "URL JSON API" : "Адрес сервера"}
    <input name="base_url" type="url" required maxlength="2048" ${kind === "gitlab" ? 'value="https://gitlab.com"' : ""}
      placeholder="${kind === "jira" ? "https://team.atlassian.net" : kind === "confluence" ? "https://team.atlassian.net/wiki" : "https://api.company.ru/knowledge"}">
    <small>Для корпоративного сервера добавьте его origin (схема, хост, порт) в RAGHUB_CONNECTOR_ORIGINS в .env.</small>
  </label>`;
  const identity = atlassian ? `<div class="form-grid two">
    <label class="field">Версия<select name="edition"><option value="cloud">Cloud</option><option value="server">Server / Data Center</option></select></label>
    <label class="field">E-mail / логин<input name="username" maxlength="254" autocomplete="off"><small>Для Cloud обязателен e-mail. Для Data Center с PAT оставьте пустым.</small></label>
  </div>` : kind === "internal_api" ? `<div class="form-grid two">
    <label class="field">Авторизация<select name="auth_mode"><option value="bearer">Bearer-токен</option><option value="basic">Basic (логин и пароль/токен)</option><option value="none">Без авторизации</option></select></label>
    <label class="field">Логин для Basic<input name="username" maxlength="254" autocomplete="off"></label>
  </div>` : "";
  const limit = `<label class="field">Максимум документов<input name="max_documents" type="number" min="1" max="1000" value="200" required>
    <small>При превышении синхронизация остановится; прежний индекс сохранится. Сузьте выборку или увеличьте максимум.</small></label>`;
  let selection = "";
  if (kind === "jira") selection = `<label class="field">JQL<textarea name="jql" maxlength="2000" required placeholder="project = SUPPORT ORDER BY key"></textarea>
    <small>Загружаются заголовок, описание, статус, тип, приоритет и метки задач.</small></label>`;
  if (kind === "confluence") selection = `<div class="form-grid two">
    <label class="field">Ключ / ID пространства<input name="space" maxlength="128" placeholder="KNOWLEDGE"></label>
    <label class="field">Или ID страниц<textarea name="documents" rows="2" placeholder="123456
123457"></textarea><small>До 12 ID, по одному на строку. Если указаны, импортируются только эти страницы.</small></label>
  </div><div class="row">
    <label class="check-field"><input name="include_blogs" type="checkbox" checked> Блоги пространства</label>
    <label class="check-field"><input name="include_comments" type="checkbox" checked> Комментарии и ответы</label>
    <label class="check-field"><input name="include_labels" type="checkbox" checked> Метки</label>
  </div><p class="small muted">При выборе отдельных ID импортируются только страницы. Комментарии включаются в текст родительского документа.</p>`;
  if (kind === "gitlab") selection = `<div class="form-grid two">
    <label class="field">Проект<input name="repository" maxlength="150" required placeholder="group/subgroup/project или ID"></label>
    <label class="field">Ветка, тег или SHA<input name="ref" maxlength="150" placeholder="Ветка по умолчанию"></label>
  </div><p class="small muted">До 30 текстовых файлов по 256 КБ, с приоритетом README. Ссылки закреплены за коммитом.</p>`;
  if (kind === "internal_api") selection = `<p class="small muted wrap">GET возвращает JSON: {"items":[{"id":"1","title":"Регламент","text":"Текст","url":"https://…"}],"next":null}.</p>
    <details><summary>Сопоставление полей JSON</summary><div class="form-grid two">
      ${[["items_path","Путь к массиву","items"],["id_field","ID документа","id"],["title_field","Заголовок","title"],
         ["text_field","Текст","text"],["url_field","Ссылка (необязательно)","url"],["next_field","Следующая страница (необязательно)","next"]]
        .map(([name,label,value]) => `<label class="field">${label}<input name="${name}" value="${value}" maxlength="150"></label>`).join("")}
      <label class="field">Формат текста<select name="text_format"><option value="text">Текст / Markdown</option><option value="html">HTML</option></select></label>
      <p class="small muted">Вложенные поля: data.documents, content.body. Массив в корне: $. next — URL следующей страницы того же сервера или null.</p>
    </div></details>`;
  return server + identity + selection + (kind === "gitlab" ? "" : limit) + `<label class="field">${kind === "gitlab" ? "Personal / Project Access Token" : "API-токен / пароль для Basic"}
    <input name="token" type="password" autocomplete="off" ${atlassian ? "required" : ""} maxlength="4096">
    <small>${kind === "gitlab" ? "Scope read_api. Для публичного проекта можно оставить пустым." : "Только для этой проверки/синхронизации, в базе не сохраняется."}</small></label>`;
}

function uploadField() {
  return `<label class="field">Файлы<input required name="files" type="file" multiple accept=".pdf,.docx,.md,.txt,.html,.htm">
    <small>До ${MAX_UPLOAD_FILES} файлов, не более 5 МБ на файл. Изменённый файл с тем же именем обновляет документ.</small></label>
    <p class="small muted" data-upload-progress role="status" hidden></p>`;
}

function sourceConfig(form, kind) {
  const fields = new FormData(form);
  const data = {kind, name: String(fields.get("name") || "")};
  if (["yandex_disk", "notion"].includes(kind)) {
    data.document_ids = String(fields.get("documents") || "").split(/\n+/).map(value => value.trim()).filter(Boolean);
  }
  if (kind === "github") {
    data.repository = String(fields.get("repository")).trim().replace(/^https:\/\/github\.com\//, "").replace(/\/$/, "");
    data.ref = String(fields.get("ref"));
  }
  if (["jira", "confluence", "gitlab", "internal_api"].includes(kind)) {
    data.base_url = String(fields.get("base_url") || "").trim();
    if (kind === "gitlab") {
      data.repository = String(fields.get("repository") || "").trim();
      data.ref = String(fields.get("ref") || "").trim();
    } else {
      data.username = String(fields.get("username") || "").trim();
      data.max_documents = Number(fields.get("max_documents") || 200);
    }
    if (["jira", "confluence"].includes(kind)) data.edition = String(fields.get("edition") || "cloud");
    if (kind === "jira") data.jql = String(fields.get("jql") || "").trim();
    if (kind === "confluence") {
      for (const key of ["include_blogs", "include_comments", "include_labels"]) data[key] = fields.has(key);
      data.space = String(fields.get("space") || "").trim();
      data.document_ids = String(fields.get("documents") || "").split(/\n+/).map(value => value.trim()).filter(Boolean);
    }
    if (kind === "internal_api") {
      for (const field of ["auth_mode", "items_path", "id_field", "title_field", "text_field", "url_field", "next_field", "text_format"])
        data[field] = String(fields.get(field) || "").trim();
    }
  }
  return {data, token: String(fields.get("token") || "")};
}

function uploadFiles(form) {
  const files = [...$("[name=files]", form).files];
  if (!files.length || files.length > MAX_UPLOAD_FILES) {
    throw new Error("Выберите от 1 до " + MAX_UPLOAD_FILES + " файлов.");
  }
  if (new Set(files.map(file => file.name)).size !== files.length) {
    throw new Error("Выберите файлы с разными именами.");
  }
  const invalid = files.find(file => !file.size || file.size > MAX_UPLOAD_BYTES || !/\.(pdf|docx|md|txt|html?)$/i.test(file.name));
  if (invalid) throw new Error("Проверьте размер и формат файла «" + invalid.name + "».");
  return files;
}

async function importSource(id, kind, form, files) {
  const path = "/admin/sources/" + encodeURIComponent(id);
  if (kind !== "upload") {
    const token = String(new FormData(form).get("token") || "");
    return api(path + "/sync", {method: "POST", data: {token}});
  }
  const field = $("[name=files]", form);
  const progress = $("[data-upload-progress]", form);
  progress.hidden = false;
  field.disabled = true;
  let uploaded = 0;
  let result;
  try {
    while (uploaded < files.length) {
      if (!modal.open || !form.isConnected) return null;
      progress.textContent = `Загружено ${uploaded} из ${files.length}`;
      const batch = files.slice(uploaded, uploaded + UPLOAD_BATCH_SIZE);
      const uploads = new FormData();
      batch.forEach(file => uploads.append("files", file));
      result = await api(path + "/upload", {method: "POST", form: uploads});
      uploaded += batch.length;
    }
    return result;
  } catch (error) {
    const last = Math.min(uploaded + UPLOAD_BATCH_SIZE, files.length);
    progress.textContent += `. Проверьте файлы ${uploaded + 1}–${last} и повторите загрузку.`;
    refresh();
    throw error;
  } finally {
    field.disabled = false;
  }
}

function wizard() {
  const first = () => {
    const body = showModal("Подключить источник", `<form id="source-choice" class="form-grid">
      <p class="muted">Выберите, откуда загрузить знания.</p>
      <div class="choice-grid">
        ${Object.entries(kinds).map(([kind, label], index) => `<label class="source-choice">${sourceIcon(kind)}
          <span class="source-label"><strong>${label}</strong><small>${descriptions[kind]}</small></span>
          <input type="radio" name="kind" value="${kind}" ${index === 0 ? "checked" : ""}></label>`).join("")}
      </div>
      <div class="modal-foot"><button class="btn primary" type="submit">К настройкам</button></div>
    </form>`);
    $("form", body).onsubmit = event => {
      event.preventDefault();
      configure(new FormData(event.currentTarget).get("kind"));
    };
  };
  const configure = kind => {
    let connected = null;
    let selectedSchedule = null;
    const body = showModal("Настроить " + kinds[kind], `<form class="form-grid" id="source-config">
      <label class="field">Название источника<input name="name" required minlength="2" maxlength="100" placeholder="Например, Регламенты поддержки"></label>
      ${connectorFields(kind)}
      ${kind !== "upload" ? scheduleFields() : ""}
      <p class="form-error" role="alert"></p><p id="check-result" class="small muted" aria-live="polite"></p>
      <div class="modal-foot">
        <button class="btn ghost" type="button" id="source-back">Назад</button>
        ${kind === "upload" ? "" : '<button class="btn" type="button" id="source-check">Проверить</button>'}
        <button class="btn primary" type="submit">Подключить и загрузить</button>
      </div>
    </form>`);
    const form = $("form", body);
    if (kind === "yandex_disk") wireDriveFields(form);
    $("#source-back", form).onclick = first;
    const check = $("#source-check", form);
    if (check) check.onclick = () => {
      if (!form.reportValidity()) return;
      const {data, token} = sourceConfig(form, kind);
      $("#check-result", form).textContent = "";
      run(check, form, async () => {
        const result = await api("/admin/sources/check", {method: "POST", data: {...data, token}});
        $("#check-result", form).textContent = result.documents ? "Соединение установлено. Документов: " + result.documents : "Соединение установлено, но подходящие документы не найдены. Проверьте выборку и форматы файлов.";
      });
    };
    form.onsubmit = event => {
      event.preventDefault();
      const submit = event.submitter;
      run(submit, form, async () => {
        const files = kind === "upload" ? uploadFiles(form) : null;
        selectedSchedule = scheduleConfig(form);
        if (!connected) {
          connected = await api("/admin/sources", {method: "POST", data: sourceConfig(form, kind).data});
          $("input[name=name]", form).readOnly = true;
          $$("textarea, input:not([name=token]):not([name=files]):not([name=interval_minutes]):not([name=refresh_interval_minutes]):not([name=token_env])", form).forEach(field => { field.readOnly = true; });
          $$("select", form).forEach(field => { field.disabled = true; });
          if (check) check.disabled = true;
          $("#source-back", form).disabled = true;
          submit.textContent = "Повторить загрузку";
          refresh();
        }
        const result = await importSource(connected.id, kind, form, files);
        if (!result || !modal.open || !form.isConnected) {
          refresh();
          return;
        }
        if (selectedSchedule?.interval_minutes) {
          await api("/admin/sources/" + encodeURIComponent(connected.id) + "/schedule", {method: "PUT", data: selectedSchedule});
        }
        location.hash = "#sources";
        refresh();
        const done = showModal("Источник подключён", `<div class="stack">
          <p>Документов в индексе: ${number(result.documents)}.</p>
          <p>${result.documents ? "Перед вопросами выдайте права поиска и чтения и агенту, и пользователю. У них должны быть разрешения на один и тот же источник." : "Подходящие документы не найдены. Проверьте выборку и поддерживаемые форматы."}</p>
          <div class="modal-foot">${canAudit() ? `<a class="btn primary" id="source-access" href="#access/${encodeURIComponent(connected.id)}">Настроить права доступа</a>` : '<p class="small muted">Попросите администратора выдать агенту и пользователю доступ к этому источнику.</p>'}
          <button class="btn" type="button" id="source-done">К источникам</button></div>
        </div>`);
        $("#source-done", done).onclick = () => modal.close();
        if ($("#source-access", done)) $("#source-access", done).onclick = () => modal.close();
      });
    };
  };
  first();
}

function syncSource(item, button) {
  const runImport = async form => {
    const kind = item.fixture ? "fixture" : item.kind;
    const files = kind === "upload" ? uploadFiles(form) : null;
    const result = await importSource(item.id, kind, form, files);
    if (result) toast("Индекс обновлён. Документов: " + result.documents);
    refresh();
  };
  if (item.fixture) return run(button, null, () => runImport(document.createElement("form")));
  const body = showModal("Обновить источник", `<form class="form-grid">
    <p class="muted">${esc(item.name)}</p>
    ${syncFields(item.kind)}
    <p class="form-error" role="alert"></p>
    <div class="modal-foot"><button class="btn primary" type="submit">Обновить индекс</button></div>
  </form>`);
  const form = $("form", body);
  if (item.kind === "yandex_disk") wireDriveFields(form);
  form.onsubmit = event => {
    event.preventDefault();
    run(event.submitter, form, async () => {
      await runImport(form);
      if (form.isConnected && modal.open) modal.close();
    });
  };
}

function syncFields(kind) {
  if (kind === "yandex_disk") return driveFields();
  if (kind === "upload") return uploadField();
  return `<label class="field">Токен доступа
    <input type="password" name="token" autocomplete="off" >
    <small>${kind === "github" ? "Можно оставить пустым для публичного репозитория." : "API-токен или пароль для Basic, использованные при подключении. Для открытого API токен не нужен."}</small>
  </label>`;
}

function scheduleFields(schedule = null) {
  return `<fieldset class="form-grid"><legend>Автопроверка источника</legend>
    <label class="field">Проверять каждые N минут<input name="interval_minutes" type="number" min="0" max="43200" value="${schedule?.interval_minutes || 0}" required><small>0 отключает расписание.</small></label>
    <label class="field">Обновлять индекс через N минут после изменений<input name="refresh_interval_minutes" type="number" min="0" max="43200" value="${schedule?.refresh_interval_minutes || 0}" required><small>От ${MIN_REFRESH_INTERVAL_MINUTES} минут. При значении 0 индекс обновится в ближайшие 03:00 по Москве.</small></label>
    <label class="field">Переменная сервера с токеном<input name="token_env" maxlength="100" pattern="(?:RAGHUB_SOURCE_TOKEN_[A-Z0-9_]+)?" value="${esc(schedule?.token_env || "")}" placeholder="RAGHUB_SOURCE_TOKEN_NOTION"><small>Для закрытого источника администратор заранее добавляет токен в окружение сервера. Здесь укажите имя переменной. Для открытого источника оставьте пустым.</small></label>
  </fieldset>`;
}

function scheduleConfig(form) {
  const fields = new FormData(form);
  const refreshInterval = Number(fields.get("refresh_interval_minutes") || 0);
  if (refreshInterval > 0 && refreshInterval < MIN_REFRESH_INTERVAL_MINUTES) {
    throw new Error(`Укажите 0 для ночного обновления или не менее ${MIN_REFRESH_INTERVAL_MINUTES} минут.`);
  }
  return {
    interval_minutes: Number(fields.get("interval_minutes") || 0),
    refresh_interval_minutes: refreshInterval,
    token_env: String(fields.get("token_env") || "").trim(),
  };
}

function scheduleSource(item) {
  const body = showModal("Расписание: " + item.name, `<form class="form-grid">${scheduleFields(item.schedule)}
    <p class="form-error" role="alert"></p><div class="modal-foot"><button class="btn primary" type="submit">Сохранить</button></div></form>`);
  const form = $("form", body);
  form.onsubmit = event => {
    event.preventDefault();
    run(event.submitter, form, async () => {
      await api("/admin/sources/" + encodeURIComponent(item.id) + "/schedule", {method: "PUT", data: scheduleConfig(form)});
      toast("Расписание сохранено");
      modal.close();
      refresh();
    });
  };
}
