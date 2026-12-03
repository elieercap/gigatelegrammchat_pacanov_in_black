(() => {
  const byId = (id) => document.getElementById(id);
  const pages = [...document.querySelectorAll("[data-page]")];
  const navigation = [...document.querySelectorAll(".admin-nav a")];
  const form = byId("settings-form");
  const provider = form.elements.LLM_PROVIDER;
  const providerFields = form.querySelectorAll("[data-provider]");
  const key = byId("team-key");
  const telegramToken = byId("telegram-token");
  const botStatus = byId("bot-status");
  const botMessage = byId("bot-message");
  const sidebarCore = byId("core-status");
  const coreFeedback = byId("core-feedback");
  const restartCoreButton = byId("restart-core");
  const restartBotButton = byId("restart");
  const logs = byId("logs");
  const logEntries = byId("log-entries");
  const secretNames = ["BOT_TOKEN", "OPENROUTER_API_KEY", "TEAM_KEY"];
  const labels = {
    disabled: "Отключён", unconfigured: "Нужны настройки", running: "Работает",
    restarting: "Перезапуск…", stopped: "Остановлен", error: "Ошибка", unavailable: "Недоступен",
  };
  const providers = { gigachat: "GigaChat", openrouter: "OpenRouter" };
  const dateFormatter = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Asia/Yakutsk", dateStyle: "short", timeStyle: "medium",
  });
  const databaseFields = {
    pending_confirmations: byId("pending-confirmations"),
    shopping_items: byId("shopping-items"),
    todo_items: byId("todo-items"),
    users: byId("user-count"),
    sessions: byId("session-count"),
    messages: byId("message-count"),
  };
  let route;
  let initialized = false;
  let busy = false;
  let edited = false;
  let revision = 0;
  let coreInstance;
  let telegramEnabled = false;
  let loadingLogs = false;

  function setText(element, value) {
    if (element.textContent !== value) element.textContent = value;
  }

  function providerName(name) {
    return Object.hasOwn(providers, name) ? providers[name] : name || "—";
  }

  function formatDate(value) {
    if (!value) return "—";
    const date = new Date(typeof value === "number" ? value * 1000 : value);
    return Number.isNaN(date.getTime()) ? "—" : dateFormatter.format(date);
  }

  function readRoute(focusHeading = false) {
    const [page, user, extra] = location.hash.slice(1).split("/");
    const userId = page === "users" && !extra && /^[1-9][0-9]{0,15}$/.test(user ?? "") ? user : "";
    const target = page === "test-chats" ? "chats" : page;
    const active = pages.find((item) => item.id === target) ?? pages[0];
    route = { page: active.id, userId };
    for (const section of pages) section.hidden = section !== active;
    for (const link of navigation) {
      if (link.hash === `#${active.id}`) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    const heading = active.querySelector("h1");
    if (active.id === "users") setText(heading, userId ? `Telegram ID ${userId}` : "Пользователи");
    document.title = `${heading.textContent} · Harness`;
    if (focusHeading) {
      heading.focus({ preventScroll: true });
      window.scrollTo(0, 0);
    }
    document.dispatchEvent(new CustomEvent("harness:navigate", { detail: route }));
  }

  async function request(path, body, timeout = body ? 15_000 : 5000) {
    const options = { cache: "no-store", signal: AbortSignal.timeout(timeout) };
    if (body) {
      options.method = "POST";
      options.headers = { "Content-Type": "application/json", "X-Admin-Request": "1" };
      options.body = JSON.stringify(body);
    }
    const response = await fetch(`/api/${path}`, options);
    const data = await response.json().catch(() => ({}));
    if (response.ok) return data;
    const detail = response.status === 401 ? "Войдите в админку заново." : data.detail;
    throw new Error(typeof detail === "string" ? detail : "Сервер не выполнил запрос.");
  }

  function updateProvider() {
    for (const group of providerFields) {
      group.hidden = group.disabled = group.dataset.provider !== provider.value;
    }
  }

  function setBusy(value) {
    busy = value;
    byId("settings-fields").disabled = byId("save").disabled = busy || !initialized;
    restartBotButton.disabled = busy || !initialized || !telegramEnabled;
    restartCoreButton.disabled = busy || !coreInstance;
  }

  function showCore(status) {
    const ready = status === "running";
    const label = labels[status] ?? labels.unavailable;
    sidebarCore.dataset.tone = ready ? "good" : "warn";
    setText(sidebarCore, ready ? "Ядро работает" : `Ядро · ${label.toLowerCase()}`);
    setText(byId("environment-core"), label);
    setText(byId("bot-core"), label);
  }

  function showStatus(data) {
    setText(botStatus, data.status === "disabled" ? "Telegram отключён" : `Telegram · ${labels[data.status] ?? "Недоступен"}`);
    setText(byId("environment-telegram"), labels[data.status] ?? labels.unavailable);
    byId("bot-status").closest(".bot-banner").dataset.tone = data.status === "running" ? "good" : "warn";
    const message = data.status === "disabled" ? "Доступны тестовые чаты." : data.message || "";
    setText(botMessage, message);
    botMessage.hidden = !message;
    showCore(data.core.status);
    coreInstance = data.core.instance;
    telegramEnabled = data.telegram_enabled;
    restartBotButton.hidden = !telegramEnabled;
    byId("telegram-token-field").hidden = telegramToken.disabled = !telegramEnabled;
    const name = providerName(data.settings.LLM_PROVIDER);
    const activeProvider = byId("active-provider");
    activeProvider.dataset.tone = data.assistant_ready ? "good" : "warn";
    setText(activeProvider, data.assistant_ready ? name : `${name} · нужен ключ`);
    setText(byId("bot-provider"), data.assistant_ready ? name : `${name} · нужен ключ`);
    setText(byId("bot-model"), data.active_model || "—");
    for (const secret of secretNames) {
      form.elements[secret].placeholder = data.configured[secret] ? "Задан" : "Не задан";
    }
    if (!edited) {
      for (const [fieldName, value] of Object.entries(data.settings)) {
        const field = form.elements[fieldName];
        if (field && field.value !== value) field.value = value;
      }
    }
    updateProvider();
    initialized = true;
    setBusy(busy);
    document.dispatchEvent(new CustomEvent("harness:status", { detail: data }));
  }

  async function refreshStatus() {
    const requestRevision = revision;
    try {
      const data = await request("status");
      if (requestRevision === revision) showStatus(data);
    } catch {
      if (requestRevision !== revision) return;
      showCore("unavailable");
      setText(botStatus, "Статус Telegram недоступен");
      setText(byId("environment-telegram"), "Недоступен");
      setText(byId("active-provider"), "Провайдер недоступен");
      byId("active-provider").dataset.tone = "warn";
      setText(byId("bot-provider"), "—");
      setText(byId("bot-model"), "—");
      botMessage.hidden = true;
      initialized = false;
      coreInstance = undefined;
      setBusy(busy);
    }
  }

  async function refreshDatabase() {
    if (route.page !== "settings") return;
    const data = await request("database").catch(() => null);
    const available = data?.status === "ok";
    setText(byId("database-status"), available ? "Доступна" : "Недоступна");
    byId("database-counts").hidden = !available;
    if (available) {
      for (const [name, element] of Object.entries(databaseFields)) {
        setText(element, String(data[name]));
      }
    }
  }

  async function refreshLogs() {
    if (route.page !== "activity" || !logs.open || loadingLogs || busy || document.hidden) return;
    loadingLogs = true;
    try {
      const data = await request("logs");
      const { scrollHeight, scrollTop, clientHeight } = logEntries;
      setText(logEntries, data.entries.join("\n") || "Пока нет записей.");
      if (scrollHeight - scrollTop - clientHeight < 12) logEntries.scrollTop = logEntries.scrollHeight;
    } catch {
      setText(logEntries, "Не удалось обновить журнал.");
    } finally {
      loadingLogs = false;
    }
  }

  function feedback(element, text, tone = "neutral") {
    element.dataset.tone = tone;
    setText(element, text);
  }

  function connectionError(error) {
    return error instanceof TypeError || error.name === "TimeoutError";
  }

  async function perform(element, message, action) {
    if (busy) return;
    revision += 1;
    setBusy(true);
    feedback(element, message);
    try {
      await action();
    } catch (error) {
      feedback(element, connectionError(error) ? "Не удалось связаться с сервером." : error.message, "error");
    } finally {
      setBusy(false);
      refreshLogs();
    }
  }

  function saveSettings(settings) {
    const output = byId("save-feedback");
    return perform(output, "Сохраняем…", async () => {
      const data = await request("settings", { settings });
      for (const secret of secretNames) form.elements[secret].value = "";
      key.readOnly = true;
      telegramToken.readOnly = true;
      edited = false;
      showStatus(data);
      feedback(output, "Настройки сохранены.");
    });
  }

  function restartBot() {
    const output = byId("restart-feedback");
    return perform(output, "Перезапускаем…", async () => {
      const data = await request("restart", {});
      showStatus(data);
      const accepted = ["running", "restarting"].includes(data.status);
      feedback(output, accepted ? "Команда принята." : labels[data.status], accepted ? "neutral" : "error");
    });
  }

  function restartCore() {
    const previous = coreInstance;
    return perform(coreFeedback, "Отправляем команду…", async () => {
      try {
        await request("restart-core", {}, 5000);
      } catch (error) {
        if (!connectionError(error)) throw error;
      }
      showCore("restarting");
      feedback(coreFeedback, "Ждём подключения…");
      const deadline = Date.now() + 30_000;
      while (Date.now() < deadline) {
        await new Promise(resolve => setTimeout(resolve, 1000));
        const data = await request("status", undefined, 2500).catch(() => null);
        if (data?.core?.instance && data.core.instance !== previous) {
          showStatus(data);
          feedback(coreFeedback, "Ядро снова работает.");
          return;
        }
      }
      showCore("unavailable");
      coreInstance = undefined;
      feedback(coreFeedback, "Ядро пока не ответило. Проверка продолжится.");
    });
  }

  async function refresh() {
    if (!busy && !document.hidden) await Promise.all([refreshStatus(), refreshDatabase(), refreshLogs()]);
    setTimeout(refresh, 5000);
  }

  window.harness = { byId, formatDate, providerName, request, setText, route: () => route };

  form.addEventListener("input", () => { edited = true; });
  form.addEventListener("change", (event) => {
    if (event.target.name === "LLM_PROVIDER") updateProvider();
  });
  byId("change-team-key").addEventListener("click", () => {
    key.readOnly = false;
    key.focus();
  });
  byId("change-telegram-token").addEventListener("click", () => {
    telegramToken.readOnly = false;
    telegramToken.focus();
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (busy || !initialized) return;
    const settings = Object.fromEntries(new FormData(form));
    for (const name of secretNames) {
      if (!settings[name]?.trim()) delete settings[name];
    }
    saveSettings(settings);
  });
  restartBotButton.addEventListener("click", restartBot);
  restartCoreButton.addEventListener("click", restartCore);
  logs.addEventListener("toggle", refreshLogs);
  window.addEventListener("hashchange", () => {
    readRoute(true);
    refreshDatabase();
    refreshLogs();
  });

  readRoute();
  refresh();
})();
