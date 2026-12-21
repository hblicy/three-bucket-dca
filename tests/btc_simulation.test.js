const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const read = file => fs.readFileSync(path.join(__dirname, "../web", file), "utf8");
const script = read("btc-simulation.html").match(/<script>([\s\S]*?)<\/script>/)[1];

test("simulation renders a separate baseline, signed deltas and ordered events on read-only refresh", async () => {
  const elements = {};
  const document = { getElementById: id => elements[id] ??= { addEventListener() {} } };
  const calls = [];
  const event = { day: "2026-11-09", lot: "2026-11-09", reason: "减仓", price: 100, btc: -.5, cash: 50 };
  const baseline = { plan: "baseline", btc: 1, cash: 0, value: 100, return_pct: 0, drawdown_pct: -20, events: [] };
  let data = {
    count: 1, principal: 100, baseline,
    accounts: [
      { ...baseline, plan: "B", vs_baseline: -2, events: [{ ...event, reason: "B 组" }] },
      { ...baseline, plan: "E", vs_baseline: 3, events: [event] },
    ],
  };
  const context = vm.createContext({ document });
  vm.runInContext(read("static/common.js"), context);
  context.api = async (...args) => { calls.push(args); return data; };
  await vm.runInContext(script, context);
  assert.equal(elements.results.hidden, false);
  assert.match(elements.plans.innerHTML, /原动态定投/);
  assert.match(elements.plans.innerHTML, /\+3\.00/);
  assert.match(elements.plans.innerHTML, /-2\.00/);
  assert.match(elements.events.innerHTML, /减仓[\s\S]*-0\.50000000[\s\S]*\+50\.00[\s\S]*B 组/);
  data = { count: 0, start: "2026-01-04" };
  await context.refreshSimulation();
  assert.equal(elements.results.hidden, true);
  assert.match(elements.status.textContent, /暂无 BTC 买入/);
  assert.deepEqual(calls, [["/api/btc-simulation"], ["/api/btc-simulation"]]);
});
