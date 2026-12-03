(() => {
  const form = document.getElementById("test-chat-form");
  const section = form?.closest("[data-page]");
  if (!section) return;

  const list = document.getElementById("test-chat-list");
  const messages = document.getElementById("test-chat-messages");
  const feedback = document.getElementById("test-chat-feedback");
  const input = document.getElementById("test-chat-input");
  const create = document.getElementById("test-chat-new");
  const send = document.getElementById("test-chat-send");
  const remove = document.getElementById("test-chat-delete");
  const drafts = new Map();
  let chats = [];
  let activeChat;
  let turns = [];
  let busy = false;
  let loaded = false;

  async function request(path = "", method = "GET", body) {
    const timeout = body ? 90_000 : 5_000;
    const options = { method, cache: "no-store", signal: AbortSignal.timeout(timeout) };
    if (method !== "GET") options.headers = { "X-Admin-Request": "1" };
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    const response = await fetch(`/api/test-chats${path}`, options);
    if (response.status === 204) return;
    const data = await response.json().catch(() => ({}));
    if (response.ok) return data;
    const detail = response.status === 401 ? "Войдите в админку заново." : data.detail;
    const error = new Error(typeof detail === "string" ? detail : "Не удалось выполнить запрос.");
    error.status = response.status;
    throw error;
  }

  function showFeedback(text = "", tone = "neutral") {
    feedback.textContent = text;
    feedback.dataset.tone = tone;
  }

  function updateControls() {
    create.disabled = busy || !loaded;
    remove.disabled = input.disabled = busy || !activeChat;
    send.disabled = input.disabled || !input.value.trim();
    for (const button of section.querySelectorAll("[data-test-chat-action]")) button.disabled = busy;
  }

  function element(tag, className, content) {
    const node = document.createElement(tag);
    node.className = className;
    if (content !== undefined) node.textContent = content;
    return node;
  }

  function renderChats() {
    list.replaceChildren();
    for (const id of chats) {
      const item = element("li", "");
      const button = element("button", "test-chat-tab", `Чат ${id}`);
      button.type = "button";
      button.dataset.testChatAction = "select";
      if (id === activeChat) button.setAttribute("aria-current", "true");
      button.addEventListener("click", async () => {
        if (await run("Загружаем историю…", () => selectChat(id))) input.focus();
      });
      item.append(button);
      list.append(item);
    }
  }

  function addMessage(role, text) {
    const row = element("article", `test-chat-message test-chat-message-${role}`);
    row.append(
      element("p", "test-chat-author", role === "user" ? "Вы" : "Ассистент"),
      element("p", "test-chat-text", text),
    );
    messages.append(row);
    return row;
  }

  function addTurn(turn, userMessage = addMessage("user", turn.user)) {
    userMessage.querySelector(".test-chat-text").textContent = turn.user;
    const reply = addMessage("assistant", turn.assistant);
    if (!turn.reply_buttons) return;
    const choices = element("div", "test-chat-choices");
    const { id, options } = turn.reply_buttons;
    choices.dataset.choiceId = id;
    for (const [option, label] of options.entries()) {
      const button = element("button", "button", label);
      button.type = "button";
      button.dataset.testChatAction = "reply";
      button.addEventListener("click", () => sendTurn("choices", { choice_id: id, option }, label));
      choices.append(button);
    }
    reply.append(choices);
  }

  function scrollToLatest() {
    messages.scrollTop = messages.scrollHeight;
  }

  function renderMessages() {
    messages.replaceChildren();
    if (!turns.length) {
      const text = activeChat ? "Отправьте первое сообщение." : "Создайте тестовый чат.";
      messages.append(element("p", "test-chat-empty", text));
    }
    for (const turn of turns) addTurn(turn);
    scrollToLatest();
    updateControls();
  }

  async function selectChat(id) {
    const data = id ? await request(`/${id}`) : { turns: [] };
    if (activeChat) drafts.set(activeChat, input.value);
    activeChat = id;
    input.value = drafts.get(id) || "";
    turns = data.turns;
    renderChats();
    renderMessages();
  }

  async function refreshChats() {
    ({ chats } = await request());
    await selectChat(chats.includes(activeChat) ? activeChat : chats[0]);
  }

  async function run(status, action) {
    if (busy) return false;
    busy = true;
    showFeedback(status);
    updateControls();
    try {
      await action();
      showFeedback();
      return true;
    } catch (error) {
      const network = error instanceof TypeError || error.name === "TimeoutError";
      showFeedback(network ? "Не удалось связаться с сервером." : error.message, "error");
      return false;
    } finally {
      busy = false;
      updateControls();
    }
  }

  async function sendTurn(path, payload, pending) {
    if (!activeChat || busy) return;
    const choiceId = payload.choice_id;
    await run("Ассистент отвечает…", async () => {
      messages.querySelector(".test-chat-empty")?.remove();
      const pendingMessage = addMessage("user", pending);
      scrollToLatest();
      try {
        const turn = await request(`/${activeChat}/${path}`, "POST", payload);
        if (path === "messages") input.value = "";
        if (choiceId) removeChoice(choiceId);
        turns.push(turn);
        addTurn(turn, pendingMessage);
      } catch (error) {
        pendingMessage.remove();
        if (choiceId && error.status === 409) removeChoice(choiceId);
        if (!turns.length) renderMessages();
        throw error;
      } finally {
        scrollToLatest();
      }
    });
    input.focus();
  }

  function removeChoice(choiceId) {
    const previous = turns.find((entry) => entry.reply_buttons?.id === choiceId);
    if (previous) delete previous.reply_buttons;
    messages.querySelector(`[data-choice-id="${CSS.escape(choiceId)}"]`)?.remove();
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (text) sendTurn("messages", { text }, text);
  });
  input.addEventListener("keydown", (event) => {
    if (event.isComposing || event.key !== "Enter" || !(event.ctrlKey || event.metaKey)) return;
    event.preventDefault();
    if (!send.disabled) form.requestSubmit(send);
  });
  input.addEventListener("input", updateControls);
  create.addEventListener("click", async () => {
    const created = await run("Создаём чат…", async () => {
      const { id } = await request("", "POST");
      chats = [id, ...chats];
      await selectChat(id);
    });
    if (created) input.focus();
  });
  remove.addEventListener("click", async () => {
    if (!activeChat || !window.confirm(`Удалить чат ${activeChat} и его историю?`)) return;
    const deleted = await run("Удаляем чат…", async () => {
      await request(`/${activeChat}`, "DELETE");
      drafts.delete(activeChat);
      chats = chats.filter((id) => id !== activeChat);
      activeChat = undefined;
      input.value = "";
      turns = [];
      renderChats();
      renderMessages();
      await selectChat(chats[0]);
    });
    if (deleted) create.focus();
  });

  async function loadChats() {
    if (section.hidden || busy) return;
    if (loaded) {
      scrollToLatest();
      return;
    }
    loaded = await run("Загружаем чаты…", refreshChats);
    updateControls();
    if (loaded) return;
    const retry = element("button", "button test-chat-empty", "Загрузить чаты снова");
    retry.type = "button";
    retry.addEventListener("click", loadChats);
    messages.replaceChildren(retry);
  }

  const visibility = new MutationObserver(loadChats);
  visibility.observe(section, { attributes: true, attributeFilter: ["hidden"] });
  loadChats();
})();
