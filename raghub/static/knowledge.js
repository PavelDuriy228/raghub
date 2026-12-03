import {
  $, $$, api, date, empty, esc, icon, option, page, pill,
  put, refresh, run, safeHref, sourceIcon, state,
} from "./ui.js";

const demoQuestions = [
  {text: "Как оформить возврат оплаты за подписку?", source: "demo-docs"},
  {text: "Каков порядок эскалации инцидентов P1?", source: "demo-github"},
  {text: "Когда поддержка принимает обращения?", source: "demo-files"},
];

export function chatAuth() {
  if (!state.demo || !state.presets.some(item => item.id === state.account?.id)) return state.auth;
  const agent = state.presets.find(item => item.id === "demo-agent");
  const user = state.presets.find(item => item.id === state.chatRole);
  return {key: agent.key, userKey: user.key};
}

function isDemoChat() {
  return state.demo && state.presets.some(item => item.id === state.account?.id);
}

export function clearChat() {
  state.messages = [];
  state.chatPending = false;
  state.chatGeneration += 1;
  state.docContext = null;
}

function localLink(citation) {
  return "#document/" + encodeURIComponent(citation.document_id);
}

function citationCard(citation) {
  const url = safeHref(citation.url);
  return `<details class="citation" ${citation.number === 1 ? "open" : ""}>
    <summary>[${citation.number}] ${esc(citation.title)} <span class="muted small">· ${esc(citation.source_name)}</span></summary>
    <p>${esc(citation.quote)}</p><div class="row">
      ${pill("Релевантность " + Math.round(citation.score * 100) + "%", "purple")}
      <a class="btn ghost compact" data-read="${esc(citation.document_id)}" href="${esc(localLink(citation))}">Карточка документа</a>
      ${url.startsWith("http") ? `<a class="btn ghost compact" href="${esc(url)}" target="_blank" rel="noopener noreferrer">${icon("link")}Оригинал</a>` : ""}
    </div>
  </details>`;
}

function messageHtml(item) {
  if (item.type === "user") return `<div class="chat-item user"><p class="bubble">${esc(item.text)}</p></div>`;
  if (item.type === "error") return `<div class="chat-item"><p class="notice error">${esc(item.text)}</p></div>`;
  const result = item.result;
  return `<div class="chat-item">
    <strong class="small">RAG Hub</strong><p class="bubble">${esc(result.answer)}</p>
    ${result.citations.length ? `<div class="citations">${result.citations.map(citationCard).join("")}</div>` : ""}
    <div class="row"><small class="muted">${result.model === "extractive" ? "Локальный ответ" : esc(result.model)}</small>
      ${item.feedback ? pill(item.feedback === "up" ? "Полезно" : "Не полезно", "green") :
        `<button class="btn ghost compact" type="button" data-feedback="up" data-id="${esc(result.request_id)}">Полезно</button>
        <button class="btn ghost compact" type="button" data-feedback="down" data-id="${esc(result.request_id)}">Не полезно</button>`}
    </div>
  </div>`;
}

function drawChat() {
  const flow = $("#chat-flow");
  if (!flow) return;
  flow.innerHTML = state.messages.map(messageHtml).join("") ||
    `<div class="chat-empty"><span class="tile-icon">${icon("spark")}</span>
      <h2>О чём спросим?</h2><p class="muted">Задайте вопрос по своим источникам. Ассистент приложит фрагменты, на которых основан ответ.</p>
    </div>`;
  if (state.chatPending) flow.insertAdjacentHTML("beforeend", '<p class="small muted">Ищем в доступных источниках…</p>');
  flow.scrollTop = flow.scrollHeight;
  $("#send").disabled = state.chatPending;
}

function sendQuestion(question, source) {
  const text = question.trim();
  if (text.length < 2 || state.chatPending) return;
  const generation = state.chatGeneration;
  state.chatPending = true;
  state.messages.push({type: "user", text});
  drawChat();
  const auth = chatAuth();
  const data = {query: text, top_k: 5};
  if (source) data.source_ids = [source];
  api("/answer", {method: "POST", data, auth}).then(result => {
    if (generation === state.chatGeneration) state.messages.push({type: "assistant", result});
  }).catch(error => {
    if (generation === state.chatGeneration) state.messages.push({type: "error", text: error.message});
  }).finally(() => {
    if (generation !== state.chatGeneration) return;
    state.chatPending = false;
    drawChat();
  });
}

