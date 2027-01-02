const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { test } = require("node:test");
const vm = require("node:vm");

const html = readFileSync(require("node:path").join(__dirname, "../ui/index.html"), "utf8");
const handler = html.match(/^  \$\('taskForm'\)\.addEventListener\('submit', async ev => \{[\s\S]*?^  \}\);/m);
assert.ok(handler, "task submit handler");

function setup(fetch) {
  let submitted;
  const input = { value: "保留している依頼" };
  const night = { checked: true };
  const fields = {
    taskForm: { addEventListener(_name, cb) { submitted = cb; } },
    taskTitle: input, taskNight: night, taskRole: { value: "ceo" },
    taskKind: { value: "その他" }, taskPri: { value: "2" },
  };
  const notices = [];
  let refresh = 0;
  vm.runInNewContext(handler[0], {
    $: (key) => fields[key], ask: fetch,
    toast: (msg) => notices.push(msg), loadTasks: () => { refresh++; },
  });
  return { input, night, notices, refreshes: () => refresh, submit: () => submitted({ preventDefault() {} }) };
}

test("ledger error is shown without discarding the request", async () => {
  const state = setup(async () => ({ ok: true, json: async () => ({ error: "帳簿を読めません" }) }));
  await state.submit();
  assert.equal(state.input.value, "保留している依頼");
  assert.equal(state.night.checked, true);
  assert.deepEqual(state.notices, ["帳簿を読めません"]);
  assert.equal(state.refreshes(), 0);
});

test("success clears the form and refreshes the list", async () => {
  const state = setup(async () => ({ ok: true, json: async () => ({ id: "new" }) }));
  await state.submit();
  assert.equal(state.input.value, "");
  assert.equal(state.night.checked, false);
  assert.deepEqual(state.notices, []);
  assert.equal(state.refreshes(), 1);
});

test("pressing again while waiting does not add the task twice", async () => {
  let answer, sent = 0;
  const state = setup(() => { sent++; return new Promise((done) => { answer = done; }); });
  const first = state.submit();
  await state.submit();
  assert.equal(sent, 1);
  answer({ ok: true, json: async () => ({ id: "new" }) });
  await first;
  assert.equal(state.input.readOnly, false);
});
