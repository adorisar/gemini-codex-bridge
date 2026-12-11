const EVENT_KEY = "events-token";
const RUN_LABELS = {
  completed: "执行已完成",
  failed: "执行失败",
  waiting_input: "等待本机输入",
  waiting_quota: "等待额度恢复",
};

function geminiChat(value) {
  try {
    const url = new URL(value);
    if (url.origin === "https://gemini.google.com" &&
        /^\/(?:u\/\d+\/)?app\/[A-Za-z0-9_-]+\/?$/.test(url.pathname)) {
      return url.pathname.replace(/\/$/, "");
    }
  } catch {
    // Tabs without a Gemini URL have no chat settings.
  }
  return null;
}

function previewAddress(value) {
  try {
    const url = new URL(value);
    if (url.origin === FRAME_CONFIG.origin && !url.username && !url.password &&
        !url.search && !url.hash && /^\/preview\/[A-Za-z0-9_-]{32}\.jpg$/.test(url.pathname)) {
      return url;
    }
  } catch {
    // Ignore links outside the bridge's preview endpoint.
  }
  return null;
}

function validTask(value) {
  return typeof value === "string" &&
    /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(value);
}

function chatKey(chat) {
  return "chat:" + chat;
}

function chatPreferences(chat, saved) {
  return {
    autoImages: saved?.autoImages ?? chat === FRAME_CONFIG.defaultChat,
    taskId: validTask(saved?.taskId) ? saved.taskId : "",
  };
}