export async function chat(ticket) {
  const demo = isDemoChat();
  const accessible = await api("/sources", {auth: chatAuth()});
  const demoSources = {
    "demo-docs": "Регламенты поддержки", "demo-github": "Инженерный runbook", "demo-files": "Документы команды",
  };
  const available = new Map((demo ? Object.entries(demoSources) : []).concat(accessible.map(item => [item.id, item.name])));
  if (!available.has(state.chatSource)) state.chatSource = "";
  const roleField = demo ? `<label class="sr-only" for="chat-role">Пользователь агента</label>
    <select id="chat-role">${option("demo-engineer", "Инженер", state.chatRole)}${option("demo-guest", "Гость", state.chatRole)}</select>` :
    pill(state.account?.user || state.account?.name || "Пользователь", "purple");
  if (!put(ticket, `${page("Ассистент", "Задавайте вопросы по документам и проверяйте ответы по цитатам.")}
    <div class="${demo ? "chat-layout" : ""}">
      <section class="panel chat">
        <div class="panel-head chat-hdr"><div class="row"><span class="tile-icon">${icon("spark")}</span>
          <div><h2>Ассистент по знаниям</h2><p>${demo ? "Ассистент поддержки" : "Текущий сеанс"}</p></div></div>
          <div class="actions">${roleField}</div>
        </div>
        <div class="chat-flow" id="chat-flow" role="log" aria-live="polite"></div>
        <form class="chat-form" id="chat-form">
          <label class="sr-only" for="question">Введите вопрос</label>
          <div class="row">
            <textarea id="question" name="question" rows="2" minlength="2" maxlength="1600" placeholder="Например, как оформить возврат оплаты?" required></textarea>
            <button type="submit" class="btn primary" id="send">${icon("send")}Спросить</button>
          </div>
          <label class="row small muted">Источник
            <select id="chat-source">${option("", "Все доступные", state.chatSource)}${[...available].map(([key, name]) => option(key, name, state.chatSource)).join("")}</select>
          </label>
        </form>
      </section>
      ${demo ? `<aside class="panel panel-pad stack">
        <div><h2>Примеры вопросов</h2><p class="small muted">Выберите вопрос для одного из демо-источников.</p></div>
        <div class="suggestions">${demoQuestions.map((item, index) => `<button type="button" class="btn" data-question="${index}">${esc(item.text)}</button>`).join("")}</div>
      </aside>` : ""}
    </div>`)) return;
  drawChat();
  $("#chat-form").onsubmit = event => {
    event.preventDefault();
    const textarea = $("#question");
    const text = textarea.value;
    if (text.trim().length < 2) return;
    textarea.value = "";
    sendQuestion(text, state.chatSource);
  };
  $("#chat-source").onchange = event => { state.chatSource = event.target.value; };
  $("#chat-flow").onclick = event => {
    const read = event.target.closest("[data-read]");
    if (read) state.docContext = {id: read.dataset.read, auth: chatAuth()};
    const vote = event.target.closest("[data-feedback]");
    if (!vote) return;
    const item = state.messages.find(item => item.result?.request_id === vote.dataset.id);
    if (!item) return;
    run(vote, null, async () => {
      await api("/answers/" + encodeURIComponent(vote.dataset.id) + "/feedback", {
        method: "POST", data: {useful: vote.dataset.feedback === "up"}, auth: chatAuth(),
      });
      item.feedback = vote.dataset.feedback;
      drawChat();
    });
  };
  if (demo) {
    $("#chat-role").onchange = event => {
      state.chatRole = event.target.value;
      clearChat();
      refresh();
    };
    $$("[data-question]").forEach(btn => {
      btn.onclick = () => {
        const prompt = demoQuestions[Number(btn.dataset.question)];
        state.chatSource = prompt.source;
        $("#chat-source").value = prompt.source;
        sendQuestion(prompt.text, prompt.source);
      };
    });
  }
}

function catalogRows(items) {
  return items.map(item => `<tr>
    <td><div class="table-title">${sourceIcon(item.kind)}<div>
      <a href="#document/${esc(item.id)}" data-document>${esc(item.title)}</a>
      <small>${esc(item.source_name)}</small>
    </div></div></td><td>${pill("Версия " + item.version)}</td><td>${item.chunks}</td><td class="nowrap">${date(item.updated_at)}</td>
  </tr>`).join("");
}

