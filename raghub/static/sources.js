import {
  $, $$, api, canAudit, canManage, date, empty, esc, icon, kinds, number, option,
  page, pill, put, refresh, run, showModal, modal, sourceIcon, state, statusPill, toast,
} from "./ui.js";
import {driveFields, wireDriveFields} from "./google-drive.js";

const descriptions = {
  google_drive: "Google Docs и другие файлы. Вход через Google и импорт по ссылке",
  google_docs: "Документы и таблицы по ID с OAuth-токеном",
  github: "Документация и файлы из ветки репозитория",
  upload: "Загрузка PDF, DOCX, Markdown, TXT и HTML",
};
const MAX_UPLOAD_FILES = 50;
const UPLOAD_BATCH_SIZE = 5;
const MAX_UPLOAD_BYTES = 5 * 1024 * 1024;

function sourceRows(sources, actions) {
  return sources.map(item => `
    <tr>
      <td><div class="table-title">${sourceIcon(item.kind)}
        <div><strong class="wrap">${esc(item.name)}</strong><small>${esc(kinds[item.kind])}${item.fixture ? " · Демо" : ""}</small></div>
      </div></td>
      <td>${statusPill(item.status)}${item.detail ? '<p class="small muted wrap">' + esc(item.detail) + '</p>' : ""}
        ${item.status === "error" && item.last_sync ? '<p class="small muted">Доступен последний успешный индекс</p>' : ""}</td>
      <td>${number(item.documents)}</td>
      <td>${number(item.chunks)}</td>
      <td class="nowrap">${date(item.last_sync)}</td>
      ${actions ? `<td><div class="actions">
        ${item.manageable ? `<button class="btn compact" type="button" data-sync="${esc(item.id)}">
          ${icon(item.kind === "upload" && !item.fixture ? "upload" : "sync")}
          ${item.kind === "upload" && !item.fixture ? "Загрузить" : "Синхронизировать"}
        </button>` : ""}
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
  const width = 620, height = 197, left = 37, top = 14, baseline = 163, right = 18;
  const values = series.flatMap(point => [point.requests, point.denials, point.masks]);
  const step = Math.max(1, Math.ceil(Math.max(0, ...values) / 4));
  const positionX = index => left + index / Math.max(1, series.length - 1) * (width - left - right);
  const positionY = value => baseline - value / (step * 4) * (baseline - top);
  const line = key => series.map((item, index) => positionX(index) + "," + positionY(item[key])).join(" ");
  const labels = series.filter((_, index) => series.length <= 8 || index % Math.ceil(series.length / 7) === 0);
  return `<figure class="chart"><svg role="img" aria-label="Запросы, отказы и срабатывания по дням" viewBox="0 0 ${width} ${height}">
    <defs><linearGradient id="activity-fill" x1="0" x2="0" y1="0" y2="1" gradientUnits="objectBoundingBox"><stop stop-color="#7c6de9" stop-opacity=".24"/><stop offset="1" stop-color="#7c6de9" stop-opacity=".02"/></linearGradient></defs>
    ${Array.from({length: 5}, (_, index) => {
      const y = positionY(index * step);
      return `<line class="grid-line" x1="${left}" y1="${y}" x2="${width - right}" y2="${y}"/><text x="${left - 10}" y="${y + 4}" text-anchor="end">${index * step}</text>`;
    }).join("")}
    <polygon points="${left},${baseline} ${line("requests")} ${positionX(series.length - 1)},${baseline}" fill="url(#activity-fill)"/>
    <polyline class="line" points="${line("requests")}"/>
    <polyline class="line secondary" points="${line("denials")}"/>
    <polyline class="line masks" points="${line("masks")}"/>
    ${series.map((item, index) => `<circle class="point" cx="${positionX(index)}" cy="${positionY(item.requests)}" r="3.1"><title>${item.date} · ${item.requests} запросов, ${item.denials} отказов, ${item.masks} срабатываний</title></circle>`).join("")}
    ${labels.map(item => `<text x="${positionX(series.indexOf(item))}" y="187" text-anchor="middle">${item.date.slice(8)}.${item.date.slice(5, 7)}</text>`).join("")}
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
    ${page("Обзор платформы", "Использование корпоративных знаний и состояние источников.", actions)}
    <div class="stack">
      <div class="kpis">
        ${metric("Запросы", metrics.requests, "За выбранный период", "chat")}
        ${metric("Документы в индексе", metrics.documents, number(metrics.chunks) + " фрагментов", "catalog", "blue")}
        ${metric("Отказы в доступе", metrics.denials, "Запросы с отказом политики", "access", "amber")}
        ${metric("Маскирование", metrics.masks, "Срабатывания правил", "rules", "green")}
      </div>
      <div class="dashboard-grid">
        <section class="panel">
          <div class="panel-head"><div><h2>Активность</h2><p>Динамика за ${state.period} дней</p></div>${pill(metrics.avg_ms + " мс в среднем")}</div>
          ${activityChart(metrics.series)}
        </section>
        <section class="panel leaderboard" id="ranking">${rankingPanel(metrics)}</section>
      </div>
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
  $$("[data-sync]").forEach(btn => {
    btn.onclick = () => syncSource(items.find(item => item.id === btn.dataset.sync), btn);
  });
}

function connectorFields(kind) {
  if (kind === "google_drive") return driveFields(true);
  if (kind === "google_docs") return `<label class="field">Документы Google Docs
    <textarea name="documents" rows="3" placeholder="ID или ссылка на документ" required></textarea>
    <small>Один документ на строку. До 12 документов.</small>
  </label><label class="field">OAuth-токен для чтения
    <input name="token" type="password" autocomplete="off" required placeholder="Токен доступа">
    <small>Токен используется для этого запроса. Для входа через Google выберите Google Drive на предыдущем шаге.</small>
  </label>`;
  if (kind === "github") return `<div class="form-grid two">
    <label class="field">Репозиторий<input name="repository" placeholder="owner/repository" required maxlength="200"></label>
    <label class="field">Ветка, тег или SHA<input name="ref" placeholder="Ветка по умолчанию" maxlength="150"></label>
  </div><label class="field">Токен GitHub<input name="token" type="password" autocomplete="off" placeholder="Для закрытого репозитория"></label>`;
  return uploadField();
}

function uploadField() {
  return `<label class="field">Файлы<input required name="files" type="file" multiple accept=".pdf,.docx,.md,.txt,.html,.htm">
    <small>До ${MAX_UPLOAD_FILES} файлов, не более 5 МБ на файл. Изменённый файл с тем же именем обновляет документ.</small></label>
    <p class="small muted" data-upload-progress role="status" hidden></p>`;
}

function sourceConfig(form, kind) {
  const fields = new FormData(form);
  const data = {kind, name: String(fields.get("name") || "")};
  if (kind === "google_drive") {
    data.document_ids = String(fields.get("documents") || "").split(/[\n,]+/).map(value => value.trim()).filter(Boolean);
  }
  if (kind === "google_docs") {
    data.document_ids = String(fields.get("documents")).split(/[\n,]+/).map(entry => {
      const value = entry.trim();
      return value.match(/^https:\/\/docs\.google\.com\/document\/(?:u\/\d+\/)?d\/([^/]+)/)?.[1] || value;
    }).filter(Boolean);
  }
  if (kind === "github") {
    data.repository = String(fields.get("repository")).trim().replace(/^https:\/\/github\.com\//, "").replace(/\/$/, "");
    data.ref = String(fields.get("ref"));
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
    const body = showModal("Настроить " + kinds[kind], `<form class="form-grid" id="source-config">
      <label class="field">Название источника<input name="name" required minlength="2" maxlength="100" placeholder="Например, Регламенты поддержки"></label>
      ${connectorFields(kind)}
      <p class="form-error" role="alert"></p><p id="check-result" class="small muted" aria-live="polite"></p>
      <div class="modal-foot">
        <button class="btn ghost" type="button" id="source-back">Назад</button>
        ${kind === "upload" ? "" : '<button class="btn" type="button" id="source-check">Проверить</button>'}
        <button class="btn primary" type="submit">Подключить и загрузить</button>
      </div>
    </form>`);
    const form = $("form", body);
    if (kind === "google_drive") wireDriveFields(form);
    $("#source-back", form).onclick = first;
    const check = $("#source-check", form);
    if (check) check.onclick = () => {
      if (!form.reportValidity()) return;
      const {data, token} = sourceConfig(form, kind);
      $("#check-result", form).textContent = "";
      run(check, form, async () => {
        const result = await api("/admin/sources/check", {method: "POST", data: {...data, token}});
        $("#check-result", form).textContent = "Соединение установлено. Документов: " + result.documents;
      });
    };
    form.onsubmit = event => {
      event.preventDefault();
      const submit = event.submitter;
      run(submit, form, async () => {
        const files = kind === "upload" ? uploadFiles(form) : null;
        if (!connected) {
          connected = await api("/admin/sources", {method: "POST", data: sourceConfig(form, kind).data});
          $("input[name=name]", form).readOnly = true;
          $$("textarea, input[name=repository], input[name=ref]", form).forEach(field => { field.readOnly = true; });
          $("#source-back", form).disabled = true;
          submit.textContent = "Повторить загрузку";
          refresh();
        }
        const result = await importSource(connected.id, kind, form, files);
        if (!result || !modal.open || !form.isConnected) {
          refresh();
          return;
        }
        toast("Индекс обновлён. Документов: " + result.documents);
        modal.close();
        location.hash = "#sources";
        refresh();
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
  if (item.kind === "google_drive") wireDriveFields(form);
  form.onsubmit = event => {
    event.preventDefault();
    run(event.submitter, form, async () => {
      await runImport(form);
      if (form.isConnected && modal.open) modal.close();
    });
  };
}

function syncFields(kind) {
  if (kind === "google_drive") return driveFields();
  if (kind === "upload") return uploadField();
  return `<label class="field">Токен доступа
    <input type="password" name="token" autocomplete="off" ${kind === "google_docs" ? "required" : ""}>
    <small>${kind === "github" ? "Можно оставить пустым для публичного репозитория." : "OAuth-токен с правом чтения документов."}</small>
  </label>`;
}
