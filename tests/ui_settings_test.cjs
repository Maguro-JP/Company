// 設定の画面と、実行の流れの動きを確かめる。ui/index.html の本物のコードを切り出し、画面の部品と API だけを模して動かす。
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { test } = require("node:test");
const vm = require("node:vm");

const html = readFileSync(require("node:path").join(__dirname, "../ui/index.html"), "utf8");
const part = (from, to) => {
  const i = html.indexOf(from), j = html.indexOf(to, i);
  assert.ok(i >= 0 && j > i, `${from} から ${to} までが見つからない`);
  return html.slice(i, j);
};
const KEPT = "********";
const wait = (ms) => new Promise((ok) => setTimeout(ok, ms));
const SAVED = 80;   // 保存の待ち（300 ミリ秒を 10 倍速にした 30 ミリ秒）より長く待つ

class Element {
  constructor() { this.listeners = {}; this.style = {}; this.dataset = {}; this.classList = { toggle() {}, add() {}, remove() {} }; this._value = ""; this.checked = true; }
  addEventListener(name, cb) { (this.listeners[name] ||= []).push(cb); }
  fire(name, extra = {}) { const e = { target: this, prevented: false, preventDefault() { this.prevented = true; }, ...extra }; return Promise.all((this.listeners[name] || []).map((cb) => cb(e))).then(() => e); }
  querySelectorAll() { return []; }
  get value() { return this._value; }
  set value(v) { this._value = String(v); }
}
// 本物の select と同じく、選択肢に無い値を入れると空になる
class Select extends Element {
  constructor() { super(); this.options = []; }
  set innerHTML(text) {
    this.options = [...text.matchAll(/<option(?: value="([^"]*)")?[^>]*>([^<]*)/g)].map((m) => m[1] ?? m[2]);
    this._value = this.options[0] ?? "";
  }
  get value() { return this._value; }
  set value(v) { this._value = this.options.includes(String(v)) ? String(v) : ""; }
}

async function settingsScreen({ saved, models = [] }) {
  const els = {}, posts = [], server = { roles: {}, api_key: "", webhook_url: "", base_url: "", ...saved };
  const $ = (id) => (els[id] ||= id === "model" ? new Select() : new Element());
  const document = { activeElement: null, documentElement: { dataset: {} }, body: { classList: { toggle() {} } } };
  const listing = { models, error: undefined, hold: null };   // hold: 保存の返事を止めておく約束
  const mask = () => ({ ...server, api_key: server.api_key && KEPT, webhook_url: server.webhook_url && `https://hooks.example.com/${KEPT}` });
  const api = async (path, opts) => {
    if (path === "/api/settings") {
      const patch = JSON.parse(opts.body); posts.push(patch);
      const shown = mask();
      for (const key of Object.keys(patch)) if (!(["api_key", "webhook_url"].includes(key) && patch[key] === shown[key])) server[key] = patch[key];
      const reply = mask(); await listing.hold; return reply;
    }
    if (path === "/api/models") return { models: listing.models, error: listing.error };
    if (path === "/api/engines") return { engines: [] };
    return { summary: "" };
  };
  const context = {
    $, document, api, esc: (s) => String(s ?? ""), toast() {}, console,
    setTimeout: (cb, ms) => setTimeout(cb, ms / 10), clearTimeout,
    state: { providers: [{ id: "openai_compatible", label: "OpenAI 互換" }, { id: "anthropic", label: "Anthropic", needs_key: true, key_env: "X" }], roles: [], settings: mask() },
  };
  vm.runInNewContext(part("  const settingsEls = [", "  const gb = (n)") + "\nObject.assign(globalThis, { applySettings, refreshModels });", context);
  context.applySettings(context.state.settings);
  await context.refreshModels();
  const type = async (id, text) => { document.activeElement = $(id); for (const ch of text) { await $(id).fire("beforeinput", { inputType: "insertText" }); $(id).value += ch; await $(id).fire("input"); } };
  const choose = async (id, value) => { document.activeElement = $(id); $(id).value = value; await $(id).fire("input"); await $(id).fire("change"); await wait(SAVED); };
  return { $, server, posts, listing, type, choose, document, refresh: context.refreshModels };
}

test("ui-3: 打つ手が止まって保存が走っても、鍵と Webhook の続きがそのまま保存される", async () => {
  const s = await settingsScreen({ saved: { provider: "anthropic", model: "a" }, models: ["a"] });
  for (const [id, key] of [["apiKey", "api_key"], ["webhookUrl", "webhook_url"]]) {
    await s.type(id, "https://hooks.example.com/AAA"); await wait(SAVED);
    await s.type(id, "BBB"); await wait(SAVED);
    assert.equal(s.server[key], "https://hooks.example.com/AAABBB");
  }
  s.document.activeElement = null;
  await s.$("temperature").fire("input"); await wait(SAVED);
  assert.equal(s.$("apiKey").value, KEPT, "欄を離れたあとの保存で、印に戻る");
  assert.equal(s.server.api_key, "https://hooks.example.com/AAABBB");
});

test("ui-3: 保存の返事を待つ間に打った続きを、古い返事で戻さない", async () => {
  const s = await settingsScreen({ saved: { provider: "openai_compatible", model: "a" }, models: ["a"] });
  let release; s.listing.hold = new Promise((ok) => { release = ok; });
  await s.type("baseUrl", "http://a"); await wait(SAVED);   // 送ったが、返事はまだ
  await s.type("baseUrl", "bc"); s.document.activeElement = null; release(); await wait(SAVED * 2);
  assert.equal(s.$("baseUrl").value, "http://abc");
  assert.equal(s.server.base_url, "http://abc");
});

test("ui-3: 保存済みの印に書き足すと、印ごと新しい鍵に入れ替わり、消すと鍵が消える", async () => {
  const s = await settingsScreen({ saved: { provider: "anthropic", model: "a", api_key: "old" }, models: ["a"] });
  await s.$("temperature").fire("input"); await wait(SAVED);
  assert.equal(s.server.api_key, "old", "触っていない鍵は残る");
  await s.type("apiKey", "new"); await wait(SAVED);
  assert.equal(s.server.api_key, "new");
  s.document.activeElement = null; await s.$("temperature").fire("input"); await wait(SAVED);
  const e = await s.$("apiKey").fire("beforeinput", { inputType: "deleteContentBackward" }); await wait(SAVED);
  assert.ok(e.prevented);
  assert.equal(s.server.api_key, "");
});

test("プロバイダを替えると、鍵の欄が空になり、一覧を取る前に古い鍵が消えている", async () => {
  const s = await settingsScreen({ saved: { provider: "openai_compatible", model: "a", api_key: "old" }, models: ["a"] });
  await s.choose("provider", "anthropic");
  assert.equal(s.$("apiKey").value, "");
  assert.equal(s.server.api_key, "");
  assert.match(s.$("apiKeyHint").innerHTML, /Anthropic のキーを入れてください/);
});

test("ui-6: モデルを選んで保存しても一覧が残り、プロバイダを替えると前の一覧が残らない", async () => {
  const s = await settingsScreen({ saved: { provider: "openai_compatible", model: "b" }, models: ["a", "b", "c"] });
  await s.choose("model", "c");
  assert.deepEqual(s.$("model").options, ["a", "b", "c"]);
  assert.equal(s.server.model, "c");
  s.listing.models = ["x", "y"];
  await s.choose("provider", "anthropic");
  assert.deepEqual(s.$("model").options, ["", "x", "y"]);
  assert.equal(s.server.model, "", "頼んでいない先頭のモデルに決めない");
});

test("ui-o1: 一覧が取れないときに別の設定を変えても、保存済みのモデルが残る", async () => {
  const s = await settingsScreen({ saved: { provider: "openai_compatible", model: "b" }, models: [] });
  s.listing.error = "接続できません"; await s.refresh();
  await s.$("uiAnimation").fire("input"); await wait(SAVED);
  assert.equal(s.server.model, "b");
  assert.equal(s.$("model").value, "b");
  assert.match(s.$("modelNote").textContent, /接続できません.*b/);
});

test("ui-o2: 保存済みのモデルが一覧に無くても、先頭のモデルに替えて保存しない", async () => {
  const s = await settingsScreen({ saved: { provider: "openai_compatible", model: "mine" }, models: ["a", "b"] });
  await wait(SAVED);
  assert.equal(s.posts.length, 0, "開いただけでは保存しない");
  assert.equal(s.$("model").value, "mine");
  assert.deepEqual(s.$("model").options, ["mine", "a", "b"]);
  assert.match(s.$("modelNote").textContent, /一覧にありません/);
});

test("ui-2: 同じ実行を続けて 2 回開いても、つなぐのは 1 本で、出来事は 1 回ずつ描く", async () => {
  const drawn = [], sources = [];
  const context = {
    stream: {}, renderNav() {}, resetStage() {}, show() {}, setRunning() {}, refreshState() {}, toast() {},
    render: (ev) => drawn.push(ev.n), state: { es: null, current: null },
    api: async () => { await wait(5); return { status: "running", events: [{ n: 1 }, { n: 2 }] }; },
    EventSource: class { constructor(url) { sources.push(url); } addEventListener() {} close() {} },
  };
  const from = html.includes("  let opened = 0;") ? "  let opened = 0;" : "  const openRun = async";
  vm.runInNewContext(part(from, "  $('runBtn').addEventListener") + "\nglobalThis.openRun = openRun;", context);
  await Promise.all([context.openRun("r1"), context.openRun("r1")]);
  assert.deepEqual(drawn, [1, 2]);
  assert.equal(sources.length, 1);
  await context.openRun("r1");
  assert.equal(sources.length, 2, "同じ実行の開き直しは効く");
});