export async function catalog(ticket) {
  const items = await api("/catalog");
  const sources = [...new Map(items.map(item => [item.source_id, item.source_name]))];
  if (!put(ticket, `${page("Каталог знаний", "Документы с правом чтения и история их версий.")}
    <section class="panel">
      <div class="panel-head toolbar"><input type="search" id="catalog-search" aria-label="Поиск по названию" placeholder="Название документа">
      <select id="catalog-source" aria-label="Источник">${option("", "Все источники", "")}${sources.map(([id, name]) => option(id, name, "")).join("")}</select></div>
      <div class="table-wrap"><table aria-label="Документы"><thead><tr><th>Документ</th><th>Версия</th><th>Фрагменты</th><th>Обновлён</th></tr></thead>
      <tbody id="catalog-rows"></tbody></table></div>
    </section>`)) return;
  function draw() {
    const term = $("#catalog-search").value.toLocaleLowerCase("ru").trim();
    const source = $("#catalog-source").value;
    const matches = items.filter(item => (!source || item.source_id === source) && item.title.toLocaleLowerCase("ru").includes(term));
    const message = items.length ? "Измените название или источник." : "Для текущей роли нужны права чтения из матрицы доступа.";
    $("#catalog-rows").innerHTML = catalogRows(matches) || `<tr><td colspan="4">${empty("Документы не найдены", message, "catalog")}</td></tr>`;
  }
  $("#catalog-search").oninput = draw;
  $("#catalog-source").onchange = draw;
  $("#catalog-rows").onclick = event => { if (event.target.closest("[data-document]")) state.docContext = null; };
  draw();
}

export async function documentDetail(ticket, id) {
  const fromChat = state.docContext?.id === id;
  const item = await api("/documents/" + encodeURIComponent(id), {auth: fromChat ? state.docContext.auth : state.auth});
  const url = safeHref(item.url);
  const actions = (url.startsWith("http") ? `<a class="btn" href="${esc(url)}" rel="noopener noreferrer" target="_blank">${icon("link")}Оригинал</a>` : "") +
    `<a class="btn" href="${fromChat ? "#chat" : "#catalog"}">${fromChat ? "К ассистенту" : "К каталогу"}</a>`;
  put(ticket, `${page(item.title, item.source_name, actions)}
    <div class="stack">
      <section class="panel"><div class="panel-head"><h2>Текст документа</h2>${pill("Версия " + item.version, "purple")}</div>
      <pre class="document-body">${esc(item.text)}</pre></section>
      <div class="split">
        <section class="panel"><div class="panel-head"><h2>Версии</h2></div><div class="table-wrap"><table><thead><tr><th>Версия</th><th>Индексация</th><th>Фрагменты</th></tr></thead><tbody>
          ${item.versions.map(version => `<tr><td>${version.version}</td><td>${date(version.indexed_at)}</td><td>${version.chunk_count}</td></tr>`).join("")}</tbody></table></div></section>
        <section class="panel panel-pad"><h2>Сущности</h2>
          ${item.entities.length ? `<ul class="detail-list">${item.entities.map(entity => `<li class="small wrap">${esc(entity.value)}</li>`).join("")}</ul>` :
            '<p class="muted small gap">В документе нет извлечённых ссылок или номеров задач.</p>'}
        </section>
      </div>
    </div>`);
}

export async function apiDocs(ticket) {
  const spec = await fetch("/openapi.json").then(res => res.json());
  const operations = Object.entries(spec.paths).flatMap(([path, methods]) =>
    Object.entries(methods).filter(([method]) => ["get", "post", "put", "delete"].includes(method))
      .map(([method, details]) => ({path, method, summary: details.summary})));
  const example = [
    "curl " + location.origin + "/api/v1/answer \\",
    "  -H 'X-API-Key: <ключ агента>' \\",
    "  -H 'X-User-Key: <ключ пользователя>' \\",
    "  -H 'Content-Type: application/json' \\",
    "  -d '{\"query\":\"Как оформить возврат?\"}'",
  ].join("\n");
  put(ticket, `${page("API и MCP", "Контракты для подключения ассистентов и сервисов.",
    `<a class="btn primary" href="/openapi.json" target="_blank" rel="noopener noreferrer">${icon("code")}OpenAPI ${esc(spec.openapi)}</a>`)}
    <div class="stack">
      <section class="panel panel-pad stack"><h2>Запрос ответа</h2><pre class="codeblock">${esc(example)}</pre>
        <p class="small muted">При прямом запросе пользователя достаточно его X-API-Key.</p></section>
      <section class="panel panel-pad stack"><h2>Подключение MCP</h2><p>Streamable HTTP <code>${esc(location.origin)}/mcp</code></p>
        <p class="small muted">Передайте X-API-Key и, для агента, X-User-Key в заголовках клиента. Доступны поиск, ответ, документ и список источников.</p></section>
      <section class="panel"><div class="panel-head"><h2>Операции REST</h2></div><div class="table-wrap"><table aria-label="Операции REST">
        <thead><tr><th>Метод</th><th>Путь</th><th>Операция</th></tr></thead><tbody>${operations.map(row =>
          `<tr><td>${pill(row.method.toUpperCase(), "purple")}</td><td class="mono wrap">${esc(row.path)}</td><td>${esc(row.summary)}</td></tr>`).join("")}
        </tbody></table></div></section>
    </div>`);
}
