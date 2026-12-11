(() => {
  const EDITOR = 'rich-textarea [contenteditable="true"], [contenteditable="true"][role="textbox"]';
  const SEND = 'button.send-button, button[aria-label="发送"], button[aria-label="Send message"]';
  const STOP = 'button[aria-label*="停止回答"], button[aria-label*="Stop response"]';
  const CHIPS = [
    "file-preview", "uploader-file-preview", ".file-preview", '[class*="attachment-preview"]',
    '[aria-label*="移除"]', '[aria-label*="Remove file"]', '[aria-label="关闭附件"]',
    '[aria-label="Close attachment"]', '[data-test-id*="file-preview"]',
    'img[src^="blob:"]', 'img[src^="data:image"]',
  ].join(",");
  const FRAME_PROMPT = "这是你刚才选择的实际画面。请直接观察附图，继续回答我上一条问题。如果图里看不清，请说明。";
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

  let current = null;
  let statusBar;
  let toastTimer;
  let toast;

  function visible(selector, root = document) {
    return [...root.querySelectorAll(selector)].find(node => node.getClientRects().length);
  }

  function inputArea(editor) {
    return editor.closest("input-area-v2, input-area") ||
      editor.closest(".input-area-container, form") ||
      editor.parentElement?.parentElement?.parentElement?.parentElement;
  }

  function draft() {
    const editor = visible(EDITOR);
    return {editor, area: editor && inputArea(editor)};
  }

  function empty(editor) {
    return !editor.innerText.replace(/[\u200b-\u200d\ufeff\s]/g, "");
  }

  function latestAnswer() {
    return [...document.querySelectorAll('model-response, [data-message-author-role="assistant"]')].at(-1);
  }

  function active(state) {
    return current === state && state.chat === geminiChat(location.href);
  }

  async function ask(state, type, extra = {}) {
    try {
      return await chrome.runtime.sendMessage({type, chat: state.chat, ...extra});
    } catch {
      return null;
    }
  }

  function syncChat() {
    const chat = geminiChat(location.href);
    if (chat === (current?.chat ?? null)) return;
    if (current) {
      clearTimeout(current.frameTimer);
      clearTimeout(current.eventTimer);
    }
    statusBar?.remove();
    toast?.remove();
    current = chat ? {
      chat, generation: 0, eventGeneration: 0, cursor: 0,
      seen: new Set(), digests: new Set(),
    } : null;
    if (current) refresh(current);
  }

  async function refresh(state, force = false) {
    const prefs = await ask(state, "preferences");
    if (!active(state) || typeof prefs?.autoImages !== "boolean") return;
    state.autoImages = prefs.autoImages;
    if (state.taskId !== prefs.taskId) state.cursor = 0;
    if (force || state.taskId !== prefs.taskId || state.events !== prefs.events) {
      state.eventGeneration++;
      clearTimeout(state.eventTimer);
      state.eventTimer = null;
      statusBar?.remove();
    }
    state.taskId = prefs.taskId;
    state.events = prefs.events;
    scheduleEvents(state, 0);
    scheduleFrames();
  }

  chrome.runtime.onMessage.addListener((message, sender, respond) => {
    if (sender.url !== chrome.runtime.getURL("popup.html")) return;
    syncChat();
    if (message.type === "current-chat") respond(current?.chat ?? null);
    if (message.type === "refresh-settings" && current) refresh(current, true);
  });

  function recordInteraction(event) {
    if (!event.isTrusted || !(event.target instanceof Element)) return;
    syncChat();
    const state = current;
    if (!state) return;
    const {editor, area} = draft();
    const isSend = event.type === "pointerdown" && event.target.closest(SEND);
    const isEnter = event.type === "keydown" && event.key === "Enter" &&
      !event.shiftKey && !event.isComposing && editor?.contains(event.target);
    if (isSend || isEnter) {
      state.lastAnswer = latestAnswer();
      state.armed = true;
      state.generation++;
      state.seen.clear();
      state.digests.clear();
      return;
    }
    if (area?.contains(event.target) || event.target.matches('input[type="file"]')) {
      state.generation++;
    }
  }

  for (const type of ["keydown", "pointerdown", "paste", "drop", "change"]) {
    document.addEventListener(type, recordInteraction, true);
  }

  function overlay(bottom, role) {
    const element = document.createElement("aside");
    element.setAttribute("role", role);
    Object.assign(element.style, {
      position: "fixed", right: "20px", bottom, zIndex: "9999",
      background: "#232829", color: "white", padding: "10px 12px",
      borderRadius: "8px", font: "13px system-ui", maxWidth: "320px",
    });
    document.body.append(element);
    return element;
  }

  function notice(text) {
    if (!toast?.isConnected) {
      toast = overlay("18px", "status");
      toast.style.pointerEvents = "none";
    }
    toast.textContent = text;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.remove(), 6500);
  }

  function frameLinks(answer, seen) {
    const candidates = [];
    for (const link of answer.querySelectorAll("a[href]")) {
      const url = new URL(link.href, location.href);
      const redirected = url.hostname === "www.google.com" && url.pathname === "/url";
      candidates.push(redirected ? url.searchParams.get("q") || url.searchParams.get("url") : url.href);
    }
    candidates.push(...(answer.innerText.match(/https:\/\/[A-Za-z0-9.-]+\/preview\/[A-Za-z0-9_-]{32}\.jpg/g) || []));
    const urls = candidates.map(url => previewAddress(url)?.href);
    return [...new Set(urls.filter(url => url && !seen.has(url)))].slice(0, 3);
  }

  async function attachFrames(state) {
    if (!active(state) || !state.autoImages || !state.armed || state.busy ||
        document.visibilityState !== "visible") return;
    const answer = latestAnswer();
    const {editor, area} = draft();
    if (!answer || answer === state.lastAnswer || !area || !empty(editor) ||
        visible(CHIPS, area) || visible(STOP)) return;
    const links = frameLinks(answer, state.seen);
    if (!links.length || state.digests.size >= 4) return;
    state.busy = true;
    const generation = state.generation;
    const sameTurn = () => active(state) && state.generation === generation &&
      state.autoImages && latestAnswer() === answer && draft().editor === editor &&
      document.visibilityState === "visible";
    try {
      const transfer = new DataTransfer();
      const pending = new Map();
      for (const url of links) {
        if (!sameTurn() || state.digests.size + pending.size >= 4) break;
        const response = await ask(state, "receive-frame", {url});
        if (!sameTurn()) return;
        if (!response?.data) {
          state.seen.add(url);
          notice(response?.error || "无法接收成果图片");
          continue;
        }
        const bytes = Uint8Array.from(atob(response.data), char => char.charCodeAt(0));
        const digest = await crypto.subtle.digest("SHA-256", bytes);
        const hash = Array.from(new Uint8Array(digest)).join(".");
        if (state.digests.has(hash) || pending.has(hash)) {
          state.seen.add(url);
          continue;
        }
        pending.set(hash, url);
        transfer.items.add(new File([bytes], "Codex预览-" + response.id.slice(0, 8) + ".jpg", {type: "image/jpeg"}));
      }
      if (!transfer.files.length || !sameTurn()) return;
      const beforePaste = await ask(state, "preferences");
      if (!beforePaste?.autoImages || !sameTurn() || !empty(editor) ||
          visible(CHIPS, area) || visible(STOP)) return;
      for (const [hash, url] of pending) {
        state.digests.add(hash);
        state.seen.add(url);
      }
      editor.focus();
      editor.dispatchEvent(new ClipboardEvent("paste", {
        bubbles: true, cancelable: true, clipboardData: transfer,
      }));
      for (let attempt = 0; attempt < 70 && !visible(CHIPS, area); attempt++) {
        if (!sameTurn()) return;
        await sleep(180);
      }
      if (!sameTurn()) return;
      if (!visible(CHIPS, area)) {
        notice("Gemini 未接收图片");
        return;
      }
      if (!empty(editor)) return;
      editor.focus();
      document.execCommand("insertText", false, FRAME_PROMPT);
      for (let attempt = 0; attempt < 80; attempt++) {
        if (!sameTurn() || editor.innerText.trim() !== FRAME_PROMPT) return;
        const button = visible(SEND);
        if (button && !button.disabled && button.getAttribute("aria-disabled") !== "true" &&
            visible(CHIPS, area) && !visible('[role="progressbar"], mat-progress-spinner', area)) {
          const prefs = await ask(state, "preferences");
          if (prefs?.autoImages && sameTurn() && button === visible(SEND) && !button.disabled &&
              !visible(STOP) && button.getAttribute("aria-disabled") !== "true" &&
              visible(CHIPS, area) && editor.innerText.trim() === FRAME_PROMPT) {
            state.lastAnswer = answer;
            button.click();
            notice("成果图片已发回当前对话");
          }
          return;
        }
        await sleep(200);
      }
      if (sameTurn()) notice("图片已附上，可检查草稿后发送");
    } catch {
      if (sameTurn()) notice("成果图片传递失败，请重新选择画面");
    } finally {
      state.busy = false;
    }
  }

  function scheduleFrames() {
    syncChat();
    const state = current;
    if (!state?.armed || state.frameTimer || state.busy) return;
    state.frameTimer = setTimeout(() => {
      state.frameTimer = null;
      attachFrames(state);
    }, 450);
  }

  function draftEvent(state, event) {
    const {editor, area} = draft();
    if (!area || !empty(editor) || visible(CHIPS, area) || visible(STOP)) {
      notice("请先处理当前草稿或等回复结束");
      return false;
    }
    state.generation++;
    const message = [
      "Codex " + RUN_LABELS[event.state],
      "任务 " + event.task_id,
      "运行 " + event.run_id,
      event.summary,
      event.action,
      ...(event.files ?? []),
    ].filter(Boolean).join("\n");
    editor.focus();
    document.execCommand("insertText", false, message);
    if (!empty(editor)) return true;
    notice("未能填入摘要，请重试");
    return false;
  }

  function showEvent(state, event) {
    statusBar?.remove();
    statusBar = overlay("86px", "status");
    const label = document.createElement("div");
    label.textContent = "Codex " + RUN_LABELS[event.state];
    const insert = document.createElement("button");
    insert.type = "button";
    insert.textContent = "填入当前草稿";
    const dismiss = document.createElement("button");
    dismiss.type = "button";
    dismiss.textContent = "收起";
    dismiss.style.marginLeft = "6px";
    const node = statusBar;
    dismiss.addEventListener("click", click => {
      if (click.isTrusted) node.remove();
    });
    insert.addEventListener("click", async click => {
      if (!click.isTrusted || !active(state) || state.taskId !== event.task_id) return;
      const prefs = await ask(state, "preferences");
      if (node.isConnected && active(state) && prefs?.events &&
          prefs.taskId === event.task_id && draftEvent(state, event)) node.remove();
    });
    node.append(label, insert, dismiss);
  }

  function scheduleEvents(state, delay) {
    if (!active(state) || !state.events || state.eventTimer || state.polling ||
        document.visibilityState !== "visible") return;
    state.eventTimer = setTimeout(async () => {
      state.eventTimer = null;
      if (!active(state) || !state.events || document.visibilityState !== "visible") return;
      state.polling = true;
      const revision = state.eventGeneration;
      const response = await ask(state, "next-status", {taskId: state.taskId, after: state.cursor});
      state.polling = false;
      if (!active(state)) return;
      if (revision === state.eventGeneration && response?.event) {
        state.cursor = response.event.seq;
        showEvent(state, response.event);
      }
      if (revision === state.eventGeneration && response?.error && state.eventError !== response.error) {
        state.eventError = response.error;
        notice(response.error);
      } else if (!response?.error) {
        state.eventError = null;
      }
      scheduleEvents(state, !response || response.error ? 12000 : 750);
    }, delay);
  }

  new MutationObserver(scheduleFrames).observe(document.documentElement, {
    childList: true, subtree: true, characterData: true, attributes: true,
    attributeFilter: ["disabled", "aria-label", "href"],
  });
  document.addEventListener("visibilitychange", () => {
    syncChat();
    if (current && document.visibilityState === "visible") refresh(current);
  });
  window.addEventListener("popstate", syncChat);
  setInterval(syncChat, 1000);
  syncChat();
})();
