importScripts("settings.js", "shared.js");

// Credentials are accessible only to the service worker and extension pages.
chrome.storage.local.setAccessLevel({accessLevel: "TRUSTED_CONTEXTS"});
const frameRequests = new Set();
const FETCH_OPTIONS = {
  redirect: "error",
  cache: "no-store",
  credentials: "omit",
  referrerPolicy: "no-referrer",
};

async function fetchFrame(chat, value) {
  const url = previewAddress(value);
  if (!url) throw Error("预览地址无效");
  const id = url.pathname.slice(9, -4);
  const request = chat + "/" + id;
  if (frameRequests.has(request)) throw Error("这张图正在接收");
  frameRequests.add(request);
  try {
    const response = await fetch(url, {...FETCH_OPTIONS, signal: AbortSignal.timeout(15000)});
    if (!response.ok || response.headers.get("content-type") !== "image/jpeg") {
      throw Error("预览已过期或权限已变更");
    }
    const bytes = await readImage(response);
    let binary = "";
    for (let start = 0; start < bytes.length; start += 8192) {
      binary += String.fromCharCode(...bytes.subarray(start, start + 8192));
    }
    return {data: btoa(binary), id};
  } finally {
    frameRequests.delete(request);
  }
}

async function readImage(response) {
  const cap = 4 * 1024 * 1024;
  const reader = response.body.getReader();
  const chunks = [];
  let total = 0;
  try {
    for (;;) {
      const {done, value} = await reader.read();
      if (done) break;
      total += value.length;
      if (total > cap) throw Error("图片超过 4 MiB");
      chunks.push(value);
    }
  } finally {
    await reader.cancel().catch(() => {});
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.length;
  }
  if (bytes[0] !== 255 || bytes[1] !== 216) throw Error("图片无效");
  return bytes;
}

async function nextStatus(token, taskId, after) {
  const url = new URL("/events", FRAME_CONFIG.origin);
  url.searchParams.set("task_id", taskId);
  const headers = {Authorization: "Bearer " + token, Accept: "text/event-stream"};
  if (Number.isSafeInteger(after) && after > 0) headers["Last-Event-ID"] = String(after);
  const response = await fetch(url, {
    ...FETCH_OPTIONS,
    headers,
    signal: AbortSignal.timeout(26000),
  });
  if (response.status === 401) return {error: "请在扩展设置里更新状态密钥"};
  if (response.status === 404) return {error: "该任务不可访问，请检查任务 ID 和授权"};
  if (!response.ok || !response.headers.get("content-type")?.startsWith("text/event-stream")) {
    return {error: "桥接状态服务不可用"};
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    for (;;) {
      const {done, value} = await reader.read();
      if (done) return {};
      buffer += decoder.decode(value, {stream: true});
      if (buffer.length > 65536) throw Error("状态响应过大");
      let boundary;
      while ((boundary = /\r?\n\r?\n/.exec(buffer))) {
        const lines = buffer.slice(0, boundary.index).split(/\r?\n/);
        buffer = buffer.slice(boundary.index + boundary[0].length);
        const data = lines.find(line => line.startsWith("data: "));
        if (!data || !lines.includes("event: run_state")) continue;
        const event = JSON.parse(data.slice(6));
        if (event.task_id === taskId && Number.isSafeInteger(event.seq) &&
            event.seq > (after || 0) && Object.hasOwn(RUN_LABELS, event.state)) {
          return {event};
        }
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
  }
}

async function request(message, sender) {
  const chat = geminiChat(sender.url);
  if (!sender.tab || sender.frameId !== 0 || !chat || chat !== message.chat) {
    throw Error("请在当前 Gemini 对话操作");
  }
  const key = chatKey(chat);
  const saved = await chrome.storage.local.get([key, EVENT_KEY]);
  const preferences = chatPreferences(chat, saved[key]);
  if (message.type === "preferences") {
    return {...preferences, events: Boolean(saved[EVENT_KEY] && preferences.taskId)};
  }
  if (message.type === "receive-frame") {
    if (!preferences.autoImages) throw Error("此对话已停用自动收图");
    return await fetchFrame(chat, message.url);
  }
  if (!saved[EVENT_KEY] || !preferences.taskId ||
      preferences.taskId !== message.taskId) {
    return {error: "请先在扩展里绑定此对话的任务"};
  }
  return await nextStatus(saved[EVENT_KEY], preferences.taskId, message.after);
}

chrome.runtime.onMessage.addListener((message, sender, respond) => {
  if (!["preferences", "receive-frame", "next-status"].includes(message?.type)) return;
  request(message, sender).then(
    respond,
    error => respond({
      error: error.name === "TimeoutError" || error instanceof TypeError
        ? "桥接连接超时或不可用"
        : error.message,
    }),
  );
  return true;
});
