const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const indexHtml = fs.readFileSync(
  path.join(__dirname, "..", "web", "index.html"),
  "utf8",
);
const pageScript = indexHtml.match(/<script>([\s\S]*?)<\/script>/)[1];
const loaders = pageScript.slice(0, pageScript.indexOf("function drawPerformanceChart"));
const refreshAction = indexHtml.match(/<button onclick="([^"]+)">刷新<\/button>/)[1];

function createPage(requestOverride) {
  const requests = [];
  const elements = new Map();
  const context = vm.createContext({
    AbortController,
    $: (id) => {
      if (!elements.has(id)) elements.set(id, {});
      return elements.get(id);
    },
    document: { querySelectorAll: () => [] },
    money: String,
    pct: String,
    text: String,
    drawPerformanceChart: () => {},
    api: async (url, options) => {
      requests.push(url);
      if (requestOverride) return requestOverride(url, options);
      if (url.startsWith("/api/dashboard")) {
        return {
          has_errors: false,
          decisions: [],
          portfolio: { price_data_ok: true, buckets: [], assets: [] },
        };
      }
      const refreshed = new URL(url, "http://localhost").searchParams.get("refresh") === "true";
      return {
        data_ok: refreshed,
        errors: refreshed ? [] : [{ asset: "CRCL", message: "Invalid latest price for CRCL" }],
        summary: {},
        series: [],
      };
    },
  });
  vm.runInContext(loaders, context);
  return { context, requests, elements };
}

test("refresh button rebuilds both dashboard and the selected performance curve", async () => {
  const page = createPage();
  await page.context.loadPerformance("CRCL_GROWTH");
  assert.equal(page.elements.get("performance-warning").hidden, false);
  page.requests.length = 0;

  await vm.runInContext(refreshAction, page.context);

  assert.deepEqual(page.requests, [
    "/api/dashboard?refresh=true",
    "/api/performance?scope=CRCL_GROWTH&refresh=true",
  ]);
  assert.equal(page.elements.get("performance-warning").hidden, true);
  assert.equal(page.elements.get("performance-warning").textContent, "");
});

test("initial load and switching performance tabs keep using the cache", async () => {
  const page = createPage();
  await page.context.load();
  await page.context.loadPerformance("US_INDEX_CORE");

  assert.deepEqual(page.requests, [
    "/api/dashboard",
    "/api/performance?scope=all",
    "/api/performance?scope=US_INDEX_CORE",
  ]);
});

test("VIX renders to the left of Fear & Greed and aligns its thresholds with the arc", () => {
  assert.match(indexHtml, /<div class="market-gauges">[\s\S]*?id="vix-dial"[\s\S]*?id="fear-greed-dial"/);
  const page = createPage();
  const css = fs.readFileSync(path.join(__dirname, "../web/static/style.css"), "utf8");
  const arcStyle = css.match(/\.fear-greed-arc::before\s*\{([^}]+)\}/)[1];
  // Use the arc's actual colored segments, excluding the gaps between colors.
  const [red, orange, , yellowGreen, green] = Array.from(
    arcStyle.matchAll(/#[0-9a-f]{6}\s+(\d+)deg\s+(\d+)deg/g),
    ([, min, max]) => [Number(min), Number(max)],
  );
  for (const [value, signal, tone, label, stale, [min, max]] of [
    [30, "buy", "fear", "高波动", false, red],
    [65, "buy", "fear", "高波动", true, red],
    [29.99, null, "neutral", "中性", false, [orange[0], yellowGreen[1]]],
    [15.01, null, "neutral", "中性", false, [orange[0], yellowGreen[1]]],
    [15, "sell", "greed", "低波动", false, green],
    [9.14, "sell", "greed", "低波动", false, green],
  ]) {
    page.context.renderVix({ value, signal, stale, as_of: "2026-12-01" });
    const html = page.elements.get("vix-dial").innerHTML;
    const left = Number(html.match(/left:([\d.]+)px/)[1]);
    const angle = Math.acos((52 - left) / 44) * 180 / Math.PI;
    assert.ok(angle >= min && angle <= max, `VIX ${value}: marker angle ${angle} outside ${min}–${max}`);
    assert.ok(html.includes(`fear-greed-reading ${tone}`));
    assert.ok(html.includes(`<strong>${value.toFixed(2)}</strong><small>${stale ? "上次 · " : ""}${label}</small>`));
    assert.ok(html.includes("Cboe · 2026-12-01 美东收盘"));
  }
});

