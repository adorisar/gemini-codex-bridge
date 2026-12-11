const chatForm = document.querySelector("#chat");
const availability = document.querySelector("#availability");
const autoImages = document.querySelector("#auto-images");
const taskId = document.querySelector("#task-id");
const token = document.querySelector("#event-token");
const statusLine = document.querySelector("#status");

let tabId;
let chat;
let savedTask = "";

async function notify() {
  if (tabId === undefined) return;
  await chrome.tabs.sendMessage(tabId, {type: "refresh-settings"}).catch(() => {});
}

async function checkChat() {
  const activeChat = await chrome.tabs.sendMessage(tabId, {type: "current-chat"}).catch(() => null);
  if (activeChat === chat) return true;
  statusLine.textContent = "对话已经切换，请重新打开扩展";
  return false;
}

async function show() {
  token.placeholder = (await chrome.storage.local.get(EVENT_KEY))[EVENT_KEY] ? "已保存" : "粘贴本机生成的密钥";
  const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
  tabId = tab?.id;
  if (tabId !== undefined) {
    chat = await chrome.tabs.sendMessage(tabId, {type: "current-chat"}).catch(() => null);
  }
  if (!chat) {
    availability.textContent = "打开一个 Gemini 对话后即可设置收图";
    return;
  }
  availability.hidden = true;
  chatForm.hidden = false;
  const key = chatKey(chat);
  const prefs = chatPreferences(chat, (await chrome.storage.local.get(key))[key]);
  autoImages.checked = prefs.autoImages;
  savedTask = taskId.value = prefs.taskId;
}

async function saveChat(task) {
  if (!chat || !await checkChat()) return false;
  await chrome.storage.local.set({
    [chatKey(chat)]: {autoImages: autoImages.checked, taskId: task},
  });
  await notify();
  return true;
}

autoImages.addEventListener("change", async () => {
  if (await saveChat(savedTask)) {
    statusLine.textContent = autoImages.checked ? "当前对话已启用自动收图" : "当前对话已停用自动收图";
  }
});

chatForm.addEventListener("submit", async event => {
  event.preventDefault();
  const task = taskId.value.trim().toLowerCase();
  if (task && !validTask(task)) {
    statusLine.textContent = "请输入 get_task 返回的 task_id";
    return;
  }
  if (await saveChat(task)) {
    savedTask = taskId.value = task;
    statusLine.textContent = task ? "已保存当前对话的任务绑定" : "已移除此对话的任务绑定";
  }
});

document.querySelector("#credentials").addEventListener("submit", async event => {
  event.preventDefault();
  const value = token.value.trim();
  if (!/^gcb_events_[A-Za-z0-9_-]{43}$/.test(value)) {
    statusLine.textContent = "请粘贴本机生成的桥接状态密钥";
    return;
  }
  await chrome.storage.local.set({[EVENT_KEY]: value});
  token.value = "";
  token.placeholder = "已保存";
  statusLine.textContent = "状态密钥已保存";
  await notify();
});

document.querySelector("#clear-token").addEventListener("click", async () => {
  await chrome.storage.local.remove(EVENT_KEY);
  token.value = "";
  token.placeholder = "粘贴本机生成的密钥";
  statusLine.textContent = "本机扩展已清除状态密钥";
  await notify();
});

show().catch(() => { statusLine.textContent = "扩展设置读取失败"; });
