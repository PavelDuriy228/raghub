import {$, api, option, run, toast} from "./ui.js";

export function driveFields(picker = false) {
  return `
    <div class="form-grid">
      <div class="actions">
        <button class="btn" type="button" data-google-sign-in>Войти через Google</button>
        <button class="btn ghost compact" type="button" data-google-disconnect hidden>Отключить</button>
      </div>
      <p class="small muted" data-google-status role="status">Проверяем подключение…</p>
      <a class="small" data-google-link target="_blank" rel="noopener noreferrer" hidden>Открыть вход в Google</a>
      <details class="small" data-google-setup hidden>
        <summary>Как включить вход через Google</summary>
        <ol class="detail-list">
          <li>В проекте Google Cloud включите <a href="https://console.cloud.google.com/apis/library/drive.googleapis.com" target="_blank" rel="noopener noreferrer">Drive API</a> и <a href="https://console.cloud.google.com/apis/library/docs.googleapis.com" target="_blank" rel="noopener noreferrer">Docs API</a>.</li>
          <li>Добавьте свой аккаунт в тестовые пользователи и разрешение <code>https://www.googleapis.com/auth/drive.readonly</code>. <a href="https://developers.google.com/workspace/guides/configure-oauth-consent" target="_blank" rel="noopener noreferrer">Настройка согласия</a></li>
          <li>Создайте OAuth-клиент типа Web application. Для локального запуска добавьте адрес возврата <code class="wrap">http://localhost:8000/api/v1/admin/google/callback</code>. <a href="https://developers.google.com/workspace/guides/create-credentials#oauth-client-id" target="_blank" rel="noopener noreferrer">Создание клиента</a></li>
          <li>В файле <code>.env</code> укажите <code class="wrap">RAGHUB_GOOGLE_CLIENT_ID</code> и <code class="wrap">RAGHUB_GOOGLE_CLIENT_SECRET</code>, затем перезапустите RAG Hub.</li>
        </ol>
      </details>
    </div>
    ${picker ? `<div class="form-grid drive-picker" data-google-picker hidden>
      <div class="row">
        <input aria-label="Поиск по названию файла" type="search" data-google-search placeholder="Название файла на Диске" maxlength="100">
        <button class="btn" type="button" data-google-find>Найти</button>
      </div>
      <div class="row">
        <select aria-label="Файлы на Google Диске" data-google-files><option value="">Выберите файл</option></select>
        <button class="btn" type="button" data-google-add disabled>Добавить</button>
      </div>
      <p class="small muted" data-google-file-status aria-live="polite"></p>
    </div>
    <label class="field">Выбранные файлы или ссылки
      <textarea name="documents" rows="3" placeholder="Вставьте ссылку Google Drive или Google Docs" required></textarea>
      <small>До 12 файлов. Одна ссылка на строку.</small>
    </label>` : ""}
  `;
}

export function wireDriveFields(form) {
  const signIn = $("[data-google-sign-in]", form);
  const disconnect = $("[data-google-disconnect]", form);
  const statusText = $("[data-google-status]", form);
  const link = $("[data-google-link]", form);
  const setup = $("[data-google-setup]", form);
  const picker = $("[data-google-picker]", form);
  const input = $("[name=documents]", form);
  const files = $("[data-google-files]", form);
  const add = $("[data-google-add]", form);
  const find = $("[data-google-find]", form);
  const search = $("[data-google-search]", form);
  const fileStatus = $("[data-google-file-status]", form);
  let timer;
  let searchSequence = 0;
  const active = () => form.isConnected && !!form.closest("dialog[open]");

  function setConnected(value) {
    for (const control of [$("#source-check", form), $("button[type=submit]", form)]) {
      if (control) control.disabled = !value;
    }
    if (picker) picker.hidden = !value;
    disconnect.hidden = !value;
    signIn.textContent = value ? "Сменить аккаунт Google" : "Войти через Google";
  }

  async function loadFiles() {
    if (!picker || input.readOnly) return;
    const sequence = ++searchSequence;
    fileStatus.textContent = "Загружаем файлы…";
    files.disabled = add.disabled = true;
    try {
      const items = await api("/admin/google/files?search=" + encodeURIComponent(search.value.trim()));
      if (!active() || sequence !== searchSequence) return;
      files.innerHTML = option("", "Выберите файл", "") + items.map(file => option(file.id, file.name, "")).join("");
      fileStatus.textContent = items.length ? "" : "Файлы не найдены. Проверьте название или вставьте ссылку.";
    } catch (error) {
      if (active() && sequence === searchSequence) fileStatus.textContent = error.message;
    } finally {
      if (sequence === searchSequence) files.disabled = false;
    }
  }

  async function updateStatus() {
    if (!active()) return null;
    const status = await api("/admin/google/status");
    if (!active()) return null;
    setConnected(status.connected && !status.pending);
    signIn.disabled = !status.configured || status.origin !== location.origin;
    setup.hidden = status.configured;
    if (!status.pending) link.hidden = true;
    if (!status.configured) {
      statusText.textContent = "Чтобы войти через Google, настройте подключение в RAG Hub.";
    } else if (status.origin !== location.origin) {
      statusText.textContent = "Для входа откройте RAG Hub по адресу OAuth-клиента.";
      link.href = status.origin + "/#sources";
      link.textContent = status.origin;
      link.hidden = false;
    } else if (status.pending) {
      statusText.textContent = "Подтвердите доступ в открывшемся окне Google.";
    } else {
      statusText.textContent = status.connected ? "Google подключён. Доступ на чтение." : "Войдите в Google, чтобы выбрать файлы.";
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
        const {authorization_url: url} = await api("/admin/google/authorize", {method: "POST"});
        if (new URL(url).origin !== "https://accounts.google.com") throw new Error("Не удалось открыть вход в Google.");
        if (!active()) {
          popup?.close();
          return;
        }
        if (popup && !popup.closed) popup.location.href = url;
        else {
          link.href = url;
          link.textContent = "Открыть вход в Google";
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
    await api("/admin/google/connection", {method: "DELETE"});
    await updateStatus();
  });
  if (!picker) return;
  find.onclick = loadFiles;
  search.onkeydown = event => {
    if (event.key === "Enter") {
      event.preventDefault();
      loadFiles();
    }
  };
  files.onchange = () => { add.disabled = !files.value || input.readOnly; };
  add.onclick = () => {
    if (!files.value || input.readOnly) return;
    const url = "https://drive.google.com/open?id=" + encodeURIComponent(files.value);
    const values = input.value.split(/[\n,]+/).map(value => value.trim()).filter(Boolean);
    if (values.includes(url) || values.includes(files.value)) return;
    if (values.length >= 12) {
      toast("Выберите до 12 файлов.", true);
      return;
    }
    input.value = [...values, url].join("\n");
    fileStatus.textContent = "Добавлен файл «" + files.selectedOptions[0].textContent + "».";
  };
}
