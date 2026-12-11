const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const origin = "https://bridge.example";
const task = "aaaaaaaa-aaaa-4aaa-8888-bbbbbbbbbbbb";
const token = "test-event-key";
const frame = origin + "/preview/" + "a".repeat(32) + ".jpg";

function worker(fetch, stored) {
  let listen;
  const context = vm.createContext({
    URL, AbortSignal, TextDecoder, Uint8Array, btoa, fetch,
    FRAME_CONFIG: {origin, defaultChat: "/app/default"},
    chrome: {
      runtime: {onMessage: {addListener(fn) { listen = fn; }}},
      storage: {
        local: {
          setAccessLevel({accessLevel}) { assert.equal(accessLevel, "TRUSTED_CONTEXTS"); },
          async get(keys) {
            return Object.fromEntries(keys.map(key => [key, stored[key]]));
          },
        },
      },
    },
    importScripts(...scripts) {
      for (const script of scripts.filter(name => name !== "settings.js")) {
        vm.runInContext(fs.readFileSync(path.join(__dirname, script), "utf8"), context);
      }
    },
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, "worker.js"), "utf8"), context);
  return (chat, type, params = {}, sender = {}) => new Promise(resolve => {
    listen(
      {chat, type, ...params},
      {tab: {id: 1}, frameId: 0, url: "https://gemini.google.com" + chat, ...sender},
      resolve,
    );
  });
}

test("each Gemini chat controls its own frame requests", async () => {
  let calls = 0;
  const send = worker(async (url, options) => {
    calls++;
    assert.equal(url.href, frame);
    assert.equal(options.credentials, "omit");
    assert.equal(options.redirect, "error");
    assert.equal(options.headers, undefined);
    return new Response(Uint8Array.of(255, 216, 1), {headers: {"content-type": "image/jpeg"}});
  }, {"chat:/u/3/app/new": {autoImages: true}});
  assert.equal((await send("/app/default", "preferences")).autoImages, true);
  assert.equal((await send("/u/3/app/new", "receive-frame", {url: frame})).data, "/9gB");
  assert.match((await send("/app/disabled", "receive-frame", {url: frame})).error, /停用/);
  assert.match((await send("/u/3/app/new", "receive-frame", {url: frame + "?extra=1"})).error, /无效/);
  assert.match((await send("/u/3/app/new", "receive-frame", {url: frame}, {frameId: 1})).error, /当前/);
  assert.match((await send("/u/3/app/new", "preferences", {}, {url: "https://elsewhere.test/app/new"})).error, /当前/);
  assert.equal(calls, 1);
});

test("the background forwards only matching SSE events and keeps the key private", async () => {
  const chat = "/u/2/app/notify";
  const encoder = new TextEncoder();
  let calls = 0;
  const send = worker(async (url, options) => {
    calls++;
    assert.equal(url.href, origin + "/events?task_id=" + task);
    assert.equal(options.headers.Authorization, "Bearer " + token);
    assert.equal(options.headers["Last-Event-ID"], "3");
    assert.equal(options.redirect, "error");
    const body = new ReadableStream({
      start(controller) {
        for (const chunk of [
          ": connected\r\n\r\n",
          'event: run_state\r\ndata: {"task_id":"other","state":"completed","seq":4}\r\n\r\n',
          'event: run_state\ndata: {"task_id":"' + task + '","state":"completed","seq":5,',
          '"summary":"结果"}\n\n',
        ]) controller.enqueue(encoder.encode(chunk));
        controller.close();
      },
    });
    return new Response(body, {headers: {"content-type": "text/event-stream"}});
  }, {["chat:" + chat]: {taskId: task, autoImages: false}, "events-token": token});
  const prefs = await send(chat, "preferences");
  assert.equal(prefs.events, true);
  assert.equal(prefs.taskId, task);
  assert.ok(!JSON.stringify(prefs).includes(token));
  assert.match((await send(chat, "next-status", {taskId: "other"})).error, /绑定/);
  const next = await send(chat, "next-status", {taskId: task, after: 3});
  assert.equal(next.event.seq, 5);
  assert.equal(next.event.summary, "结果");
  assert.equal(calls, 1);
});
