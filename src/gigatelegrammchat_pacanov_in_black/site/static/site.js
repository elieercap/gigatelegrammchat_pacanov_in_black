const byId = (id) => document.getElementById(id);
const form = byId("settings-form");
const provider = form.elements.LLM_PROVIDER;
const providerFields = form.querySelectorAll("[data-provider]");
const botStatus = byId("bot-status");
const botMessage = byId("bot-message");
const coreStatus = byId("core-status");
const coreFeedback = byId("core-feedback");
const restartCoreButton = byId("restart-core");
const botControls = [byId("settings-fields"), byId("save"), byId("restart")];
const databaseStatus = byId("database-status");
const databaseCounts = byId("database-counts");
const databaseFields = {
  pending_confirmations: byId("pending-confirmations"),
  shopping_items: byId("shopping-items"),
  todo_items: byId("todo-items"),
  users: byId("user-count"),
  sessions: byId("session-count"),
  messages: byId("message-count"),
};
const logs = byId("logs");
const logEntries = byId("log-entries");
const secrets = ["BOT_TOKEN", "OPENROUTER_API_KEY", "TEAM_KEY"];
const labels = {
  unconfigured: "Нужны настройки",
  running: "Запущен",
  restarting: "Перезапуск…",
  stopped: "Остановлен",
  error: "Ошибка",
  unavailable: "Статус недоступен",
};
let initialized = false;
let busy = false;
let edited = false;
let revision = 0;
let coreInstance;
let loadingLogs = false;

function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

function updateProvider() {
  for (const group of providerFields) {
    group.hidden = group.disabled = group.dataset.provider !== provider.value;
  }
}

function setBusy(value) {
  busy = value;
  for (const control of botControls) control.disabled = busy || !initialized;
  restartCoreButton.disabled = busy || !coreInstance;
}

function showProcess(element, { status, pid }) {
  const label = labels[status] ?? labels.unavailable;
  setText(element, pid ? `${label} · PID ${pid}` : label);
}

function showStatus(data) {
  showProcess(botStatus, data);
  const showDetails = data.message && !["running", "stopped"].includes(data.status);
  setText(botMessage, showDetails ? data.message : "");
  botMessage.hidden = !showDetails;
  showProcess(coreStatus, data.core);
  coreInstance = data.core.instance;
  for (const name of secrets) {
    form.elements[name].placeholder = data.configured[name] ? "Задан" : "Не задан";
  }
  if (!edited) {
    for (const [name, value] of Object.entries(data.settings)) {
      const field = form.elements[name];
      if (field.value !== value) field.value = value;
    }
    updateProvider();
  }
  initialized = true;
  setBusy(busy);
}

async function request(path, body, timeout = body ? 15_000 : 3000) {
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
  throw new Error(detail || "Сервер не выполнил запрос. Попробуйте ещё раз.");
}

async function refreshStatus() {
  const requestRevision = revision;
  try {
    const data = await request("status");
    if (requestRevision === revision) showStatus(data);
  } catch {
    if (requestRevision !== revision) return;
    showProcess(botStatus, { status: "unavailable" });
    showProcess(coreStatus, { status: "unavailable" });
    botMessage.hidden = true;
    coreInstance = undefined;
    setBusy(busy);
  }
}

async function refreshDatabase() {
  const requestRevision = revision;
  const data = await request("database").catch(() => null);
  if (requestRevision !== revision) return;
  const available = data?.status === "ok" && Object.keys(databaseFields).every((name) => (
    Number.isSafeInteger(data[name]) && data[name] >= 0
  ));
  setText(databaseStatus, available ? "Доступна" : "Недоступна");
  databaseCounts.hidden = !available;
  if (available) {
    for (const [name, element] of Object.entries(databaseFields)) {
      setText(element, String(data[name]));
    }
  }
}

async function refreshLogs() {
  if (!logs.open || loadingLogs || busy || document.hidden) return;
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

function restartBot(settings) {
  const element = byId(settings ? "save-feedback" : "restart-feedback");
  return perform(element, "Перезапускаем…", async () => {
    const data = await request("restart", settings ? { settings } : {});
    if (settings) {
      for (const name of secrets) form.elements[name].value = "";
      edited = false;
    }
    showStatus(data);
    const results = { running: "Перезапуск выполнен.", restarting: "Команда принята." };
    const result = results[data.status] ?? data.message ?? labels[data.status];
    feedback(element, settings ? `Настройки сохранены. ${result}` : result, results[data.status] ? "neutral" : "error");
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
    showProcess(coreStatus, { status: "restarting" });
    feedback(coreFeedback, "Ждём подключения…");
    const deadline = Date.now() + 30_000;
    while (Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 1000));
      const data = await request("status").catch(() => null);
      if (data?.core?.instance && data.core.instance !== previous) {
        showStatus(data);
        feedback(coreFeedback, "Ядро снова работает.");
        return;
      }
    }
    showProcess(coreStatus, { status: "unavailable" });
    coreInstance = undefined;
    feedback(coreFeedback, "Ядро пока не ответило. Проверка продолжится.");
  });
}

async function refresh() {
  if (!busy && !document.hidden) await Promise.all([refreshStatus(), refreshDatabase(), refreshLogs()]);
  setTimeout(refresh, 5000);
}

form.addEventListener("input", () => { edited = true; });
provider.addEventListener("change", updateProvider);
form.addEventListener("submit", (event) => {
  event.preventDefault();
  if (busy || !initialized) return;
  const settings = Object.fromEntries(new FormData(form));
  for (const name of secrets) {
    if (!settings[name]?.trim()) delete settings[name];
  }
  restartBot(settings);
});
byId("restart").addEventListener("click", () => restartBot());
restartCoreButton.addEventListener("click", restartCore);
logs.addEventListener("toggle", refreshLogs);

refresh();
