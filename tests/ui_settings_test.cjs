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
  const drawn = [], sources = [], replays = [];
  const context = {
    stream: {}, renderNav() {}, resetStage() {}, show() {}, setRunning() {}, refreshState() {}, toast() {},
    render: (ev) => drawn.push(ev.n), replay: (events) => { replays.push(events.length); events.forEach((ev) => context.render(ev)); }, state: { es: null, current: null },
    api: async () => { await wait(5); return { status: "running", events: [{ n: 1 }, { n: 2 }] }; },
    EventSource: class { constructor(url) { sources.push(url); } addEventListener() {} close() {} },
  };
  const from = html.includes("  let opened = 0;") ? "  let opened = 0;" : "  const openRun = async";
  vm.runInNewContext(part(from, "  $('runBtn').addEventListener") + "\nglobalThis.openRun = openRun;", context);
  await Promise.all([context.openRun("r1"), context.openRun("r1")]);
  assert.deepEqual(drawn, [1, 2]);
  assert.deepEqual(replays, [2], "今までの出来事は、まとめて描く所（replay）に 1 回で渡す（1 件ずつ描くと、開いた実行が途中の位置から流れ出す）");
  assert.equal(sources.length, 1);
  await context.openRun("r1");
  assert.equal(sources.length, 2, "同じ実行の開き直しは効く");
  assert.deepEqual(replays, [2, 2]);
});

// ---------- 動き（キャラクターの姿勢と吹き出し、流れの欄、取得の棒、社員の絵） ----------
// 本物の画面は、CSS が状態のクラスから動きを決める。ここでは、その決まりだけを模す（状態のクラス → 動きの名前 → 最初の姿勢）
class ClassList {
  constructor(...names) { this.names = new Set(names); }
  add(...c) { c.forEach((x) => this.names.add(x)); }
  remove(...c) { c.forEach((x) => this.names.delete(x)); }
  contains(c) { return this.names.has(c); }
  toggle(c, on) { if (on) this.names.add(c); else this.names.delete(c); }
}
const LOOPS = [["thinking", "think"], ["talking", "speak"], ["working", "typing"], ["done", "hop"], ["error", "shake"]];
const FIRST_POSE = { breathe: "none", think: "none", speak: "matrix(1, 0, 0, 1, 0, 0)", typing: "matrix(0.9998, -0.0175, 0.0175, 0.9998, 0, 0)", hop: "none", shake: "none" };
const loopOf = (el) => (LOOPS.filter(([cls]) => el.classList.contains(cls)).pop() || [0, "breathe"])[1];
// つなぎの動きの、始まりと終わりの姿勢（切り出したコードの中で作られた配列を、こちらの配列に移す）
const poses = (blend) => Array.from(blend.frames, (f) => f.transform);
// 吹き出しが文に合わせて取る幅（px）。本物と同じく、56 px より狭くならず、220 px より広くならない
const fit = (text) => Math.min(220, Math.max(56, 20 + 12 * text.length));

function stage() {
  const timers = [], chara = {}, flags = { off: false, reads: 0 }, vars = {}, heard = {};   // reads: 姿勢を読んだ回数
  const person = (role) => {
    const el = { classList: new ClassList() };
    const art = { owner: el, pose: "none", poseOf: "breathe", blends: [],
      animate(frames, opts) { const b = { frames, opts, live: true, cancel() { this.live = false; } }; this.blends.push(b); return b; } };
    // 幅は、書いた順に控える。mid は、幅の動きの途中で読める値（本物の画面では、動いている間の getComputedStyle の値）
    // grows は、文に追いつく幅の動き（Element.animate）。取り消すと、幅は文に合う幅に戻る
    // reflows は、幅を読んだ時（ブラウザが配置を計算する時）までに書いてあった幅の数
    const bubble = { textContent: "", classList: new ClassList("bubble"), style: {}, widths: [], reflows: [], mid: null, grows: [],
      animate(frames, opts) { const g = { frames, opts, live: true, cancel() { this.live = false; bubble.mid = null; } }; bubble.grows.push(g); return g; } };
    Object.defineProperty(bubble.style, "width", { get: () => bubble.widths.at(-1) || "", set(v) { bubble.widths.push(v); bubble.mid = null; } });
    Object.defineProperty(bubble, "offsetWidth", { get() { bubble.reflows.push(bubble.widths.length); return 0; } });
    const fx = { classList: new ClassList("fx"), dataset: {}, pops: 0, animate() { this.pops++; } };   // pops: 印が出る動きの数
    el.querySelector = (sel) => ({ ".art": art, ".bubble": bubble, ".fx": fx })[sel];
    chara[role] = el;
    // 動きの途中の姿勢にする（本物の画面では、動いている間の getComputedStyle の値）
    const midway = (pose) => { art.blends.forEach((b) => { b.live = false; }); art.pose = pose; art.poseOf = loopOf(el); };
    return { el, art, bubble, fx, midway };
  };
  const context = {
    chara, motionOff: () => flags.off, window: {},
    stageEl: { style: { setProperty(name, value) { vars[name] = value; } }, addEventListener(name, cb) { (heard[name] ||= []).push(cb); } },
    // つなぎの動きが掛かっている間と、同じ動きが続いている間は、途中の姿勢が読める。動きが変わると、新しい動きの最初の姿勢になる
    getComputedStyle: (node) => node.widths ? { width: `${node.mid ?? (parseFloat(node.style.width) || fit(node.textContent))}px` } : (flags.reads++, {
      animationName: loopOf(node.owner),
      transform: node.blends.some((b) => b.live) || node.poseOf === loopOf(node.owner) ? node.pose : FIRST_POSE[loopOf(node.owner)],
    }),
    setTimeout: (cb, ms) => { timers.push({ cb, ms, on: true }); return timers.length; },
    clearTimeout: (id) => { if (timers[id - 1]) timers[id - 1].on = false; },
  };
  vm.runInNewContext(part("  const STATES = [", "  // ---------- 流れ（仕事と履歴で同じ描き方）") + "\nObject.assign(globalThis, { setChara, stageEvent });", context);
  const fire = (ms) => timers.filter((t) => t.on && t.ms === ms).forEach((t) => { t.on = false; t.cb(); });
  const emit = (name, e) => (heard[name] || []).forEach((cb) => cb(e));
  return { setChara: context.setChara, event: context.stageEvent, person, flags, fire, emit, vars };
}

