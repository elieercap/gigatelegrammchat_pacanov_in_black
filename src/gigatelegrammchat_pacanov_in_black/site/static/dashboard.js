(() => {
  const { byId, formatDate, providerName, request, setText, route } = window.harness;
  const number = new Intl.NumberFormat("ru-RU");
  const compact = new Intl.NumberFormat("ru-RU", { notation: "compact", maximumFractionDigits: 1 });
  const percent = new Intl.NumberFormat("ru-RU", { style: "percent", maximumFractionDigits: 1 });
  const shortDate = new Intl.DateTimeFormat("ru-RU", { timeZone: "UTC", day: "numeric", month: "short" });
  const fields = ["input_tokens", "cached_tokens", "output_tokens"];
  const colors = ["#087751", "#72a231", "#3d6fc4"];
  const providerColors = { gigachat: colors[0], openrouter: colors[2], other: "#668479" };
  const pageSize = 25;
  const sources = { telegram: "Telegram", admin_test: "Тестовый чат", system: "Ядро" };
  const actions = {
    registration: "Регистрация", register: "Регистрация", start: "Запуск бота",
    answer: "Сообщение", voice: "Голосовое", unread_mail: "Непрочитанные письма",
    reply_choice: "Быстрый ответ", chat: "Запрос к модели", transcribe: "Распознавание речи",
    transcribe_fallback: "Резервное распознавание речи", ocr: "Распознавание изображения",
    confirm: "Подтверждение", set_settings: "Настройки пользователя", settings: "Открытие настроек",
    delete_data: "Удаление данных", reset_session: "Сброс диалога", admin_status: "Статус админки",
    tool: "Инструмент", core_start: "Запуск ядра", core_restart: "Перезапуск ядра",
    settings_updated: "Настройки провайдера", telegram_restart: "Перезапуск Telegram",
  };
  const statuses = {
    ok: ["Успешно", "good"], denied: ["Отклонено", "warn"], cancelled: ["Отменено", "warn"],
    error: ["Ошибка", "error"], blocked: ["Отклонено", "warn"], pending: ["Ждёт подтверждения", "warn"],
  };
  const chartSeries = new Map();
  let offset = 0;
  let generation = 0;
  let pending;
  let previous;
  let journalEvents = [];
  let botEvents = [];
  let activeProvider;

  function node(tag, value, className) {
    const element = document.createElement(tag);
    if (value !== undefined) element.textContent = value;
    if (className) element.className = className;
    return element;
  }

  function link(label, href) {
    const element = node("a", label);
    element.href = href;
    return element;
  }

  function chip(label, tone) {
    const element = node("span", label, "status-chip");
    element.dataset.tone = tone;
    return element;
  }

  function displayDate(day) {
    return shortDate.format(new Date(`${day}T00:00:00Z`));
  }

  function table(id, rows, columns, empty = "Пока нет записей.") {
    const tbody = byId(id);
    if (!rows.length) {
      const row = node("tr");
      const cell = node("td", empty);
      cell.colSpan = columns;
      row.append(cell);
      tbody.replaceChildren(row);
      return;
    }
    const items = rows.map((row) => {
      const tr = node("tr");
      for (const value of row) {
        const td = node("td");
        td.append(value ?? "—");
        tr.append(td);
      }
      return tr;
    });
    tbody.replaceChildren(...items);
  }

  const modelCalls = (events) => events.filter(({ provider, model }) => provider && model);
  const eventStatus = ({ status }) => chip(...(statuses[status] ?? [status ?? "—", "neutral"]));
  const eventAction = ({ action, tool }) => [actions[action] ?? action, tool].filter(Boolean).join(" · ");
  const eventModel = ({ provider, model }) => {
    if (!provider) return "—";
    const cell = node("span", providerName(provider), "table-model");
    if (model) cell.append(node("span", model, "table-muted"));
    return cell;
  };

  function drawLineChart(canvas, series) {
    const rect = canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const ratio = window.devicePixelRatio || 1;
    const width = Math.round(rect.width);
    const height = Math.round(rect.height);
    canvas.width = width * ratio;
    canvas.height = height * ratio;
    const ctx = canvas.getContext("2d");
    ctx.scale(ratio, ratio);
    ctx.font = "11px system-ui, sans-serif";
    ctx.fillStyle = "#50645c";
    const max = Math.max(4, ...series.flatMap((day) => fields.map((field) => day[field])));
    const unit = 10 ** Math.floor(Math.log10(max / 4));
    const step = Math.ceil(max / (unit * 4)) * unit;
    const top = 14;
    const left = Math.ceil(ctx.measureText(compact.format(step * 4)).width) + 10;
    const right = width - 18;
    const bottom = height - 23;
    const x = (index) => left + index / (series.length - 1) * (right - left);
    const y = (value) => bottom - value * (bottom - top) / (step * 4);
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    ctx.strokeStyle = "#dae6de";
    for (let tick = 0; tick <= 4; tick += 1) {
      const value = step * tick;
      const py = y(value);
      ctx.beginPath();
      ctx.moveTo(left, py);
      ctx.lineTo(right, py);
      ctx.stroke();
      ctx.fillText(compact.format(value), left - 5, py);
    }
    ctx.textBaseline = "bottom";
    const indices = new Set([0, series.length - 1]);
    const intervalCount = Math.min(series.length - 1, Math.max(1, Math.floor((right - left) / 88)));
    for (let index = 1; index < intervalCount; index += 1) {
      indices.add(Math.round(index * (series.length - 1) / intervalCount));
    }
    for (const index of indices) {
      ctx.textAlign = index === 0 ? "left" : index === series.length - 1 ? "right" : "center";
      ctx.fillText(displayDate(series[index].date), x(index), height - 1);
    }
    const trace = (field) => {
      ctx.moveTo(x(0), y(series[0][field]));
      for (let index = 1; index < series.length; index += 1) ctx.lineTo(x(index), y(series[index][field]));
    };
    ctx.beginPath();
    trace(fields[0]);
    ctx.lineTo(right, bottom);
    ctx.lineTo(left, bottom);
    ctx.closePath();
    ctx.fillStyle = "#e3f3e9";
    ctx.fill();
    fields.forEach((field, index) => {
      ctx.beginPath();
      trace(field);
      ctx.strokeStyle = colors[index];
      ctx.lineWidth = 2;
      ctx.lineJoin = "round";
      ctx.setLineDash([[], [6, 3], [2, 3]][index]);
      ctx.stroke();
    });
  }

  const observer = new ResizeObserver((entries) => {
    for (const { target } of entries) {
      const series = chartSeries.get(target);
      if (series && !target.hidden) drawLineChart(target, series);
    }
  });

  function showLineChart(prefix, series) {
    const canvas = byId(`${prefix}-chart`);
    const status = byId(`${prefix}-chart-status`);
    const hasTokens = series.some((day) => fields.some((field) => day[field] > 0));
    canvas.hidden = !hasTokens;
    status.hidden = hasTokens;
    setText(status, "Нет данных о токенах за этот период.");
    byId(`${prefix}-chart-data`).hidden = !hasTokens;
    if (!hasTokens) {
      chartSeries.delete(canvas);
      return;
    }
    table(`${prefix}-chart-rows`, series.map((day) => [
      displayDate(day.date), ...fields.map((field) => number.format(day[field])),
    ]), 4);
    if (!chartSeries.has(canvas)) observer.observe(canvas);
    chartSeries.set(canvas, series);
    drawLineChart(canvas, series);
  }

  function showProviders(providers) {
    const total = providers.reduce((sum, item) => sum + item.calls, 0);
    byId("provider-mix").hidden = !total;
    byId("provider-chart-status").hidden = Boolean(total);
    setText(byId("provider-chart-status"), "За этот период запросов не было.");
    if (!total) return;
    const legend = byId("provider-chart-legend");
    const canvas = byId("provider-chart");
    const ratio = window.devicePixelRatio || 1;
    canvas.width = canvas.height = 160 * ratio;
    const ctx = canvas.getContext("2d");
    ctx.scale(ratio, ratio);
    ctx.lineWidth = 21;
    let angle = -Math.PI / 2;
    const rows = providers.map(({ provider, calls }) => {
      const key = Object.hasOwn(providerColors, provider) ? provider : "other";
      const share = calls / total;
      const next = angle + Math.PI * 2 * share;
      ctx.beginPath();
      ctx.arc(80, 80, 64, angle, next);
      ctx.strokeStyle = providerColors[key];
      ctx.stroke();
      angle = next;
      const label = node("li", `${providerName(provider)} · ${number.format(calls)} (${percent.format(share)})`);
      label.dataset.provider = key;
      return label;
    });
    const label = byId("provider-total");
    setText(label, number.format(total));
    label.title = `Всего запросов: ${number.format(total)}`;
    legend.replaceChildren(...rows);
  }

  function showOverview(data) {
    setText(byId("metric-users"), number.format(data.telegram_user_count));
    for (const [index, id] of ["metric-input", "metric-cached", "metric-output"].entries()) {
      const total = data.series.reduce((sum, day) => sum + day[fields[index]], 0);
      setText(byId(id), number.format(total));
    }
    showLineChart("usage", data.series);
    showProviders(data.providers);
    table("overview-events", data.events.slice(0, 5).map((event) => [
      formatDate(event.at), sources[event.source], eventAction(event), eventStatus(event),
    ]), 4);
  }

  function refreshLastCall() {
    const latest = botEvents.find((event) => event.provider === activeProvider);
    const output = byId("bot-last-call");
    if (!latest) {
      setText(output, "Пока нет записей");
      return;
    }
    output.replaceChildren(eventStatus(latest), node("span", formatDate(latest.at), "table-muted"));
  }

  function showBot(data) {
    botEvents = modelCalls(data.events);
    refreshLastCall();
    table("bot-calls", botEvents.slice(0, 10).map((event) => [
      formatDate(event.at), sources[event.source], providerName(event.provider), node("span", event.model, "table-model"), eventStatus(event),
    ]), 5, "В журнале пока нет запросов к моделям.");
  }

  function showActivity() {
    const source = byId("activity-source").value;
    const events = source ? journalEvents.filter((event) => event.source === source) : journalEvents;
    table("activity-rows", events.map((event) => [
      formatDate(event.at), sources[event.source], eventAction(event),
      event.telegram_user_id ? link(event.telegram_user_id, `#users/${event.telegram_user_id}`) : "—",
      eventModel(event), eventStatus(event),
    ]), 6);
  }

  function showUsers(data) {
    if (offset > 0 && !data.users.length && offset >= data.matched_user_count) {
      offset = Math.max(0, Math.ceil(data.matched_user_count / pageSize) - 1) * pageSize;
      load();
      return;
    }
    setText(byId("users-caption"), `Зарегистрировано: ${number.format(data.telegram_user_count)}`);
    table("user-rows", data.users.map((user) => {
      const id = node("span");
      id.append(link(user.telegram_user_id, `#users/${user.telegram_user_id}`));
      if (!user.registered) id.append(node("span", "Без регистрации", "table-muted"));
      return [
        id, formatDate(user.last_seen), ...fields.map((field) => number.format(user[field])),
        number.format(new Set(user.models.map(({ provider, model }) => `${provider}/${model}`)).size),
      ];
    }), 6, "Пока нет пользователей с известным Telegram ID.");
    byId("user-pagination").hidden = data.matched_user_count <= pageSize;
    byId("user-prev").disabled = offset === 0;
    byId("user-next").disabled = offset + pageSize >= data.matched_user_count;
    setText(byId("user-page"), `${offset + 1}–${offset + data.users.length} из ${number.format(data.matched_user_count)}`);
  }

  function showUser(data) {
    const user = data.users[0];
    byId("user-detail").hidden = !user;
    byId("user-feedback").hidden = Boolean(user);
    if (!user) {
      setText(byId("user-feedback"), "Пользователь с таким Telegram ID не найден.");
      return;
    }
    const registration = byId("user-registration");
    registration.dataset.tone = user.registered ? "good" : "neutral";
    setText(registration, user.registered ? "Зарегистрирован" : "Без регистрации");
    setText(byId("user-last-seen"), formatDate(user.last_seen));
    for (const [index, id] of ["user-input", "user-cached", "user-output"].entries()) {
      setText(byId(id), number.format(user[fields[index]]));
    }
    showLineChart("user", data.series);
    const models = new Map();
    for (const model of user.models) {
      const key = JSON.stringify([model.provider, model.model]);
      const total = models.get(key) ?? { provider: model.provider, model: model.model, counts: [0, 0, 0], cacheReports: 0 };
      for (const [index, field] of fields.entries()) total.counts[index] += model[field];
      total.cacheReports += model.cached_usage_calls;
      models.set(key, total);
    }
    table("user-models", [...models.values()].map(({ counts, cacheReports, ...model }) => [
      eventModel(model), ...counts.map((count, index) => index === 1 && !cacheReports ? "—" : number.format(count)),
    ]), 4, "Запросов к моделям пока нет.");
    table("user-activity", data.events.map((event) => [
      formatDate(event.at), eventAction(event), eventModel(event), eventStatus(event),
    ]), 4);
  }

  function showEnvironment(data) {
    const names = { local: "Локально", development: "dev", production: "production" };
    setText(byId("environment-chip"), names[data.environment] ?? "Окружение");
    setText(byId("environment-ref"), data.ref ?? (data.environment === "local" ? "Локально" : "—"));
    const revision = byId("deploy-revision");
    setText(revision, data.revision?.slice(0, 9) ?? "—");
    revision.title = data.revision ?? "";
    setText(byId("deploy-time"), formatDate(data.deployed_at));
    const password = byId("password-configured");
    setText(password, data.password_configured ? "Задан в окружении" : "Временный");
    password.dataset.tone = data.password_configured ? "good" : "warn";
    const actions = byId("deploy-actions");
    actions.hidden = !data.actions_url;
    if (data.actions_url) actions.href = data.actions_url;
    setText(byId("deploy-feedback"), data.environment === "local" ? "Приложение запущено локально." : "");
    table("deployment-rows", data.deployments.map((entry) => [
      formatDate(entry.deployed_at), link(entry.revision.slice(0, 9), entry.actions_url), entry.ref, chip("Успешно", "good"),
    ]), 4, "Записей об успешных деплоях пока нет.");
  }

  const renders = { overview: showOverview, bot: showBot, activity: (data) => {
    journalEvents = data.events;
    showActivity();
  }};

  function updateUserRoute(userId) {
    byId("users-back").hidden = byId("user-feedback").hidden = !userId;
    byId("users-list").hidden = Boolean(userId);
    byId("user-detail").hidden = true;
    byId("telegram-id-search").value = userId;
    if (userId) setText(byId("user-feedback"), "Загрузка…");
  }

  function showError(page, userId, message) {
    if (page === "overview") {
      for (const id of ["metric-users", "metric-input", "metric-cached", "metric-output"]) setText(byId(id), "—");
      for (const id of ["usage-chart", "usage-chart-data", "provider-mix"]) byId(id).hidden = true;
      for (const id of ["usage-chart-status", "provider-chart-status"]) {
        byId(id).hidden = false;
        setText(byId(id), message);
      }
      table("overview-events", [], 4, message);
    }
    if (page === "users" && userId) {
      byId("user-detail").hidden = true;
      byId("user-feedback").hidden = false;
      setText(byId("user-feedback"), message);
    } else if (page === "users") {
      byId("user-pagination").hidden = true;
      table("user-rows", [], 6, message);
    }
    if (page === "activity") table("activity-rows", [], 6, message);
    if (page === "bot") table("bot-calls", [], 5, message);
    if (page === "environment") {
      setText(byId("deploy-feedback"), message);
      table("deployment-rows", [], 4, message);
    }
  }

  async function load() {
    const { page, userId } = route();
    if (!["overview", "users", "environment", "activity", "bot"].includes(page)) return;
    const days = page === "overview" ? byId("overview-period").value : byId("user-period").value;
    const query = new URLSearchParams({ days, limit: page === "users" && !userId ? pageSize : 1 });
    if (userId) query.set("telegram_id", userId);
    if (page === "users" && !userId) query.set("offset", offset);
    const path = page === "environment" ? "environment" : `usage?${query}`;
    const key = `${page}/${path}`;
    if (pending === key) return;
    pending = key;
    const current = ++generation;
    try {
      const data = await request(path);
      if (current !== generation) return;
      const signature = JSON.stringify(data);
      if (previous?.key === key && previous.signature === signature) return;
      previous = { key, signature };
      if (page === "environment") showEnvironment(data);
      else if (page === "users") (userId ? showUser : showUsers)(data);
      else renders[page](data);
    } catch (error) {
      if (current !== generation) return;
      previous = undefined;
      const message = error instanceof TypeError || error.name === "TimeoutError" ? "Не удалось связаться с сервером." : error.message;
      showError(page, userId, message);
    } finally {
      if (current === generation) pending = undefined;
    }
  }

  function navigate() {
    generation += 1;
    pending = previous = undefined;
    offset = 0;
    const { page, userId } = route();
    if (page === "users") updateUserRoute(userId);
    load();
  }

  document.addEventListener("harness:navigate", navigate);
  document.addEventListener("harness:status", ({ detail }) => {
    if (activeProvider === detail.settings.LLM_PROVIDER) return;
    activeProvider = detail.settings.LLM_PROVIDER;
    refreshLastCall();
  });
  byId("overview-period").addEventListener("change", load);
  byId("user-period").addEventListener("change", load);
  byId("activity-source").addEventListener("change", showActivity);
  byId("user-search").addEventListener("submit", (event) => {
    event.preventDefault();
    location.hash = `users/${byId("telegram-id-search").value}`;
  });
  byId("user-prev").addEventListener("click", () => { offset = Math.max(0, offset - pageSize); load(); });
  byId("user-next").addEventListener("click", () => { offset += pageSize; load(); });
  request("environment").then((data) => {
    const names = { local: "Локально", development: "dev", production: "production" };
    setText(byId("environment-chip"), names[data.environment] ?? "Окружение");
  }).catch(() => undefined);
  navigate();
  setInterval(() => { if (!document.hidden) load(); }, 12_000);
})();