test("VIX shows the empty reading for unavailable or invalid data", () => {
  const page = createPage();
  for (const reading of [undefined, { value: null }, { value: 0 }, { value: -1 }, { value: Infinity }, { value: "30" }]) {
    page.context.renderVix(reading);
    const html = page.elements.get("vix-dial").innerHTML;
    assert.match(html, /<strong>—<\/strong><small>暂无数据<\/small>/);
    assert.doesNotMatch(html, /fear-greed-marker/);
  }
});

test("a slow response cannot overwrite the newer selected curve", async () => {
  let finishFirst;
  let firstSignal;
  const page = createPage((url, { signal }) => {
    if (url.includes("BTC_CYCLE")) {
      firstSignal = signal;
      return new Promise(resolve => { finishFirst = resolve; });
    }
    return Promise.resolve({ data_ok: true, summary: { cost: 20 }, series: [] });
  });
  const first = page.context.loadPerformance("BTC_CYCLE");
  await page.context.loadPerformance("US_INDEX_CORE");
  assert.equal(firstSignal.aborted, true);
  finishFirst({ data_ok: false, summary: { cost: 10 }, series: [] });
  await first;

  assert.equal(page.elements.get("performance-warning").hidden, true);
  assert.match(page.elements.get("performance-summary").innerHTML, /<strong>20<\/strong>/);
});

test("an invalid read token is removed and only a successful replacement is saved", async () => {
  const common = fs.readFileSync(path.join(__dirname, "../web/static/common.js"), "utf8");
  const storage = new Map([["dca_read_token", "old-test-value"]]);
  const replies = [403, 403, 403, 200];
  const authHeaders = [];
  let entered = "bad-test-value";
  const context = vm.createContext({
    prompt: () => entered,
    sessionStorage: {
      getItem: key => storage.get(key),
      removeItem: key => storage.delete(key),
      setItem: (key, value) => storage.set(key, value),
    },
    fetch: async (url, options) => {
      authHeaders.push(options.headers["X-DCA-Read-Token"]);
      const status = replies.shift();
      return { status, ok: status === 200, text: async () => "Forbidden", json: async () => ({ ok: true }) };
    },
  });
  vm.runInContext(common, context);
  await assert.rejects(context.api("/api/health"), /Forbidden/);
  assert.equal(storage.has("dca_read_token"), false);
  entered = "good-test-value";
  await context.api("/api/health");
  assert.deepEqual(authHeaders, ["old-test-value", "bad-test-value", undefined, "good-test-value"]);
  assert.equal(storage.get("dca_read_token"), "good-test-value");
});

test("the trade form preserves an edited sale's actual shares and defaults to the Beijing date", () => {
  const html = fs.readFileSync(path.join(__dirname, "../web/transactions.html"), "utf8");
  const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
  const fields = new Map([
    ["tx-form", { reset() {} }],
    ["bucket", { value: "BTC_CYCLE" }],
  ]);
  class BeijingMidnight extends Date {
    constructor() { super("2026-11-30T16:03:00Z"); }
  }
  const context = vm.createContext({
    Date: BeijingMidnight,
    $: (id) => {
      if (!fields.has(id)) fields.set(id, {});
      return fields.get(id);
    },
    scrollTo() {},
  });
  vm.runInContext(script.slice(0, script.indexOf("async function del")), context);
  context.resetForm();
  assert.equal(fields.get("date").value, "2026-12-01");
  vm.runInContext(`records = [{
    id: 1, asset: "CRCL", bucket: "CRCL_GROWTH", side: "sell", date: "2026-11-30",
    amount_usd: 100, price: 40, shares: -2.450012345
  }]`, context);
  context.edit(1);
  assert.equal(context.formData().shares, 2.450012345);
});