test("動き-1: 状態が変わるとき、今の姿勢から新しい動きの最初の姿勢までをつなぐ（1 コマで飛ばない）", () => {
  const s = stage(), ceo = s.person("ceo"), builder = s.person("builder");
  const TILT = "matrix(0.9976, -0.0698, 0.0698, 0.9976, 0, -2)", BOB = "matrix(1, 0, 0, 1.012, 0, -1.8)";
  s.setChara("ceo", "thinking", "考えています…");
  assert.equal(ceo.art.blends.length, 0, "まっすぐ立った所から始まる動きには、つなぎは要らない");
  ceo.midway(TILT);                                         // 考える動きの途中（頭を傾けている）
  s.setChara("ceo", "working", "read_file を実行中…");
  assert.equal(ceo.art.blends.length, 1, "動きが変わったら、つなぎの動きを 1 本掛ける");
  assert.deepEqual(poses(ceo.art.blends[0]), [TILT, FIRST_POSE.typing], "今の姿勢から、新しい動きの最初の姿勢まで");
  assert.ok(ceo.art.blends[0].opts.duration > 0 && ceo.art.blends[0].opts.duration <= 400, "つなぎは 0.4 秒までにする（長いと、状態が変わったあとも前の姿勢が残る）");
  assert.equal(ceo.bubble.textContent, "read_file を実行中…");
  assert.equal(ceo.fx.dataset.kind, "working");
  ceo.art.pose = BOB;                                       // つなぎの途中で、次の状態が来る
  s.setChara("ceo", "talking", "お疲れさまです");
  assert.equal(ceo.art.blends[0].live, false, "前のつなぎは外す");
  assert.deepEqual(poses(ceo.art.blends[1]), [BOB, FIRST_POSE.speak]);
  assert.ok(ceo.fx.classList.contains("out"), "話している間は、印を薄くして消す（絵は残す）");
  assert.equal(ceo.fx.dataset.kind, "working");
  const reads = s.flags.reads;
  s.setChara("ceo", "talking", "お疲れさまです。今週は");   // 同じ状態が続く間は、動きを途切れさせない
  assert.equal(ceo.art.blends.length, 2);
  assert.equal(s.flags.reads, reads, "生成中の 1 文字ごとに、全員の姿勢を読み直さない（読むたびに、スタイルの計算が走る）");
  ceo.midway(BOB);                                          // つなぎが終わって、話す動きの途中
  s.setChara("builder", "thinking", "考えています…");       // 次の役職が始まると、前の役職は立ち姿に戻る
  assert.deepEqual(poses(ceo.art.blends[2]), [BOB, FIRST_POSE.breathe]);
  assert.equal(builder.art.blends.length, 0);
  assert.equal(builder.fx.pops, 1, "印は、少し縮めた所から出す");
  s.flags.off = true; builder.midway(TILT);                 // 動きを切っているときは、つなぎも作らない
  s.setChara("builder", "working", "write_file を実行中…");
  assert.equal(builder.art.blends.length, 0);
  assert.equal(builder.fx.pops, 1, "動きを切っているときは、印も動かさない（この動きは、CSS の決まりでは止まらない）");
  assert.ok(builder.el.classList.contains("working"));
  // CSS の動きは、つなぎと同じ長さだけ最初の姿勢で待つ。待たないと、つなぎが外れた所で、途中の姿勢へ 1 コマで飛ぶ
  assert.equal(s.vars["--blend"], `${ceo.art.blends[0].opts.duration}ms`);
  const loops = [...html.matchAll(/\.chara(?:\.\w+)? \.art \{[^}]*?animation: ([^;]+);/g)].map((m) => m[1]);
  assert.equal(loops.length, LOOPS.length + 1, "立ち姿と、状態ごとの動き");
  loops.forEach((rule) => assert.match(rule, /var\(--blend, 0s\).* backwards$/, rule));
});

test("動き-2: 時間で状態が戻る所（話し終わり、終わった印の片付け）も姿勢をつなぎ、すぐ次に始まった仕事の状態は消さない", () => {
  const s = stage(), ceo = s.person("ceo");
  const BOB = "matrix(1, 0, 0, 1.012, 0, -1.8)", HOP = "matrix(1, 0, 0, 1, 0, -9)";
  s.setChara("ceo", "talking", "はい");
  ceo.midway(BOB);                                          // 話す動きの途中で、次の文字が 1.8 秒来ない
  s.fire(1800);
  assert.ok(!ceo.el.classList.contains("talking") && ceo.el.classList.contains("active"), "話し終わったら、話す動きを止める（吹き出しは残す）");
  assert.deepEqual(poses(ceo.art.blends.at(-1)), [BOB, FIRST_POSE.breathe], "話す動きの途中から、立ち姿へつなぐ");
  s.setChara("ceo", "done", "終わりました（2 ターン）");
  s.setChara("ceo", "thinking", "考えています…");           // 片付け（2.6 秒後）の前に、同じ役職の次の仕事が始まる
  s.fire(2600);
  assert.ok(ceo.el.classList.contains("active") && ceo.el.classList.contains("thinking"), "考えている途中で、吹き出しと印が消える");
  s.setChara("ceo", "done", "終わりました（1 ターン）");
  ceo.midway(HOP);                                          // 跳ねる動きの途中
  const before = ceo.art.blends.length;
  s.fire(2600);                                             // 次の仕事が無ければ、片付ける
  assert.ok(!ceo.el.classList.contains("active") && !ceo.el.classList.contains("done"));
  assert.ok(ceo.fx.classList.contains("out"));
  assert.equal(ceo.art.blends.length, before + 1);
  assert.deepEqual(poses(ceo.art.blends.at(-1)), [HOP, FIRST_POSE.breathe], "片付けるときも、今の姿勢から立ち姿へつなぐ");
});

// 流れの欄の作り物。本物と同じ順で動く。中身や欄の大きさが変わっても、位置が端に収まるのは、配置を計算したとき（大きさや位置を読んだとき、
// コマの最初）。scroll の出来事は、次のコマの最初に 1 回だけ届き、そのあとに requestAnimationFrame の処理が動く
class Line {
  constructor(cls, height) { this.className = cls; this.height = height; this.inside = false; }
  get classList() {
    const names = () => this.className.split(" ").filter(Boolean);
    return {
      contains: (c) => names().includes(c),
      add: (c) => { if (!names().includes(c)) this.className = [...names(), c].join(" "); },
      remove: (c) => { this.className = names().filter((x) => x !== c).join(" "); },
    };
  }
}

