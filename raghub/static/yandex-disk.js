import {$, api, option, run, toast} from "./ui.js";

export function driveFields(picker = false) {
  return `
    <div class="form-grid">
      <div class="actions">
        <button class="btn" type="button" data-yandex-sign-in>Войти через Яндекс</button>
        <button class="btn ghost compact" type="button" data-yandex-disconnect hidden>Отключить</button>
      </div>
      <p class="small muted" data-yandex-status role="status">Проверяем подключение…</p>
      <a class="small" data-yandex-link target="_blank" rel="noopener noreferrer" hidden>Открыть вход в Яндекс</a>
      <details class="small" data-yandex-setup hidden>
        <summary>Как включить вход через Яндекс</summary>
        <ol class="detail-list">
          <li>Создайте приложение в <a href="https://oauth.yandex.ru/" target="_blank" rel="noopener noreferrer">Яндекс OAuth</a>, платформа «Веб-сервисы».</li>
          <li>Укажите Redirect URI <code class="wrap">http://localhost:8000/api/v1/admin/yandex/callback</code>.</li>
          <li>Добавьте право «Чтение всего Диска» — <code>cloud_api:disk.read</code>.</li>
          <li>В <code>.env</code> задайте <code>RAGHUB_YANDEX_CLIENT_ID</code> и <code>RAGHUB_YANDEX_CLIENT_SECRET</code>, затем перезапустите RAG Hub.</li>
        </ol>
      </details>
    </div>
    <label class="field">OAuth-токен (необязательно)
      <input type="password" name="token" autocomplete="off" maxlength="4096">
      <small>Можно использовать вместо входа через Яндекс. Для публичных ссылок токен не нужен.</small>
    </label>
    ${picker ? `<div class="form-grid drive-picker" data-yandex-picker hidden>
      <div class="row">
        <input aria-label="Поиск по названию файла" type="search" data-yandex-search placeholder="Название файла на Диске" maxlength="100">
        <button class="btn" type="button" data-yandex-find>Найти</button>
      </div>
      <div class="row">
        <select aria-label="Файлы на Яндекс Диске" data-yandex-files><option value="">Выберите файл</option></select>
        <button class="btn" type="button" data-yandex-add disabled>Добавить</button>
      </div>
      <button class="btn ghost compact" type="button" data-yandex-more hidden>Загрузить ещё файлы</button>
      <p class="small muted" data-yandex-file-status aria-live="polite"></p>
    </div>
    <label class="field">Выбранные файлы или ссылки
      <textarea name="documents" rows="3" placeholder="disk:/Документы/план.docx или https://disk.yandex.ru/d/…" required></textarea>
      <small>До 12 файлов. Один путь disk:/Документы/файл.docx или публичная ссылка на строку. Папки не поддерживаются.</small>
    </label>` : ""}
  `;
}

