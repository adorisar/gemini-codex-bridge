const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const task = "aaaaaaaa-aaaa-4aaa-8888-bbbbbbbbbbbb";
const frameUrl = "https://bridge.example/preview/" + "a".repeat(32) + ".jpg";
const flush = () => new Promise(resolve => setImmediate(resolve));

class Element {
  style = {};
  listeners = {};
  children = [];
  isConnected = true;
  textContent = "";

  setAttribute() {}
  remove() { this.isConnected = false; }
  append(...nodes) { this.children.push(...nodes); }
  getClientRects() { return [{}]; }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  matches() { return false; }
}

function fixture(sendMessage) {
  const body = new Element();
  const editor = new Element();
  const area = new Element();
  const attachment = new Element();
  const location = {href: "https://gemini.google.com/app/first"};
  const effects = {pastes: 0, sends: 0};
  const listeners = {};
  const timers = new Map();
  let seq = 0;
  let mutation;
  let answer;
  let hasAttachment = false;
  editor.innerText = "";
  editor.closest = selector => selector.startsWith("input-area") ? area : null;
  editor.contains = target => editor === target;
  editor.focus = () => {};
  editor.dispatchEvent = () => { effects.pastes++; };
  area.querySelectorAll = () => hasAttachment ? [attachment] : [];
  const document = {
    body,
    visibilityState: "visible",
    documentElement: new Element(),
    querySelectorAll(selector) {
      if (selector.startsWith("rich-textarea")) return [editor];
      if (selector.startsWith("model-response")) return answer ? [answer] : [];
      if (selector.includes("button.send-button")) {
        return [Object.assign(new Element(), {click() { effects.sends++; }})];
      }
      return [];
    },
    createElement: () => new Element(),
    addEventListener(type, listener) { listeners[type] = listener; },
    execCommand(command, unused, text) { editor.innerText = text; },
  };
  const context = vm.createContext({
    URL, Element, location, document,
    window: {addEventListener() {}},
    chrome: {runtime: {sendMessage, onMessage: {addListener() {}}}},
    FRAME_CONFIG: {origin: "https://bridge.example"},
    MutationObserver: class {
      constructor(callback) { mutation = callback; }
      observe() {}
    },
    DataTransfer: class {
      items = {add() {}};
    },
    setInterval() {},
    setTimeout(fn, delay) { timers.set(++seq, {fn, delay}); return seq; },
    clearTimeout(id) { timers.delete(id); },
  });
  for (const name of ["shared.js", "receive.js"]) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, name), "utf8"), context);
  }
  return {
    editor, location, effects,
    attach(value) { hasAttachment = value; },
    enter() {
      listeners.keydown({isTrusted: true, type: "keydown", key: "Enter", target: editor});
    },
    respond(url) {
      answer = {querySelectorAll: () => [{href: url}], innerText: ""};
      mutation();
    },
    tick(delay) {
      for (const [id, timer] of timers) {
        if (timer.delay !== delay) continue;
        timers.delete(id);
        void timer.fn();
        return true;
      }
      return false;
    },
    getCard() { return body.children.find(child => child.children.length >= 3 && child.isConnected); },
  };
}

test("status summaries fill a blank composer only after a trusted click", async () => {
  const event = {task_id: task, seq: 12, state: "completed", run_id: "fixture-run", summary: "完成样例"};
  const view = fixture(async message => message.type === "preferences"
    ? {autoImages: false, taskId: task, events: true}
    : {event});
  await flush();
  assert.ok(view.tick(0));
  await flush();
  const card = view.getCard();
  assert.ok(card);
  const click = card.children[1].listeners.click;
  view.editor.innerText = "保留现有草稿";
  await click({isTrusted: true});
  assert.equal(view.editor.innerText, "保留现有草稿");
  view.editor.innerText = "";
  view.attach(true);
  await click({isTrusted: true});
  assert.equal(view.editor.innerText, "");
  view.attach(false);
  await click({isTrusted: false});
  assert.equal(view.editor.innerText, "");
  await click({isTrusted: true});
  assert.match(view.editor.innerText, /fixture-run\n完成样例/);
  assert.equal(view.effects.sends, 0);
});

test("switching chats during a preview fetch never pastes into the next chat", async () => {
  let deliver;
  const view = fixture(async message => {
    if (message.type === "preferences") return {autoImages: true, taskId: "", events: false};
    assert.equal(message.type, "receive-frame");
    return new Promise(resolve => { deliver = resolve; });
  });
  await flush();
  view.enter();
  view.respond(frameUrl);
  assert.ok(view.tick(450));
  await flush();
  assert.equal(typeof deliver, "function");
  view.location.href = "https://gemini.google.com/u/2/app/second";
  deliver({data: "/9gB", id: "a".repeat(32)});
  await flush();
  assert.equal(view.effects.pastes, 0);
  assert.equal(view.effects.sends, 0);
});