function flow() {
  const frames = [], lines = [], made = [], heard = {}, anims = [];
  const flags = { noAnim: false, less: false, hidden: false };   // 設定の「動き」を切った、OS で動きを減らした、別の画面を見ている
  const box = { height: 300, top: 0, moved: false, resized: false, added: 0 };
  let clock = 1000, observed = null;
  const content = () => lines.reduce((sum, l) => sum + (l.inside ? l.shown ?? l.height : 0), 0);   // shown: 高さの動きの途中の高さ
  const bottom = () => Math.max(0, content() - box.height);
  const layout = () => { if (box.top > bottom()) { box.top = bottom(); box.moved = true; } };
  // 行と、行の中身（part）に、高さの読み取りと高さの動き（Element.animate）を付ける。動きは、コマごとに始めの高さから終わりの高さへ進む
  const sized = (l, part = l) => {
    Object.defineProperty(part, "offsetHeight", { get() { layout(); return flags.hidden || !l.inside ? 0 : l.shown ?? l.height; } });   // 欄に無い行の高さは 0
    part.style = {};
    part.animate = (keys, opts) => { const [from, to] = Array.from(keys.height, parseFloat), a = { line: l, from, to, ms: opts.duration, keep: opts.fill === "forwards", t: 0 }; l.shown = from; anims.push(a); return a; };
    return l;
  };
  const stream = {
    get clientHeight() { layout(); return flags.hidden ? 0 : box.height; },
    get scrollHeight() { layout(); return flags.hidden ? 0 : Math.max(content(), box.height); },
    get scrollTop() { layout(); return flags.hidden ? 0 : box.top; },
    set scrollTop(v) {
      if (flags.hidden) return;
      layout();
      const next = Math.max(0, Math.min(bottom(), v));
      if (next !== box.top) { box.top = next; box.moved = true; }
    },
    get lastElementChild() { return lines.filter((l) => l.inside).at(-1) || null; },
    get added() { return box.added; },
    classList: new ClassList(),
    // toggle は、親へ伝わらない出来事。行の中の結果（details）の toggle が欄に届くのは、capture で聞いているときだけ
    addEventListener(name, cb, opts) { if (name !== "toggle" || opts === true || (opts && opts.capture)) (heard[name] ||= []).push(cb); },
    querySelector: () => null,
    insertAdjacentHTML(_where, text) { const l = sized(new Line(/class="([^"]*)"/.exec(text)[1], 120)); l.inside = true; lines.push(l); box.added++; },   // 1 件の行
    appendChild(el) { el.inside = true; lines.push(el); },
  };
  const createElement = () => {
    const el = new Line("", 40), body = { text: "" };
    // 生成中の行は、文が長くなると高くなる（40 文字で 1 行）
    Object.defineProperty(body, "textContent", { get: () => body.text, set(v) { body.text = v; el.height = 40 + 20 * Math.floor(v.length / 40); } });
    el.parts = { ".who": { innerHTML: "" }, ".body": body };
    el.innerHTML = "";
    Object.defineProperty(el, "isConnected", { get: () => el.inside });
    el.querySelector = (sel) => el.parts[sel];
    el.remove = () => { el.inside = false; };
    sized(el); sized(el, body);
    made.push(el);
    return el;
  };
  class Watch { constructor(cb) { observed = cb; } observe() {} }   // 欄の大きさの見張り（ResizeObserver）
  const context = {
    $: () => stream, esc: (s) => String(s ?? ""), roleTitle: () => "CEO", whoHtml: () => "<b>CEO</b>",
    msgHtml: (ev) => `<div class="msg ${ev.type}"></div>`,
    stageEvent: () => layout(),                             // 本物は、吹き出しの幅を読むときに、配置を計算させる
    window: { matchMedia: () => ({ get matches() { return flags.less; } }), ResizeObserver: Watch }, ResizeObserver: Watch,
    document: { body: { classList: { contains: (c) => c === "no-anim" && flags.noAnim } }, createElement },
    getComputedStyle: () => ({ marginBottom: "14px" }),
    requestAnimationFrame: (cb) => { frames.push(cb); return frames.length + 1; },
    performance: { now: () => clock },
  };
  const code = part("  const lessMotion = window.matchMedia(", "  // ---------- 小さい窓と知らせ") + part("  const stream = $('stream');", "  const setRunning = (on) =>");
  vm.runInNewContext(`${code}\nObject.assign(globalThis, { render, replay, workShown: typeof workShown === "function" ? workShown : () => {} });`, context);
  const emit = (name, e = {}) => (heard[name] || []).forEach((cb) => cb(e));
  // 1 コマ。ブラウザと同じ順で進める: 動きの時計 → scroll の出来事 → 動きの終わりの知らせ → requestAnimationFrame → 欄の大きさの見張り → 配置
  const frame = () => {
    clock += 16.7;
    const ended = [];
    anims.splice(0).forEach((a) => {                        // 高さの動きを 1 コマ進める。欄から外れた行の動きも、時間まで進んで、終わりを知らせる
      a.t += 16.7;
      if (a.t < a.ms) { a.line.shown = a.line.inside ? a.from + (a.to - a.from) * (a.t / a.ms) : null; anims.push(a); return; }
      a.line.shown = a.keep && a.line.inside ? a.to : null;  // 終わった動きは、fill: forwards が無ければ、終わりの知らせより先に、元の高さに戻る
      ended.push(a);
    });
    if (box.moved) { box.moved = false; emit("scroll"); }   // 隠れている欄にも、scroll の出来事は届く（位置も大きさも 0 に読める）
    ended.forEach((a) => { if (a.onfinish) a.onfinish(); });
    frames.splice(0).forEach((cb) => cb(clock));
    if (box.resized) { box.resized = false; if (observed) observed(); }
    if (!flags.hidden) layout();                            // コマの最後の配置。ここで動いた位置の scroll は、次のコマに届く
  };
  const busy = () => frames.length > 0 || anims.length > 0 || box.moved;
  const settle = () => { for (let i = 0; i < 300 && busy(); i++) frame(); };
  return {
    stream, lines, made, flags, frame, settle, bottom, emit, render: context.render, replay: context.replay, pending: () => frames.length + anims.length, busy,
    last: () => stream.lastElementChild,
    clear: () => lines.forEach((l) => { l.inside = false; }),                       // 欄を空にする（別の実行を開いた）
    hide: () => { flags.hidden = true; },                                           // 別の画面に切り替える
    show: () => { flags.hidden = false; context.workShown(); },                     // 仕事の画面に戻る
    resize: (height) => { box.height = height; box.resized = true; },               // 欄の高さが変わる
    open: (line, more) => { line.height += more; emit("toggle", { target: { open: true } }); },   // 人が、行の中の結果（details）を開く
  };
}
const line = (n) => ({ type: "text", role: "ceo", text: `報告 ${n}` });

test("動き-3: 流れの欄は、下の端にいるときだけ何コマかに分けて追いつき、読み返している人の位置は奪わない", () => {
  const f = flow();
  for (let n = 0; n < 5; n++) { f.render(line(n)); f.settle(); }
  assert.equal(f.stream.scrollTop, f.bottom(), "下の端にいる");
  const before = f.stream.scrollTop;
  f.render(line(5));
  assert.equal(f.stream.scrollTop, before, "行が増えたその場では、まだ動かさない（1 コマで飛ばない）");
  const steps = [];
  while (f.pending() && steps.length < 200) { const at = f.stream.scrollTop; f.frame(); steps.push(f.stream.scrollTop - at); }
  assert.equal(f.stream.scrollTop, f.bottom(), "何コマかで下の端に着く");
  assert.ok(steps.length > 3 && Math.max(...steps) < 60, `120 px を 1 コマで進まない（${steps.map((x) => x.toFixed(0)).join(", ")}）`);
  assert.ok(steps.length < 40, `追いつくのに 40 コマ（0.7 秒）も掛けない（${steps.length} コマ）`);
  for (let n = 0; n < 12; n++) f.render(line(100 + n));     // 1 コマのうちに、4 画面分を超える行が届く（つなぎ直したあと）
  f.frame();
  assert.equal(f.stream.scrollTop, f.bottom(), "何画面も離れたときは、流さずに、次のコマで下の端に着く");
  f.settle();
  // 下の端に付いていく間（pinned）だけ、ブラウザが自分で位置を合わせ直す働き（scroll anchoring）を切る。読み返している間と、履歴の欄では切らない。
  // 切ったままだと、幅が変わって上の行の高さが変わったときに、読んでいた行を見失う（この作り物には無い働きなので、印と CSS の決まりを見る）
  assert.ok(f.stream.classList.contains("pinned"), "付いていく間は、欄に印を付ける");
  assert.doesNotMatch(html, /\n  \.stream \{[^}]*overflow-anchor/);
  assert.match(html, /\n  #stream\.pinned \{ overflow-anchor: none; \}/);
  f.stream.scrollTop = 100;                                 // 上へ動かして、読み返す
  f.render(line(6)); f.settle();
  assert.equal(f.stream.scrollTop, 100, "読み返している位置を動かさない");
  assert.ok(!f.stream.classList.contains("pinned"), "読み返している間は、印を外す");
  f.stream.scrollTop = f.bottom(); f.settle();              // 自分で下の端に戻ると、また追いかける
  assert.ok(f.stream.classList.contains("pinned"));
  f.render(line(7)); f.settle();
  assert.equal(f.stream.scrollTop, f.bottom());
  f.render(line(8)); f.frame(); f.frame();                  // 追いついている途中で、上へ動かす
  const held = f.stream.scrollTop - 60;
  f.stream.scrollTop = held; f.settle();
  assert.equal(f.stream.scrollTop, held, "追いついている途中でも、人が動かした位置を奪わない");
  f.stream.scrollTop = f.bottom(); f.settle();
  for (let i = 0; i < 6; i++) { f.stream.scrollTop -= 1; f.frame(); }   // 1 コマに 1 px ずつ、ゆっくり上へ動かす
  const slow = f.stream.scrollTop;
  f.render(line(9)); f.settle();
  assert.equal(f.stream.scrollTop, slow, "ゆっくり動かした人も、下の端へ引き戻さない");
  f.flags.noAnim = true;                                    // 設定の「動き」を切っているとき
  f.render(line(10));
  assert.equal(f.stream.scrollTop, slow, "動きを切っていても、読み返している位置は奪わない");
  f.stream.scrollTop = f.bottom(); f.settle();
  f.render(line(11));
  assert.equal(f.stream.scrollTop, f.bottom(), "下の端にいれば、何コマにも分けずに、すぐ下の端に着く");
});

test("動き-4: 生成中の行は、同じ場所で確定した行になる（消して出し直さない）", () => {
  const f = flow();
  f.render({ type: "delta", role: "ceo", text: "お疲れ" });
  f.render({ type: "delta", role: "ceo", text: "さまです" });
  assert.equal(f.made.length, 1);
  assert.equal(f.made[0].parts[".body"].textContent, "お疲れさまです");
  f.render({ type: "text", role: "ceo", text: "お疲れさまです。" });
  assert.ok(f.made[0].inside, "生成中の行を消さない");
  assert.equal(f.stream.added, 0, "同じ文の行を、もう 1 つ足さない");
  assert.equal(f.made[0].className, "msg in", "生成中の印（live）だけを外す。今届いた行の出てくる動き（in）は途中で切らない");
  assert.equal(f.made[0].parts[".body"].textContent, "お疲れさまです。");
  f.render({ type: "delta", role: "ceo", text: "次に" });    // 次の生成は、新しい行で始まる
  assert.equal(f.made.length, 2);
  f.render({ type: "tool_call", role: "ceo", name: "read_file", args: "{}" });   // 道具の呼び出しで終わった生成は、行を残さない
  assert.equal(f.made[1].inside, false);
  assert.equal(f.stream.added, 1);
  f.render({ type: "delta", role: "ceo", text: "途中" });     // 生成の途中で欄が空になる（別の実行を開いた）と、行は欄から外れる
  f.clear();
  f.render({ type: "delta", role: "ceo", text: "続き" });
  assert.equal(f.made.length, 4, "欄から外れた行に、続きを書かない");
  assert.equal(f.made[3].parts[".body"].textContent, "続き");
  f.clear();
  f.render({ type: "text", role: "ceo", text: "続きです。" });
  assert.equal(f.stream.added, 2, "欄から外れた行を、確定した行にしない（確定した文が画面に出なくなる）");
});

test("動き-5: 吹き出しの幅は、文が替わるときは前の幅から動かし、生成中に文が伸びる間は文に合わせる（新しい文字を隠さない）", () => {
  const s = stage(), ceo = s.person("ceo");
  s.setChara("ceo", "thinking", "考えています…");
  s.setChara("ceo", "working", "read_file を実行中…");       // 状態も文も替わる
  assert.deepEqual(ceo.bubble.widths.slice(-2), ["104px", "200px"], "前の幅で置いてから、新しい幅にする（間を動かす）");
  assert.equal(ceo.bubble.reflows.at(-1), ceo.bubble.widths.length - 1, "前の幅を置いたあと、新しい幅を書く前に、配置を計算させる（させないと、間を動かさずに 1 コマで飛ぶ）");
  assert.match(html, /\n  \.chara \.bubble \{[^}]*transition:[^;}]*\bwidth \.\d/, "間を動かすのは、CSS の決まり（無いと、前の幅を置いても 1 コマで飛び、固定の幅が残る）");
  s.emit("transitionend", { propertyName: "width", target: ceo.bubble });
  assert.equal(ceo.bubble.style.width, "", "動かし終わったら、幅を文に任せる（固定の幅が残ると、次の文が切れる）");
  s.setChara("ceo", "talking", "お");                        // 話し始める。広い吹き出しが、短い文の幅へ縮み始める
  assert.deepEqual(ceo.bubble.widths.slice(-2), ["200px", "56px"]);
  ceo.bubble.mid = 150;                                     // 縮む途中で、次の文字が届く
  s.setChara("ceo", "talking", "お疲れ");
  assert.deepEqual(ceo.bubble.widths.slice(-2), ["150px", "56px"], "文より広い間は、今の幅から縮み続ける");
  ceo.bubble.mid = 98;
  s.setChara("ceo", "talking", "お疲れさまです");             // 文のほうが、今の幅より広くなった（98 → 104 px）
  assert.equal(ceo.bubble.style.width, "", "幅を文に任せる。1 文字ごとに動かし直すと、幅が文に追いつかず、新しい文字が「…」で隠れる");
  s.setChara("ceo", "talking", "お疲れさまです。");
  assert.equal(ceo.bubble.style.width, "");
  assert.equal(ceo.bubble.grows.length, 0, "1 文字分の伸びは、そのまま文に合わせる");
  // 離れている幅（まとめて届いた文、縮む途中で追い越された幅）を 1 コマで文に合わせると、その分だけ飛ぶ。一定の速さで追いつく
  s.setChara("ceo", "talking", "お疲れさまです。今週の一点");   // 116 → 176 px
  assert.equal(ceo.bubble.style.width, "", "追いつく間も、幅は固定しない");
  const first = ceo.bubble.grows.at(-1);
  assert.deepEqual(Array.from(first.frames.width), ["116px", "176px"]);
  assert.ok(first.opts.duration <= 100, `60 px の伸びに 0.1 秒も掛けない（${first.opts.duration} ミリ秒。遅いと、届いた文が隠れたままになる）`);
  ceo.bubble.mid = 150;                                     // 追いつく途中で、次の文が届く
  s.setChara("ceo", "talking", "お疲れさまです。今週の一点集中は、配布");   // 150 → 220 px（幅の上限）
  const second = ceo.bubble.grows.at(-1);
  assert.equal(first.live, false, "前の動きは外す");
  assert.deepEqual(Array.from(second.frames.width), ["150px", "220px"], "今の幅から続ける");
  assert.equal(second.opts.easing, "linear");
  assert.ok(Math.abs(60 / first.opts.duration - 70 / second.opts.duration) < 1e-9, "やり直しても遅くならない（同じ速さ）");
  ceo.bubble.mid = 190;                                     // 追いつく途中で、状態が替わる
  s.setChara("ceo", "working", "write_file を実行中…");
  assert.equal(second.live, false);
  assert.deepEqual(ceo.bubble.widths.slice(-2), ["190px", "212px"], "状態が替わるときは、今の幅から新しい文の幅へ動かす");
  s.emit("transitionend", { propertyName: "width", target: ceo.bubble });
  s.setChara("ceo", "talking", "お疲れさまです。今週は");
  assert.equal(ceo.bubble.textContent, "お疲れさまです。今週は");
  assert.ok(ceo.fx.classList.contains("out"));
  s.emit("transitionend", { propertyName: "opacity", target: ceo.fx });
  assert.equal(ceo.fx.dataset.kind, undefined, "消え終わった印は、裏で回る動きも止める");
  s.flags.off = true;                                       // 動きを切っているときは、幅も動かさない
  const grows = ceo.bubble.grows.length;
  s.setChara("ceo", "working", "write_file を実行中…");
  assert.equal(ceo.bubble.style.width, "");
  s.setChara("ceo", "talking", "お");
  s.setChara("ceo", "talking", "お疲れさまです。今週の一点集中");
  assert.equal(ceo.bubble.grows.length, grows);
});

test("B-052: 吹き出しに出す生成中の文は、状態の文（考えています… など）には続けず、話している間の文字だけを続ける", () => {
  const s = stage(), ceo = s.person("ceo");
  s.event({ type: "role_start", role: "ceo" });
  s.event({ type: "delta", role: "ceo", text: "\n\n" });     // 話し始めに、改行だけが届く
  assert.equal(ceo.bubble.textContent, "考えています…", "空白や改行だけでは、吹き出しを書き換えない（空にすると、行の無い細い帯につぶれる）");
  assert.ok(ceo.el.classList.contains("thinking") && !ceo.el.classList.contains("talking"));
  s.event({ type: "delta", role: "ceo", text: "お" });
  assert.equal(ceo.bubble.textContent, "お");
  s.event({ type: "delta", role: "ceo", text: "疲れさまです" });
  assert.equal(ceo.bubble.textContent, "お疲れさまです", "話している間は、前の文字に続ける");
  s.fire(1800);                                             // 次の文字が 1.8 秒来なくて、話す動きが止まった
  s.event({ type: "delta", role: "ceo", text: "。" });
  assert.equal(ceo.bubble.textContent, "お疲れさまです。", "間が空いても、同じ文の続きは続ける");
  s.event({ type: "tool_call", role: "ceo", name: "read_file" });
  s.event({ type: "tool_result", role: "ceo", name: "read_file" });
  const reading = ceo.bubble.textContent;
  s.event({ type: "delta", role: "ceo", text: " \n" });
  assert.ok(reading.includes("read_file") && ceo.bubble.textContent === reading, "道具の結果のあとに空白だけが届いても、状態の文を消さない");
  s.event({ type: "delta", role: "ceo", text: "読みました" });
  assert.equal(ceo.bubble.textContent, "読みました", "道具のあとの文は、新しく始める");
  s.event({ type: "text", role: "ceo", text: "読みました。次に進みます。" });
  s.event({ type: "delta", role: "ceo", text: "次" });
  assert.equal(ceo.bubble.textContent, "次", "確定した文のあとの文も、新しく始める");
  s.event({ type: "delta", role: "ceo", text: "あ".repeat(60) });
  s.event({ type: "delta", role: "ceo", text: "い" });
  assert.equal(ceo.bubble.textContent, `次${"あ".repeat(47)}…`, "長い文は、始めの 48 文字までを出す");
  s.event({ type: "delta", role: "ceo", text: " " });
  assert.equal(ceo.bubble.textContent, `次${"あ".repeat(47)}…`, "長い文のあとに空白が届いても、「…」を消さない");
  for (const text of ["あ", "い"]) s.event({ type: "delta", role: "gone", text });   // キャラクターのいない役職（一覧から消えた役職の、前の実行）の文でも止まらない
  assert.equal(ceo.bubble.textContent, `次${"あ".repeat(47)}…`);
});

test("動き-6: 欄が縮んで位置が端まで戻ったのを、人が上へ動かしたと読み違えない", () => {
  const f = flow();
  for (let n = 0; n < 5; n++) { f.render(line(n)); f.settle(); }
  // 道具の呼び出しの文字も、生成中の行に流れる。引数が長いと、行は何行分もの高さになる
  f.render({ type: "delta", role: "ceo", text: `<tool_call>${"x".repeat(800)}` }); f.settle();
  assert.equal(f.stream.scrollTop, f.bottom());
  f.render({ type: "tool_call", role: "ceo", name: "write_file", args: "{}" });             // 生成中の行が消えて、欄が縮む
  f.render({ type: "tool_result", role: "ceo", name: "write_file", text: "ok", ms: 3 });    // 同じコマのうちに、次の出来事が届く
  f.settle();
  assert.equal(f.stream.scrollTop, f.bottom(), "生成中の行が消えたあとも、新しい行に付いていく");
  f.render({ type: "delta", role: "ceo", text: `本文です。<tool_call>${"x".repeat(800)}` }); f.settle();
  f.render({ type: "text", role: "ceo", text: "本文です。" });                              // 確定した文は、道具の呼び出しの分だけ短い
  f.render({ type: "tool_call", role: "ceo", name: "read_file", args: "{}" });
  f.settle();
  assert.equal(f.stream.scrollTop, f.bottom(), "生成中の行が短くなったあとも、新しい行に付いていく");
  f.resize(400);                                                                            // 欄が高くなる（ウィンドウを広げた）と、位置は新しい端まで戻る
  f.render(line(5)); f.settle();
  assert.equal(f.stream.scrollTop, f.bottom(), "欄が高くなったあとも、新しい行に付いていく");
});

test("動き-7: 人が動かしていないのに下の端から離れたとき（画面に戻った、欄が低くなった）は追いかけ続け、結果を開いて読んでいる人の位置は奪わない", () => {
  const f = flow();
  for (let n = 0; n < 5; n++) { f.render(line(n)); f.settle(); }
  f.hide();                                                 // 別の画面を見ている間に、出来事がたまる
  for (let n = 5; n < 35; n++) f.render(line(n));
  f.settle();
  f.show();                                                 // 仕事の画面に戻った直後（まだ 1 コマも描いていない）に、次の出来事が届く
  assert.equal(f.stream.scrollTop, f.bottom(), "戻ったら、すぐ下の端にいる（何画面分も流さない）");
  f.render(line(35)); f.settle();
  assert.equal(f.stream.scrollTop, f.bottom(), "戻った直後の出来事で、古い位置に止まらない");
  f.resize(200); f.frame(); f.settle();                     // 欄が低くなる（ウィンドウを小さくした）。出来事は届いていない
  assert.equal(f.stream.scrollTop, f.bottom(), "出来事が届かなくても、欄の大きさが変わったら、下の端に置き直す");
  f.resize(120);                                            // さらに低くなる（スマホでキーボードが出た）
  f.render(line(36)); f.settle();
  assert.equal(f.stream.scrollTop, f.bottom(), "欄の大きさが変わった直後の出来事でも、追いかけをやめない");
  f.render(line(37));                                       // 追いついている途中で、開いていた結果を閉じた
  f.emit("toggle", { target: { open: false } }); f.settle();
  assert.equal(f.stream.scrollTop, f.bottom(), "閉じただけなら、追いかけ続ける");
  f.open(f.lines[30], 200);                                 // 途中の行の結果を開いた。動かしていないのに、下の端から 200 px 離れる
  const reading = f.stream.scrollTop;
  assert.ok(!f.stream.classList.contains("pinned"), "結果を開いて読んでいる間は、付いていく印を外す（ブラウザの位置合わせに任せる）");
  f.render(line(38)); f.settle();
  assert.equal(f.stream.scrollTop, reading, "開いた結果を読んでいる人の位置は奪わない");
  f.resize(150); f.frame(); f.settle();                     // 読んでいる間に、欄の大きさが変わる
  assert.equal(f.stream.scrollTop, reading, "読んでいる人の位置は、欄の大きさが変わっても動かさない");
  f.hide(); f.show();
  assert.equal(f.stream.scrollTop, reading, "読んでいる人は、画面を切り替えて戻っても、同じ位置にいる");
  f.stream.scrollTop = reading - 40;                        // 読んでいる人が動かした。その scroll の出来事が届く前に、別の画面へ切り替わる
  f.hide(); f.frame();
  f.show();
  assert.equal(f.stream.scrollTop, reading - 40, "隠れている間に届いた scroll の出来事で、下の端に戻ったと読み違えない");
  // 画面の切り替えは、仕事の画面に戻るときだけ、流れの欄に知らせる
  const told = [];
  const context = {
    $: () => ({ classList: { toggle() {} }, querySelectorAll: () => [] }), localStorage: { setItem() {} },
    loadHistory() {}, loadDeliverables() {}, loadIdeas() {}, loadOrg() {}, loadPartners() {}, workShown: () => told.push("work"),
  };
  vm.runInNewContext(`${part("  const VIEWS = [", "  $('tabs').addEventListener('click'")}\nglobalThis.show = show;`, context);
  context.show("history"); context.show("work");
  assert.deepEqual(told, ["work"]);
});

test("動き-8: 開いた実行の今までの出来事は、動かさずに一気に描いて下の端に置き、そのあと届いた行からまた動かす", () => {
  const f = flow();
  for (let n = 0; n < 6; n++) { f.render(line(n)); f.settle(); }
  f.stream.scrollTop = 100; f.settle();                     // 前の実行を、上へ動かして読んでいた
  f.clear();
  f.replay(Array.from({ length: 30 }, (_, n) => line(n)));
  assert.equal(f.stream.scrollTop, f.bottom(), "開いた実行は、下の端から見る");
  assert.ok(f.lines.filter((l) => l.inside).every((l) => !l.classList.contains("in")), "今までの行には、出てくる動きを付けない");
  f.render(line(30));
  assert.ok(f.last().classList.contains("in"), "開いたあとに届いた行は、また動かす");
  f.settle();
  assert.equal(f.stream.scrollTop, f.bottom(), "開いた実行の新しい行に、付いていく");
  f.clear();                                                // 下の端にいるときに、別の実行を開く
  f.replay(Array.from({ length: 30 }, (_, n) => line(n)));
  assert.equal(f.pending(), 0, "1 件ずつ追いかける動きを作らない（長い実行で固まる）");
  assert.equal(f.stream.scrollTop, f.bottom());
});

test("動き-9: 出てくる動きは、見えている画面に今届いた行に、1 回だけ付ける", () => {
  const f = flow();
  f.render({ type: "tool_call", role: "ceo", name: "read_file", args: "{}" });
  const first = f.last();
  assert.ok(first.classList.contains("in"), "今届いた行は、下から出す");
  f.emit("animationend", { animationName: "msgin", target: first });
  assert.ok(!first.classList.contains("in"), "出終わった行の印は外す（残すと、画面を切り替えて戻るたびに、全部の行が出直す）");
  f.render(line(1));
  f.emit("animationcancel", { animationName: "msgin", target: f.last() });   // 出ている途中で、画面が隠れた
  assert.ok(!f.last().classList.contains("in"));
  f.hide();                                                 // 別の画面を見ている間に届いた行
  f.render(line(2));
  assert.ok(!f.last().classList.contains("in"), "見えていない間に届いた行には付けない（戻ったときに、まとめて出直す）");
  f.show(); f.flags.less = true;                            // OS で「動きを減らす」にしている
  f.render(line(3));
  assert.ok(!f.last().classList.contains("in"));
  f.flags.less = false; f.flags.noAnim = true;              // 設定の「動き」を切っている
  f.render(line(4));
  assert.ok(!f.last().classList.contains("in"));
  f.render({ type: "delta", role: "ceo", text: "静かに" });
  assert.equal(f.made.at(-1).className, "msg live", "生成中の行にも付けない");
  f.flags.noAnim = false;                                   // 入れ直したら、次に届いた行からまた付ける
  f.render({ type: "tool_call", role: "ceo", name: "read_file", args: "{}" });
  assert.ok(f.last().classList.contains("in"));
});

test("動き-10: 取得の棒は、描き直すたびに、画面に見えている幅から新しい幅へ動かす", () => {
  // 棒の作り物。seen は、画面に見えている幅（%）。幅を書き換えても、動きが進むまでは前の幅が見えている
  let bars = [];
  const catalog = {
    set innerHTML(text) {
      bars = [...text.matchAll(/<i ([^>]*)>/g)].map((m) => {
        const attr = (name) => (new RegExp(`${name}="([^"]*)"`).exec(m[1]) || [])[1];
        const placed = parseFloat(/width:([^%]*)%/.exec(attr("style"))[1]);
        const bar = { dataset: { id: attr("data-id"), pct: attr("data-pct") }, placed, seen: placed, read: false, after: null, parentNode: { clientWidth: 200 } };
        // after は、新しい幅を書いた時に、置いた幅がもう読まれていたか（読むと、ブラウザは配置を計算する）
        let width = `${placed}%`;
        bar.style = { get width() { return width; }, set width(v) { bar.after = bar.read; width = v; } };
        Object.defineProperty(bar, "offsetWidth", { get() { bar.read = true; return 0; } });
        bar.getBoundingClientRect = () => ({ width: bar.parentNode.clientWidth * bar.seen / 100 });
        return bar;
      });
    },
    querySelectorAll: (sel) => bars.filter((b) => !sel.includes("data-id") || b.dataset.id),
  };
  const context = { $: () => catalog, esc: (s) => String(s ?? ""), poll() {} };
  vm.runInNewContext(`${part("  const gb = (n)", "  const poll = (id)")}\nglobalThis.renderCatalog = renderCatalog;`, context);
  const model = { id: "m1", label: "M1", bytes: 1e9, downloading: { percent: 10 } };
  context.renderCatalog([model]);
  assert.equal(bars[0].placed, 10, "最初は、今の進みの幅で出す（0 から伸ばさない）");
  bars[0].seen = 10; model.downloading.percent = 15;        // 1 秒後。前の動きは終わっている
  context.renderCatalog([model]);
  assert.equal(bars[0].placed, 10, "前の幅で置いてから");
  assert.equal(bars[0].style.width, "15%", "新しい幅にする（間を動かす）");
  assert.equal(bars[0].after, true, "置いた幅で配置を計算させてから、新しい幅にする（させないと、間を動かさずに 1 コマで飛ぶ）");
  assert.match(html, /\.bar i \{[^}]*transition: width \d/, "間を動かすのは、CSS の決まり");
  bars[0].seen = 12; model.downloading.percent = 20;        // 動きの途中（12% まで来た所）で描き直す（2 つ同時の取得、手で押した更新）
  context.renderCatalog([model]);
  assert.equal(bars[0].placed, 12, "見えている幅から続ける（前の目標の幅へ 1 コマで飛ばない）");
  assert.equal(bars[0].style.width, "20%");
  bars[0].parentNode.clientWidth = 0; model.downloading.percent = 25;   // 設定の画面を見ていない間は、幅が読めない
  context.renderCatalog([model]);
  assert.equal(bars[0].placed, 20, "読めないときは、前の目標の幅から続ける");
});

test("動き-11: マウスを載せた社員は、動きの途中の姿勢のまま、揺れだけが速くなる", async () => {
  const rates = [];
  const sway = { effect: { getTiming: () => ({ duration: 4200 }) }, updatePlaybackRate: (rate) => rates.push(rate) };
  const puppet = { querySelectorAll: () => [{ getAnimations: () => [sway] }], contains: () => false };
  const org = new Element();
  vm.runInNewContext(part("  const HOVER_MS = ", "  const orgNode = (n, depth)"), { $: () => org });
  await org.fire("mouseover", { target: { closest: () => puppet }, relatedTarget: null });
  await org.fire("mouseout", { target: { closest: () => puppet }, relatedTarget: null });
  assert.deepEqual(rates, [3.5, 1], "載せている間は 1 往復 1.2 秒、外すと元の速さ（動きの長さは変えない）");
});

test("動き-12: 設定の「動き」を切ったときと、OS で動きを減らしているときは、小さい窓の後ろの幕も動かさない", () => {
  // CSS の決まりに入っていることだけを見る（効き目は、ブラウザで測る）
  const rules = html.split("\n");
  assert.match(rules.find((l) => l.includes("body.no-anim *,")) || "", /body\.no-anim \*::backdrop/);
  assert.match(rules.find((l) => l.includes("prefers-reduced-motion") && l.includes(".view.active")) || "", /dialog\[open\]::backdrop/);
});

test("動き-13: 長い生成中の行が消える・短くなるときは、高さを何コマかに分けて畳む（上の行が 1 コマで飛ばない）", () => {
  const f = flow(), tool = { type: "tool_call", role: "ceo", name: "write_file", args: "{}" };
  const result = { type: "tool_result", role: "ceo", name: "write_file", text: "ok", ms: 3 };
  const list = (moved) => moved.map((x) => x.toFixed(0)).join(", ");
  // 畳んでいる間の 1 コマごとの動きの、いちばん大きい物と小さい物の差（px）。この作り物の畳む動きは、どのコマも同じ高さだけ縮む。
  // 上の行が畳む動きと同じ調子で動いていれば、差は無い。止まっていて途中から動き出すと、差が出る
  const uneven = (moved) => Math.max(...moved) - Math.min(...moved);
  const long = (head = "") => { f.render({ type: "delta", role: "ceo", text: `${head}<tool_call>${"x".repeat(800)}` }); f.settle(); return f.made.at(-1); };
  // 出来事を描いてから落ち着くまでの、1 コマごとの位置の動き（px）。先へ進む（上の行が上へ動く）のは正、戻る（上の行が下りる）のは負。描く前の位置から数える
  // （描く途中で高さを読むと、その時に位置が動く。画面に出るのは、次のコマ）
  const steps = (draw) => {
    const moved = [];
    let top = f.stream.scrollTop;
    draw();
    do { f.frame(); moved.push(f.stream.scrollTop - top); top = f.stream.scrollTop; } while (f.busy() && moved.length < 300);
    return moved;
  };
  for (let n = 0; n < 5; n++) { f.render(line(n)); f.settle(); }
  const tall = long(), heights = [], was = tall.offsetHeight;   // 道具の呼び出しの文字が流れて、440 px の行になっている
  f.stream.addEventListener("scroll", () => { if (tall.inside) heights.push(tall.offsetHeight); });
  let moved = steps(() => {
    f.render(tool);                                         // 道具の行（120 px）に替わる
    assert.ok(tall.inside, "長い行は、すぐには消さない");
    assert.equal(tall.style.overflow, "hidden", "畳む間は、低くなった行からはみ出す文を隠す");
    assert.ok(tall.offsetHeight <= was, "畳み始めの高さは、畳む前の高さを超えない");
  });
  assert.ok(Math.min(...moved) > -110, `上の行が 1 コマで動くのは、消えた高さの 4 分の 1 まで（${Math.min(...moved)} px）`);
  // 新しい行の分を先に追いかけると、上の行は、いったん上へ動いてから、畳む動きに押されて下りてくる（往復して見える）。
  // 畳む動きが縮める分は、追いかけない。縮みが新しい行の分を越えるまで位置を保ち、そのあとは縮みと一緒に戻る
  assert.ok(Math.max(...moved) <= 0, `畳んでいる間は、位置を先へ進めない（${list(moved)}）`);
  // 位置を保って縮みに任せると、新しい行の分が縮むまで止まっていた上の行が、畳む動きの途中の速さで急に動き出す
  assert.ok(moved.length > 12 && uneven(moved.slice(1, -2)) < 1, `上の行は、畳み始めから畳み終わりまで、畳む動きと同じ調子で動く（${list(moved)}）`);
  assert.equal(tall.inside, false, "畳み終わったら消す");
  assert.deepEqual(heights, [...heights].sort((a, b) => b - a), "畳んでいる行は、消えるまでの間に、元の高さへ戻らない");
  assert.ok(heights.length > 8 && heights.length < 30, `畳むのに 0.5 秒も掛けない（${heights.length} コマ）`);
  assert.equal(f.stream.scrollTop, f.bottom());
  f.render({ type: "delta", role: "ceo", text: "<tool_call>{}" }); f.settle();
  const small = f.made.at(-1);                              // 1 行の生成中の行（40 px）
  f.render(tool); f.settle();
  assert.equal(small.inside, false);
  assert.ok(!small.style.overflow, "次の行より高くない行は、畳まずに入れ替える");
  const said = long("本文です。");
  moved = steps(() => f.render({ type: "text", role: "ceo", text: "本文です。" }));   // 確定した文は、道具の呼び出しの分だけ短い（440 → 40 px）
  assert.ok(Math.min(...moved) > -110, `確定して短くなる行も、何コマかに分けて縮める（${Math.min(...moved)} px）`);
  assert.ok(moved.length > 12 && uneven(moved.slice(0, -2)) < 1, `新しい行が無いときは、縮む動きのとおりに動く（前の畳む動きの割合を持ち越さない。${list(moved)}）`);
  assert.equal(said.offsetHeight, 40);
  assert.equal(f.stream.scrollTop, f.bottom());
  long("本文です。");
  moved = steps(() => {                                       // 確定した文のすぐあとに、道具の行と結果の行が届く（普通の順番）
    f.render({ type: "text", role: "ceo", text: "本文です。" });
    f.render(tool); f.render(result);
  });
  assert.ok(Math.max(...moved) <= 0 && Math.min(...moved) > -110, `縮めている間に届いた行の分も、先へ進めない（${list(moved)}）`);
  assert.ok(uneven(moved.slice(1, -2)) < 1, `縮めている間に届いた行の分も、縮む動きと同じ調子で見せる（${list(moved)}）`);
  assert.equal(f.stream.scrollTop, f.bottom());
  long();
  moved = steps(() => { f.render(tool); for (let n = 10; n < 15; n++) f.render(line(n)); });   // 畳む高さ（440 px）より多い行（720 px）が、続けて届く
  assert.ok(Math.min(...moved) >= 0, `畳む分より多く届いたときは、多い分だけ先へ進めて、戻さない（${list(moved)}）`);
  assert.ok(moved.slice(0, 5).reduce((sum, x) => sum + x, 0) > (720 - 440) / 2, `多い分は、畳み終わるのを待たずに、いつもの速さで追いかける（${list(moved)}）`);
  assert.equal(f.stream.scrollTop, f.bottom());
  f.render({ type: "delta", role: "ceo", text: `<tool_call>${"x".repeat(800)}` });   // 長い行が届いて、追いついている途中で、
  f.frame(); f.frame();
  moved = steps(() => f.render(tool));                      // 道具の行に替わる
  assert.ok(moved[0] === 0 && Math.min(...moved) > -30, `追いついている途中で畳み始めても、位置を一度に戻さない（${list(moved)}）`);
  assert.equal(f.stream.scrollTop, f.bottom());
  long();
  moved = steps(() => { f.render(tool); f.resize(280); });   // 畳み始めたコマで、欄の大きさも変わる（ウィンドウの端を引いている）
  assert.ok(Math.max(...moved) <= 0, `畳んでいる間は、欄の大きさが変わっても、位置を先へ進めない（${list(moved)}）`);
  assert.equal(f.stream.scrollTop, f.bottom());
  f.resize(300); f.frame(); f.settle();
  f.render({ type: "delta", role: "ceo", text: `<tool_call>${"x".repeat(320)}` }); f.settle();   // 200 px の生成中の行
  moved = steps(() => {
    f.render(tool); f.frame(); f.frame(); f.frame();
    f.resize(150);                                          // 畳んでいる途中で、欄が、畳む高さより大きく低くなる（スマホでキーボードが出た）
  });
  assert.ok(Math.min(...moved) >= 0, `畳む分より大きく欄が低くなったときは、足りない分だけ先へ進める（${list(moved)}）`);
  assert.equal(f.stream.scrollTop, f.bottom(), "畳んでいる途中で欄が低くなっても、下の端に着く");
  f.resize(300); f.frame(); f.settle();
  long();
  f.render(tool); f.frame(); f.frame(); f.frame();          // 畳んでいる途中で、人が上へ動かして、すぐ下の端に戻す
  f.stream.scrollTop -= 200; f.frame();
  f.stream.scrollTop = f.bottom(); f.frame();
  moved = steps(() => f.render({ type: "delta", role: "ceo", text: "続き" }));   // 下の端に戻したあと、畳み終わる前に、次の文が届く
  assert.ok(moved[0] >= 0, `追いかけ直した最初のコマで、前の割合のまま位置を戻さない（${list(moved)}）`);
  assert.equal(f.stream.scrollTop, f.bottom());
  f.render(tool); f.settle();
  const folding = long();
  f.render(tool); f.frame(); f.frame(); f.frame();
  f.render(result);                                         // 畳んでいる途中で、次の出来事が届く
  for (let n = 0; n < 300 && folding.inside; n++) f.frame();
  f.render(line(9));                                        // 畳み終わったコマのすぐあとにも、次の出来事が届く
  f.settle();
  assert.equal(f.stream.scrollTop, f.bottom(), "畳んでいる途中と、畳み終わった直後に届いた行にも、付いていく");
  long();
  f.render(tool); f.frame(); f.frame();
  f.clear();                                                // 畳んでいる途中で、欄が空になる（別の実行を開いた）
  f.replay(Array.from({ length: 6 }, (_, n) => line(n)));
  f.render(line(6)); f.settle();
  assert.equal(f.stream.scrollTop, f.bottom(), "畳んでいる途中で欄を空にしても、開いた実行の新しい行に付いていく");
  const hidden = long();
  f.hide(); f.render(tool);
  assert.equal(hidden.inside, false, "見えていないときは、すぐ消す");
  f.show(); f.settle();
  const off = long();
  f.flags.noAnim = true;
  f.render(tool);
  assert.equal(off.inside, false, "動きを切っているときも、すぐ消す");
  assert.equal(f.pending(), 0);
});

// 実行を開く・つなぐ所だけを切り出して動かす
function runs(list) {
  const drawn = [], sources = [], shown = [], toasts = [], lost = [], work = { active: true };
  const context = {
    stream: {}, renderNav() {}, resetStage() {}, setRunning() {}, renderStage() {}, chara: {}, esc: String, loadHistory() {},
    show: (v) => { shown.push(v); work.active = v === "work"; }, toast: (s) => toasts.push(s), offline: (on) => lost.push(on),
    render: (ev) => drawn.push(ev.n), replay: (events) => events.forEach((ev) => drawn.push(ev.n)),
    $: (id) => (id === "view-work" ? { classList: { contains: () => work.active } } : {}),
    state: { es: null, current: null, runs: [], roles: [] },
    api: async (path) => (path === "/api/state" ? { runs: Object.values(list), roles: [], settings: {}, company: {}, cadences: {} }
      : path === "/api/workspace" ? { items: [], path: "" } : list[path.split("/").pop()]),
    EventSource: class { constructor(url) { this.url = url; this.on = {}; this.readyState = 0; sources.push(this); } addEventListener(n, cb) { this.on[n] = cb; } close() { this.readyState = 2; } },
  };
  vm.runInNewContext(part("  let opened = 0;", "  $('runBtn').addEventListener") + part("  const reading = ", "  (async () => {")
    + "\nObject.assign(globalThis, { openRun, refreshState, reading });", context);
  return { ...context, drawn, sources, shown, toasts, lost, work };
}

test("B-047: 社員が自分で始めた仕事は、画面を切り替えずにつなぎ、読んでいる過去の実行は奪わない", async () => {
  const list = { a: { id: "a", status: "running", events: [] } };
  const s = runs(list);
  s.work.active = false;                                   // 履歴を見ている
  await s.refreshState(); await wait(1);
  assert.equal(s.state.current, "a"); assert.equal(s.sources.length, 1);
  assert.deepEqual(s.shown, [], "見ている画面を替えない");
  s.state.es = null; s.state.current = null; s.work.active = true;
  list.old = { id: "old", status: "done", events: [] };
  await s.openRun("old");                                  // 人が過去の実行を開いて読んでいる
  assert.deepEqual(s.shown, ["work"], "押して開いたときは、仕事の画面に切り替える");
  await s.refreshState(); await wait(1);
  assert.equal(s.state.current, "old");
  s.work.active = false;                                   // 別の画面へ移ったら、読み終えている
  await s.refreshState(); await wait(1);
  assert.equal(s.state.current, "a");
});

test("B-047: 流れが切れてつなぎ直しても、出来事を 2 回描かず、終わり方に合わせて知らせる", async () => {
  const s = runs({ a: { id: "a", status: "running", events: [{ n: 1 }] } });
  await s.openRun("a");
  const es = s.sources[0], send = (n) => es.onmessage({ data: JSON.stringify({ n }) });
  es.onopen(); send(1); send(2);
  es.readyState = 0; es.onerror();                         // 切れた。ブラウザが自分でつなぎ直す
  assert.equal(s.state.es, es, "1 回切れただけで、つなぐのをやめない");
  assert.equal(s.lost.at(-1), true);
  es.onopen(); send(1); send(2); send(3);                  // 最初から流れ直す
  assert.deepEqual(s.drawn, [1, 2, 3]);
  assert.equal(s.lost.at(-1), false);
  es.on.end({ data: JSON.stringify({ status: "error" }) });
  assert.match(s.toasts.at(-1), /失敗/);
  assert.equal(s.state.es, null);
});

test("B-047: Esc で実行が止まるのは、窓もメニューも開いていない仕事の画面だけ", () => {
  let keydown, stops = 0;
  const dlg = { open: false }, work = { active: true }, menus = [];
  const context = {
    document: { addEventListener: (name, cb) => { keydown = cb; } }, VIEWS: [], show() {}, showSettings() {}, state: { current: "a" },
    menubar: { querySelectorAll: () => menus },
    $: (id) => ({ dlg, stopBtn: { style: {}, click: () => stops++ }, "view-work": { classList: { contains: () => work.active } } }[id]),
  };
  vm.runInNewContext(part("  document.addEventListener('keydown'", "  // ---------- 設定 ----------"), context);
  const esc = (extra = {}) => { keydown({ key: "Escape", ...extra }); return stops; };
  dlg.open = true; assert.equal(esc(), 0); dlg.open = false;
  assert.equal(esc({ isComposing: true }), 0);
  menus.push({ classList: { remove: () => menus.pop() } }); assert.equal(esc(), 0); assert.equal(menus.length, 0, "メニューは閉じる");
  work.active = false; assert.equal(esc(), 0); work.active = true;
  assert.equal(esc(), 1);
});

test("画面の台本は、全体として読み込める（部分だけを動かす試験では、同じ名前の二重の宣言に気づけない）", () => {
  for (const [, code] of html.matchAll(/<script>([\s\S]*?)<\/script>/g)) assert.doesNotThrow(() => new vm.Script(code));
});
