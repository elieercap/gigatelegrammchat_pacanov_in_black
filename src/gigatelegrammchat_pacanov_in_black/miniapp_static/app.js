"use strict";

(() => {
  const tg = window.Telegram && window.Telegram.WebApp;
  const initData = tg ? tg.initData : "";
  const state = { period: "today", data: null, busy: false };
  const $ = (id) => document.getElementById(id);
  const CALENDAR_NOTES = {
    no_access: "Календари доступны только владельцу аккаунта.",
    not_configured: "Календари пока не подключены.",
    unavailable: "Календари сейчас недоступны. Попробуйте обновить.",
  };
  const MAIL_NOTES = {
    no_access: "Почта доступна только владельцу аккаунта.",
    not_configured: "Почта пока не подключена.",
    unavailable: "Почта сейчас недоступна. Попробуйте обновить.",
  };
  let mailBusy = false;

  function haptic(kind) {
    try {
      if (!tg || !tg.HapticFeedback) return;
      if (kind === "success" || kind === "error") tg.HapticFeedback.notificationOccurred(kind);
      else tg.HapticFeedback.impactOccurred("light");
    } catch (_) { /* старые клиенты Telegram */ }
  }

  let toastTimer = 0;
  function toast(text) {
    const box = $("toast");
    box.textContent = text;
    box.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { box.hidden = true; }, 2600);
  }

  async function api(path, body) {
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Telegram-Init-Data": initData },
      body: JSON.stringify(body || {}),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = typeof payload.detail === "string" ? payload.detail : "Не получилось. Попробуйте ещё раз.";
      throw new Error(detail);
    }
    return payload;
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function emptyRow(text) {
    const li = el("li");
    li.append(el("span", "empty", text));
    return li;
  }

  // «чт 03.12 10:00–11:00» → «10:00–11:00» для одного дня; для недели оставляем день.
  function eventTime(when) {
    if (state.period === "week") return when;
    const match = when.match(/^\S+ \d\d\.\d\d,? (.*)$/);
    return match ? match[1] : when;
  }

  function renderEvents() {
    const list = $("events");
    const calendar = state.data.calendar;
    list.replaceChildren();
    if (calendar.status !== "ok") {
      list.append(emptyRow(CALENDAR_NOTES[calendar.status] || CALENDAR_NOTES.unavailable));
      return;
    }
    for (const note of calendar.errors || []) list.append(emptyRow(note));
    if (!calendar.events.length) {
      list.append(emptyRow(state.period === "week" ? "На неделе событий нет." : "Событий нет."));
      return;
    }
    for (const event of calendar.events) {
      const li = el("li");
      const family = event.calendar.includes("Семья");
      li.append(
        el("span", "time", eventTime(event.when)),
        el("span", "title", event.title),
        el("span", `tag ${family ? "family" : "work"}`, event.calendar.replace(/[[\]]/g, "")),
      );
      list.append(li);
    }
  }

  // «чт 03.12 18:40» → «03.12 18:40»
  function mailTime(date) {
    const match = (date || "").match(/^\S+ (\d\d\.\d\d \d\d:\d\d)$/);
    return match ? match[1] : (date || "");
  }

  function renderMail(mail) {
    const list = $("mail");
    list.replaceChildren();
    $("mail-count").textContent = "";
    if (!mail || mail.status !== "ok") {
      list.append(emptyRow(MAIL_NOTES[(mail || {}).status] || MAIL_NOTES.unavailable));
      return;
    }
    if (!mail.unread_total) {
      list.append(emptyRow("Непрочитанных писем нет."));
      return;
    }
    $("mail-count").textContent = `· непрочитанных ${mail.estimate ? "около " : ""}${mail.unread_total}`;
    for (const item of mail.emails) {
      const li = el("li", "mail");
      const body = el("div", "mail-body");
      body.append(el("span", "title", item.subject));
      const details = item.snippet ? `${item.from} — ${item.snippet}` : item.from;
      if (details) body.append(el("span", "sub", details));
      li.append(el("span", "time", mailTime(item.date)), body);
      list.append(li);
    }
  }

  async function loadMail() {
    if (mailBusy) return;
    mailBusy = true;
    try {
      renderMail(await api("/api/webapp/mail"));
    } catch (_) {
      renderMail(null);
    } finally {
      mailBusy = false;
    }
  }

  function renderAlarms() {
    const list = $("alarms");
    list.replaceChildren();
    if (!state.data.alarms.length) {
      list.append(emptyRow("Будильников нет."));
      return;
    }
    for (const alarm of state.data.alarms) {
      const li = el("li");
      const cancel = el("button", "remove", "Отменить");
      cancel.type = "button";
      cancel.addEventListener("click", async () => {
        cancel.disabled = true;
        try {
          const result = await api(`/api/webapp/alarms/${alarm.alarm_id}/cancel`);
          state.data.alarms = result.alarms;
          haptic("success");
          renderAlarms();
        } catch (error) {
          haptic("error");
          toast(error.message);
          cancel.disabled = false;
        }
      });
      li.append(el("span", "time", alarm.when), el("span", "title", alarm.text), cancel);
      list.append(li);
    }
  }

  function renderList(kind) {
    const list = $(kind);
    const items = [...state.data[kind]].sort((a, b) => Number(a.done) - Number(b.done));
    const open = items.filter((item) => !item.done).length;
    const label = kind === "todo"
      ? (open ? `осталось ${open}` : "всё сделано")
      : (open ? `купить ${open}` : "всё куплено");
    $(`${kind}-count`).textContent = items.length ? `· ${label}` : "";
    list.replaceChildren();
    if (!items.length) {
      list.append(emptyRow(kind === "todo" ? "Дел нет." : "Список покупок пуст."));
      return;
    }
    for (const item of items) {
      const li = el("li", item.done ? "done" : "");
      const box = el("input", "check");
      box.type = "checkbox";
      box.checked = item.done;
      box.setAttribute("aria-label", item.title);
      box.addEventListener("change", async () => {
        const done = box.checked;
        li.classList.toggle("done", done);
        haptic();
        try {
          const result = await api(`/api/webapp/lists/${kind}/${item.id}`, { done });
          state.data[kind] = result.items;
          renderList(kind);
        } catch (error) {
          box.checked = !done;
          li.classList.toggle("done", !done);
          haptic("error");
          toast(error.message);
        }
      });
      li.append(box, el("span", "title", item.title));
      list.append(li);
    }
  }

  function renderSubtitle() {
    const user = tg && tg.initDataUnsafe && tg.initDataUnsafe.user;
    const calendar = state.data.calendar;
    const day = calendar.status === "ok" && calendar.period
      ? calendar.period.replace(/^[^:]+:\s*/, "")
      : new Date().toLocaleDateString("ru-RU", { weekday: "long", day: "numeric", month: "long", timeZone: "Asia/Yakutsk" });
    $("subtitle").textContent = user && user.first_name ? `${user.first_name}, ${day}` : day;
  }

  function render() {
    renderSubtitle();
    renderEvents();
    renderAlarms();
    renderList("todo");
    renderList("shopping");
    document.querySelector(".app").setAttribute("aria-busy", "false");
  }

  async function load() {
    if (state.busy) return;
    state.busy = true;
    $("refresh").classList.add("spinning");
    try {
      state.data = await api("/api/webapp/state", { period: state.period });
      render();
    } catch (error) {
      toast(error.message);
    } finally {
      state.busy = false;
      $("refresh").classList.remove("spinning");
    }
  }

  function setPeriod(period) {
    state.period = period;
    for (const tab of document.querySelectorAll(".segments button")) {
      tab.setAttribute("aria-selected", String(tab.dataset.period === period));
    }
    haptic();
    load();
  }

  function bindForms() {
    for (const form of document.querySelectorAll("form.add")) {
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const input = form.elements.title;
        const button = form.querySelector("button");
        const title = input.value.trim();
        if (!title) return;
        button.disabled = true;
        try {
          const result = await api(`/api/webapp/lists/${form.dataset.kind}`, { title });
          state.data[form.dataset.kind] = result.items;
          input.value = "";
          haptic("success");
          renderList(form.dataset.kind);
        } catch (error) {
          haptic("error");
          toast(error.message);
        } finally {
          button.disabled = false;
        }
      });
    }
  }

  function showOutsideTelegram() {
    const app = document.querySelector(".app");
    const notice = el("div", "notice");
    notice.append(el("strong", "", "Откройте «Мой день» в Telegram"), el("span", "", "Кнопка меню в чате с ботом или команда /app."));
    app.replaceChildren(notice);
    app.setAttribute("aria-busy", "false");
  }

  document.addEventListener("DOMContentLoaded", () => {
    if (!initData) {
      showOutsideTelegram();
      return;
    }
    try {
      tg.ready();
      tg.expand();
      if (tg.setHeaderColor) tg.setHeaderColor("secondary_bg_color");
      if (tg.setBackgroundColor) tg.setBackgroundColor("secondary_bg_color");
    } catch (_) { /* методы зависят от версии клиента */ }
    for (const tab of document.querySelectorAll(".segments button")) {
      tab.addEventListener("click", () => setPeriod(tab.dataset.period));
    }
    $("refresh").addEventListener("click", () => { load(); loadMail(); });
    bindForms();
    load();
    loadMail();
  });
})();