export function wireDriveFields(form) {
  const signIn = $("[data-yandex-sign-in]", form);
  const disconnect = $("[data-yandex-disconnect]", form);
  const statusText = $("[data-yandex-status]", form);
  const link = $("[data-yandex-link]", form);
  const setup = $("[data-yandex-setup]", form);
  const picker = $("[data-yandex-picker]", form);
  const input = $("[name=documents]", form);
  const files = $("[data-yandex-files]", form);
  const add = $("[data-yandex-add]", form);
  const find = $("[data-yandex-find]", form);
  const search = $("[data-yandex-search]", form);
  const fileStatus = $("[data-yandex-file-status]", form);
  let timer;
  let nextOffset = null;
  const more = $("[data-yandex-more]", form);
  let searchSequence = 0;
  const active = () => form.isConnected && !!form.closest("dialog[open]");

  function setConnected(value) {
    if (picker) picker.hidden = !value;
    disconnect.hidden = !value;
    signIn.textContent = value ? "Сменить аккаунт Яндекса" : "Войти через Яндекс";
  }

  async function loadFiles(reset = true) {
    if (!picker || input.readOnly) return;
    const sequence = ++searchSequence;
    fileStatus.textContent = "Загружаем файлы…";
    files.disabled = add.disabled = more.disabled = true;
    try {
      const result = await api("/admin/yandex/files?search=" + encodeURIComponent(search.value.trim()) + "&offset=" + (reset ? 0 : nextOffset));
      const items = result.items;
      if (!active() || sequence !== searchSequence) return;
      files.innerHTML = (reset ? option("", "Выберите файл", "") : files.innerHTML) + items.map(file => option(file.id, file.name, "")).join("");
      nextOffset = result.next_offset;
      more.hidden = nextOffset === null;
      fileStatus.textContent = items.length ? "" : "На этой странице совпадений нет. Загрузите ещё файлы или укажите путь вручную.";
    } catch (error) {
      if (active() && sequence === searchSequence) fileStatus.textContent = error.message;
    } finally {
      if (sequence === searchSequence) {
        files.disabled = more.disabled = false;
        add.disabled = !files.value || input.readOnly;
      }
    }
  }

  async function updateStatus() {
    if (!active()) return null;
    const status = await api("/admin/yandex/status");
    if (!active()) return null;
    setConnected(status.connected && !status.pending);
    signIn.disabled = !status.configured || status.origin !== location.origin;
    setup.hidden = status.configured;
    if (!status.pending) link.hidden = true;
    if (!status.configured) {
      statusText.textContent = "Чтобы войти через Яндекс, настройте подключение в RAG Hub.";
    } else if (status.origin !== location.origin) {
      statusText.textContent = "Для входа откройте RAG Hub по адресу OAuth-клиента.";
      link.href = status.origin + "/#sources";
      link.textContent = status.origin;
      link.hidden = false;
    } else if (status.pending) {
      statusText.textContent = "Подтвердите доступ в открывшемся окне Яндекс.";
    } else {
      statusText.textContent = status.connected ? "Яндекс Диск подключён. Доступ на чтение." : "Войдите через Яндекс, чтобы выбрать файлы. Публичные ссылки можно добавить без входа.";
    }
    if (status.connected && !status.pending) {
      await loadFiles();
    }
    return status;
  }

  async function watchConsent() {
    try {
      const status = await updateStatus();
      if (status?.pending) timer = setTimeout(watchConsent, 1600);
    } catch (error) {
      if (active()) statusText.textContent = error.message;
    }
  }

  setConnected(false);
  signIn.disabled = true;
  watchConsent();

  signIn.onclick = () => {
    clearTimeout(timer);
    const popup = window.open("about:blank", "_blank", "popup,width=610,height=750");
    if (popup) popup.opener = null;
    run(signIn, form, async () => {
      try {
        const {authorization_url: url} = await api("/admin/yandex/authorize", {method: "POST"});
        if (new URL(url).origin !== "https://oauth.yandex.ru") throw new Error("Не удалось открыть вход в Яндекс.");
        if (!active()) {
          popup?.close();
          return;
        }
        if (popup && !popup.closed) popup.location.href = url;
        else {
          link.href = url;
          link.textContent = "Открыть вход в Яндекс";
          link.hidden = false;
        }
        await watchConsent();
      } catch (error) {
        popup?.close();
        throw error;
      }
    });
  };
  disconnect.onclick = () => run(disconnect, form, async () => {
    clearTimeout(timer);
    searchSequence += 1;
    await api("/admin/yandex/connection", {method: "DELETE"});
    await updateStatus();
  });
  if (!picker) return;
  find.onclick = () => loadFiles();
  more.onclick = () => loadFiles(false);
  search.onkeydown = event => {
    if (event.key === "Enter") {
      event.preventDefault();
      loadFiles();
    }
  };
  files.onchange = () => { add.disabled = !files.value || input.readOnly; };
  add.onclick = () => {
    if (!files.value || input.readOnly) return;
    const url = files.value;
    const values = input.value.split(/\n+/).map(value => value.trim()).filter(Boolean);
    if (values.includes(url) || values.includes(files.value)) return;
    if (values.length >= 12) {
      toast("Выберите до 12 файлов.", true);
      return;
    }
    input.value = [...values, url].join("\n");
    fileStatus.textContent = "Добавлен файл «" + files.selectedOptions[0].textContent + "».";
  };
}
