// スマホのページ（ui/phone.html）の本物のコードを動かし、押したあとに必ず何かが出ることを確かめる。
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { test } = require("node:test");
const vm = require("node:vm");

const html = readFileSync(require("node:path").join(__dirname, "../ui/phone.html"), "utf8");
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const STATE = { paired: true, work: "勤務中", kinds: ["その他"], labels: {}, tasks: [] };
const reply = (status, data) => ({ ok: status < 400, status, json: async () => data });
const notJson = (status) => ({ ok: false, status, json: async () => { throw new SyntaxError("Unexpected token 'I'"); } });
const offline = () => { throw new TypeError("Failed to fetch"); };
const settle = () => new Promise((resolve) => setImmediate(resolve));

async function open(answers) {
  const fields = {};
  const $ = (id) => (fields[id] ??= { value: "", textContent: "", hidden: false, disabled: false, options: [1], append() {} });
  const sent = [];
  const timers = [];
  vm.runInNewContext(script, {
    document: { getElementById: $, createElement: () => ({ append() {} }) },
    navigator: { userAgent: "", platform: "" }, Option: class {}, setInterval: (fn) => timers.push(fn),
    AbortController, setTimeout: () => 0, clearTimeout() {},
    fetch: async (url, options) => { if (options?.body) sent.push(JSON.parse(options.body)); return answers[url](); },
  });
  await settle();
  return { $, sent, msg: () => $("msg").textContent, tick: () => timers[0]() };
}

test("届かなかった依頼は、前の「依頼しました」を残さず、書いた文を残してもう一度押せる", async () => {
  const answers = { "/state": () => reply(200, STATE), "/tasks": () => reply(200, { id: "1" }) };
  const page = await open(answers);
  page.$("title").value = "1 件目";
  await page.$("send").onclick();
  await settle();
  assert.equal(page.msg(), "依頼しました");
  assert.equal(page.$("title").value, "");
  answers["/tasks"] = offline;
  page.$("title").value = "2 件目";
  await page.$("send").onclick();
  assert.match(page.msg(), /つながりません/);
  assert.match(page.msg(), /残して/);
  assert.equal(page.$("title").value, "2 件目");
  assert.equal(page.$("send").disabled, false);
});

test("送っている間は、続けて押しても 1 件しか送らない", async () => {
  let finish;
  const page = await open({ "/state": () => reply(200, STATE), "/tasks": () => new Promise((r) => { finish = r; }) });
  page.$("title").value = "依頼";
  const first = page.$("send").onclick();
  assert.equal(page.$("send").disabled, true);   // 止めたボタンは、ブラウザが押させない
  assert.match(page.msg(), /送っています/);
  await settle();
  finish(reply(200, { id: "1" }));
  await first;
  assert.equal(page.sent.length, 1);
  assert.equal(page.$("send").disabled, false);
});

test("JSON でない返事、読めない状態、つながらない登録でも、理由が出る", async () => {
  const answers = { "/state": () => notJson(500), "/pair": () => notJson(500), "/tasks": () => notJson(500) };
  const page = await open(answers);
  assert.notEqual(page.msg(), "");
  for (const [button, url] of [["pairBtn", "/pair"], ["send", "/tasks"]]) {
    for (const answer of [() => notJson(500), offline]) {
      answers[url] = answer;
      page.$("title").value = "依頼";
      page.$("msg").textContent = "";
      await page.$(button).onclick();
      assert.notEqual(page.msg(), "", button);
      assert.equal(page.$(button).disabled, false);
    }
  }
});

test("つながり直したら、「つながりません」は消える。ほかの文は消さない", async () => {
  const answers = { "/state": offline };
  const page = await open(answers);
  assert.match(page.msg(), /つながりません/);
  answers["/state"] = () => reply(200, STATE);
  await page.tick();
  assert.equal(page.msg(), "");
  page.$("msg").textContent = "依頼しました";
  await page.tick();
  assert.equal(page.msg(), "依頼しました");
});
