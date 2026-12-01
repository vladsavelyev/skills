import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { inflateSync } from "node:zlib";

const MEASURE = readFileSync(new URL("../measure.js", import.meta.url), "utf8")
  .trimEnd()
  .replace(/;$/, "");
const DRAW = new URL("../draw.html", import.meta.url).href;
const CHROME = process.env.CHROME ?? "google-chrome";
const VIEWPORT = { width: 800, height: 600 };
const DEADLINE_MS = 10_000;

function within(promise, what) {
  let timer;
  const late = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`no ${what} after ${DEADLINE_MS} ms`)), DEADLINE_MS);
  });
  return Promise.race([promise, late]).finally(() => clearTimeout(timer));
}

let browser;
let shots;
let blank;
before(async () => {
  browser = await launchChrome();
  shots = mkdtempSync(join(tmpdir(), "annotate-shots."));
  const p = await page("");
  blank = await p.shoot("blank.png");
  await p.close();
});
after(async () => {
  await browser?.close();
  if (shots) rmSync(shots, { recursive: true });
});

async function launchChrome() {
  const profile = mkdtempSync(join(tmpdir(), "annotate-test."));
  const chrome = spawn(
    CHROME,
    ["--headless=new", "--no-sandbox", `--user-data-dir=${profile}`, "--remote-debugging-port=0"],
    { stdio: ["ignore", "ignore", "pipe"] },
  );
  const exited = new Promise((resolve) => chrome.once("close", resolve));
  const stop = async () => {
    try {
      chrome.kill();
      await within(exited, `exit of ${CHROME} after SIGTERM`);
    } finally {
      rmSync(profile, { recursive: true });
    }
  };
  try {
    const url = await within(
      new Promise((resolve, reject) => {
        let err = "";
        chrome.stderr.on("data", (chunk) => {
          err += chunk;
          const m = err.match(/DevTools listening on (ws:\S+)/);
          if (m) resolve(m[1]);
        });
        chrome.once("error", reject);
        chrome.once("exit", (code) => reject(new Error(`Chrome exited with ${code}:\n${err}`)));
      }),
      `"DevTools listening on" from ${CHROME}`,
    );
    return { url, close: stop };
  } catch (error) {
    await stop();
    throw error;
  }
}

async function connect(url) {
  const ws = new WebSocket(url);
  await within(
    new Promise((resolve, reject) => {
      ws.onopen = resolve;
      ws.onerror = () => reject(new Error(`can't connect to ${url}`));
    }),
    `connection to ${url}`,
  );
  let id = 0;
  const pending = new Map();
  const waiting = new Map();
  ws.onmessage = ({ data }) => {
    const msg = JSON.parse(data);
    if (msg.method) {
      waiting.get(msg.method)?.(msg.params);
      waiting.delete(msg.method);
      return;
    }
    const call = pending.get(msg.id);
    if (!call) return;
    pending.delete(msg.id);
    if (msg.error) call.reject(new Error(msg.error.message));
    else call.resolve(msg.result);
  };
  ws.onclose = () => {
    for (const call of pending.values()) call.reject(new Error(`the socket to ${url} closed`));
    pending.clear();
  };
  const send = (method, params = {}) =>
    within(
      new Promise((resolve, reject) => {
        pending.set(++id, { resolve, reject });
        ws.send(JSON.stringify({ id, method, params }));
      }),
      `answer to ${method}`,
    );
  const next = (method) =>
    within(new Promise((resolve) => waiting.set(method, resolve)), `${method} event`);
  return { send, next, close: () => ws.close() };
}

// A tab of its own at `url`, its viewport emulated as cdt's `emulate` does.
async function tab(url, { dpr = 1, ...viewport } = VIEWPORT) {
  const origin = `http://${new URL(browser.url).host}`;
  const target = await within(
    fetch(`${origin}/json/new`, { method: "PUT" }).then((response) => response.json()),
    "new tab from /json/new",
  );
  const { send, next, close } = await connect(target.webSocketDebuggerUrl);

  async function run(expression) {
    const { result, exceptionDetails } = await send("Runtime.evaluate", {
      expression,
      returnByValue: true,
      awaitPromise: true,
    });
    if (exceptionDetails) {
      throw new Error(exceptionDetails.exception?.description ?? exceptionDetails.text);
    }
    return result.value;
  }

  const metrics = { ...viewport, deviceScaleFactor: dpr, mobile: false };
  await send("Emulation.setDeviceMetricsOverride", metrics);
  await send("Page.enable");
  const loaded = next("Page.loadEventFired");
  await send("Page.navigate", { url });
  await loaded;

  const capture = async (params) =>
    Buffer.from(
      (await send("Page.captureScreenshot", { format: "png", ...params })).data,
      "base64",
    );
  return {
    run,
    send,
    // A viewport screenshot, as take_screenshot with a filePath and no fullPage takes it.
    async shoot(name) {
      const path = join(shots, name);
      writeFileSync(path, await capture());
      return path;
    },
    paintedRgbAt: async (x, y) =>
      firstPixel(await capture({ clip: { x, y, width: 1, height: 1, scale: 1 } })),
    async close() {
      close();
      await within(fetch(`${origin}/json/close/${target.id}`), "answer to /json/close");
    },
  };
}

async function page(html, viewport) {
  const p = await tab(`data:text/html,${encodeURIComponent(html)}`, viewport);
  const measure = (argsExpression, run = p.run) => run(`(\n${MEASURE}\n)(...${argsExpression})`);
  return { ...p, measure };
}

// draw.html in a tab of its own, emulated to the measured viewport.
async function drawTab(viewport) {
  const d = await tab(DRAW, viewport);
  return {
    ...d,
    annotate: (shot, measured, ...marks) =>
      d.run(`annotate(${[shot, measured, ...marks].map((a) => JSON.stringify(a)).join(", ")})`),
    marks: () =>
      d.run(`[...document.querySelectorAll(".tag")].map((tag, i) => {
        const rect = (e) => {
          const { left, top, right, bottom } = e.getBoundingClientRect();
          return { left, top, right, bottom };
        };
        const outline = document.querySelectorAll(".outline")[i];
        const { borderTopWidth, boxShadow } = getComputedStyle(outline);
        return {
          text: tag.textContent,
          outline: {
            ...rect(outline),
            border: parseFloat(borderTopWidth),
            glow: parseFloat(boxShadow.match(/(\\S+)px$/)[1]),
          },
          tag: rect(tag),
        };
      })`),
  };
}

// A PNG's first pixel: the bytes after its first scanline's filter byte, which no filter changes.
function firstPixel(png) {
  const idat = [];
  for (let at = 8; at < png.length; ) {
    const length = png.readUInt32BE(at);
    if (png.toString("latin1", at + 4, at + 8) === "IDAT") {
      idat.push(png.subarray(at + 8, at + 8 + length));
    }
    at += 12 + length;
  }
  return [...inflateSync(Buffer.concat(idat)).subarray(1, 4)];
}

const pngSize = (path) => {
  const png = readFileSync(path);
  return { width: png.readUInt32BE(16), height: png.readUInt32BE(20) };
};

const overlap = (a, b) =>
  a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;

const contains = (outer, inner) =>
  inner.left >= outer.left &&
  inner.top >= outer.top &&
  inner.right <= outer.right &&
  inner.bottom <= outer.bottom;

const grow = ({ left, top, right, bottom }, by) => ({
  left: left - by,
  top: top - by,
  right: right + by,
  bottom: bottom + by,
});

const crossesBorder = (tag, outline) =>
  overlap(tag, grow(outline, outline.glow)) && !contains(grow(outline, -outline.border), tag);

// Every tag is on the screenshot, and covers no other tag and no outline's border or glow.
async function assertReadable(d) {
  const marks = await d.marks();
  const shot = { left: 0, top: 0, right: VIEWPORT.width, bottom: VIEWPORT.height };
  for (const { text, tag } of marks) {
    assert.ok(contains(shot, tag), `${text} off the screenshot: ${JSON.stringify(tag)}`);
    for (const other of marks) {
      const where = `${text} covers ${other.text}`;
      assert.ok(!crossesBorder(tag, other.outline), `${where}'s outline: ${JSON.stringify(tag)}`);
      if (other.tag !== tag)
        assert.ok(!overlap(tag, other.tag), `${where}: ${JSON.stringify(tag)}`);
    }
  }
  return marks;
}

async function annotateBlank(t, rects, ...marks) {
  const d = await drawTab();
  t.after(d.close);
  const measured = { viewport: { ...VIEWPORT, dpr: 1 }, rects };
  return { d, drawn: d.annotate(blank, measured, ...marks) };
}

test("measuring reads the page and leaves it as it was", async (t) => {
  const p = await page(`<style>body > button:last-child { margin-top: 120px }</style>
    <button id=b>Target</button>`);
  t.after(p.close);
  const state = `({ html: document.documentElement.outerHTML, globals: Object.keys(window),
    top: b.getBoundingClientRect().top })`;
  const before = await p.run(state);
  const { rects } = await p.measure("[b]");
  assert.deepEqual(await p.run(state), before);
  assert.equal(rects[0].y, before.top);
});

test("what an element shows is what the browser's clipping shows", async (t) => {
  const p = await page(`<div id=box style="margin:50px;height:60px;overflow:auto">
      <div style="height:40px"></div><button id=half style="height:40px">Half</button>
      <div style="height:200px"></div></div>
    <div style="overflow:hidden;height:10px;transform:translateZ(0)">
      <dialog id=d><button id=inside>In the modal</button></dialog></div>`);
  t.after(p.close);
  await p.run(`d.showModal()`);
  const { viewport, rects } = await p.measure("[half, inside]");
  assert.deepEqual(viewport, { ...VIEWPORT, dpr: 1 });
  const box = await p.run(`box.getBoundingClientRect().toJSON()`);
  assert.equal(rects[0].y + rects[0].height, box.bottom, "the half button's part in its box");
  assert.equal(rects[0].height, 20);
  const inside = await p.run(`inside.getBoundingClientRect().toJSON()`);
  assert.deepEqual(rects[1], {
    x: inside.x,
    y: inside.y,
    width: inside.width,
    height: inside.height,
  });
});

test("an element that doesn't show is refused", async (t) => {
  const p = await page(`<div style="height:60px;overflow:auto"><div style="height:200px"></div>
      <button id=away>Away</button></div>
    <button id=clear style="opacity:0">Clear</button>
    <div style="visibility:hidden"><button id=hidden>Hidden</button></div>`);
  t.after(p.close);
  await assert.rejects(p.measure("[away]"), /element 1 \(<button>\) doesn't show: .*scroll it/);
  await assert.rejects(p.measure("[away, clear]"), /element 2 \(<button>\) isn't painted/);
  await assert.rejects(p.measure("[hidden]"), /element 1 \(<button>\) isn't painted/);
});

test("an element inside a frame is refused", async (t) => {
  const p = await page(`<iframe srcdoc="<button id=b>In the frame</button>"></iframe>`);
  t.after(p.close);
  const inFrame = (expression) => p.run(`frames[0].eval(${JSON.stringify(expression)})`);
  await assert.rejects(p.measure("[b]", inFrame), /inside a frame/);
});

test("a pinch-zoomed page is refused", async (t) => {
  const p = await page(`<button id=b>B</button>`);
  t.after(p.close);
  await p.send("Emulation.setPageScaleFactor", { pageScaleFactor: 2 });
  await assert.rejects(p.measure("[b]"), /pinch-zoomed .*reset its zoom/);
});

test("a page that draws no frame fails the measuring", async (t) => {
  const p = await page(`<button id=a>A</button>
    <script>IntersectionObserver = class { observe() {} disconnect() {} };</script>`);
  t.after(p.close);
  await assert.rejects(p.measure("[a]"), /drew no frame in 5000 ms/);
});

for (const dpr of [1, 2, 1.1]) {
  test(`the marked screenshot is the screenshot, with outlines on what was measured, at ${dpr}x`, async (t) => {
    const p = await page(
      `<body style="margin:0;background:rgb(0 128 255)">
        <button id=b style="position:fixed;left:200px;top:200px;width:100px;height:40px">B</button>`,
      { ...VIEWPORT, dpr },
    );
    t.after(p.close);
    const measured = await p.measure("[b]");
    const raw = await p.shoot(`raw-${dpr}.png`);
    const away = await p.paintedRgbAt(600, 500);
    const d = await drawTab({ ...VIEWPORT, dpr });
    t.after(d.close);
    assert.deepEqual(await d.annotate(raw, measured, ["New: B"]), ["1. New: B"]);
    const [{ outline, tag }] = await assertReadable(d);
    assert.deepEqual(
      [outline.left, outline.top, outline.right, outline.bottom],
      [194, 194, 306, 246],
    );
    assert.ok(tag.bottom <= outline.top - outline.glow, "the tag goes above its outline");
    const marked = await d.shoot(`marked-${dpr}.png`);
    assert.deepEqual(pngSize(marked), pngSize(raw));
    assert.deepEqual(await d.paintedRgbAt(600, 500), away);
    const [red, green] = await d.paintedRgbAt(194.5, 220);
    assert.ok(red > 100 && green < 100, `the outline's border is red: ${[red, green]}`);
  });
}

test("a tag with no room above its outline goes below it, and with none below, inside its top", async (t) => {
  const { d, drawn } = await annotateBlank(
    t,
    [
      { x: 100, y: 0, width: 50, height: 20 },
      { x: 400, y: 0, width: 200, height: 600 },
    ],
    ["Top"],
    ["Panel"],
  );
  assert.deepEqual(await drawn, ["1. Top", "2. Panel"]);
  const [top, panel] = await assertReadable(d);
  assert.ok(top.tag.top >= top.outline.bottom, "the tag goes below");
  assert.ok(contains(panel.outline, panel.tag), "the tag goes inside");
});

test("tags take the spots that fit them all, around and inside each other's outlines", async (t) => {
  const { d, drawn } = await annotateBlank(
    t,
    [
      { x: 100, y: 125, width: 30, height: 20 },
      { x: 100, y: 150, width: 30, height: 20 },
      { x: 300, y: 100, width: 300, height: 120 },
      { x: 340, y: 140, width: 60, height: 20 },
      { x: 770, y: 300, width: 30, height: 20 },
    ],
    ["Upper field"],
    ["Lower field"],
    ["Panel"],
    ["Child"],
    ["At the right edge"],
  );
  await drawn;
  await assertReadable(d);
});

test("tags that can't all fit name only the marks that compete for their spots, and draw nothing", async (t) => {
  const apart = Array.from({ length: 18 }, (_, i) => ({
    x: 460 + 110 * (i % 3),
    y: 30 + 80 * Math.floor(i / 3),
    width: 20,
    height: 20,
  }));
  const wide = "a label too wide for its row";
  const started = Date.now();
  const { d, drawn } = await annotateBlank(
    t,
    [
      ...apart,
      { x: 100, y: 300, width: 20, height: 20 },
      { x: 130, y: 300, width: 20, height: 20 },
      { x: 160, y: 300, width: 20, height: 20 },
    ],
    ...apart.map((_, i) => [`Apart ${i}`]),
    [`A: ${wide}`],
    [`B: ${wide}`],
    [`C: ${wide}`],
  );
  await assert.rejects(drawn, (error) => {
    assert.match(error.message, /"A: .*", "B: .*", "C: .*" don't all fit/);
    assert.doesNotMatch(error.message, /Apart/);
    return true;
  });
  assert.ok(Date.now() - started < 2000, `it took ${Date.now() - started} ms to fail`);
  assert.deepEqual(await d.marks(), []);
});

test("an element filling the screenshot gets its outline on the screenshot's edges", async (t) => {
  const { d, drawn } = await annotateBlank(t, [{ x: 0, y: 0, width: 800, height: 600 }], ["All"]);
  await drawn;
  const [{ outline }] = await assertReadable(d);
  assert.deepEqual(
    [outline.left, outline.top, outline.right, outline.bottom],
    [0, 0, VIEWPORT.width, VIEWPORT.height],
  );
  for (const [x, y] of [
    [0, 300],
    [799, 300],
    [400, 0],
    [400, 599],
  ]) {
    const [red, green] = await d.paintedRgbAt(x, y);
    assert.ok(red > green + 50, `the border shows at (${x}, ${y}): ${[red, green]}`);
  }
});

test("a tag that fits nowhere, or is wider than the screenshot, says so", async (t) => {
  const crowded = await annotateBlank(
    t,
    [
      { x: 10, y: 550, width: 30, height: 20 },
      { x: 10, y: 575, width: 30, height: 20 },
    ],
    ["Upper"],
    ["Lower"],
  );
  await assert.rejects(crowded.drawn, /"Lower": no spot/);
  const wide = await annotateBlank(
    t,
    [{ x: 100, y: 100, width: 30, height: 20 }],
    ["wide ".repeat(40)],
  );
  await assert.rejects(wide.drawn, /wider than the screenshot/);
});

test("tags number on from the highest number, and a number set twice is refused", async (t) => {
  const rects = [
    { x: 100, y: 100, width: 30, height: 20 },
    { x: 300, y: 100, width: 30, height: 20 },
    { x: 500, y: 100, width: 30, height: 20 },
  ];
  const numbered = await annotateBlank(t, rects, ["x", 2], ["y"], ["z", 1]);
  assert.deepEqual(await numbered.drawn, ["2. x", "3. y", "1. z"]);
  const twice = await annotateBlank(t, rects, ["x", 3], ["y"], ["z", 3]);
  await assert.rejects(twice.drawn, /"z": number 3 is taken by an earlier mark/);
});

test("a screenshot that isn't of the measured viewport is refused", async (t) => {
  const measured = (viewport, rects = [{ x: 100, y: 100, width: 30, height: 20 }]) => ({
    viewport: { ...VIEWPORT, dpr: 1, ...viewport },
    rects,
  });
  const d = await drawTab();
  t.after(d.close);
  await assert.rejects(
    d.annotate(blank, measured({ dpr: 2 }), ["x"]),
    /viewport is 800x600x1, not the measured page's; emulate 800x600x2/,
  );
  await assert.rejects(
    d.annotate(blank, measured(), ["x"], ["y"]),
    /1 rects were measured, but 2 marks given/,
  );
  await assert.rejects(
    d.annotate(join(shots, "missing.png"), measured(), ["x"]),
    /can't load the screenshot/,
  );
  const p = await page(`<div style="height:1000px">`);
  t.after(p.close);
  const { data } = await p.send("Page.captureScreenshot", {
    format: "png",
    captureBeyondViewport: true,
    clip: { x: 0, y: 0, width: 800, height: 1000, scale: 1 },
  });
  const full = join(shots, "full page.png");
  writeFileSync(full, Buffer.from(data, "base64"));
  await assert.rejects(
    d.annotate(full, measured(), ["x"]),
    /the screenshot is 800x1000 px, not the measured viewport's 800x600/,
  );
  const odd = await drawTab({ width: 801, height: 600, dpr: 1.25 });
  t.after(odd.close);
  await assert.rejects(
    odd.annotate(blank, measured({ width: 801, dpr: 1.25 }), ["x"]),
    /isn't whole pixels/,
  );
});

test("a screenshot shot again to the same path is drawn as it is now", async (t) => {
  const d = await drawTab();
  t.after(d.close);
  const rects = [{ x: 100, y: 100, width: 30, height: 20 }];
  for (const background of ["rgb(0, 0, 255)", "rgb(0, 255, 0)"]) {
    const p = await page(`<body style="background:${background}">`);
    const raw = await p.shoot("same.raw.png");
    const away = await p.paintedRgbAt(600, 500);
    await p.close();
    await d.annotate(raw, { viewport: { ...VIEWPORT, dpr: 1 }, rects }, ["x"]);
    assert.deepEqual(await d.paintedRgbAt(600, 500), away, `drawn on the ${background} shot`);
  }
});

test("a call that fails leaves the tab empty, whatever it failed on", async (t) => {
  const d = await drawTab();
  t.after(d.close);
  const measured = {
    viewport: { ...VIEWPORT, dpr: 1 },
    rects: [{ x: 100, y: 100, width: 30, height: 20 }],
  };
  for (const failing of [
    () => d.annotate(blank, measured, ["x", 0]),
    () => d.annotate(join(shots, "missing.png"), measured, ["x"]),
    () => d.annotate(blank, measured, ["wide ".repeat(40)]),
  ]) {
    await d.annotate(blank, measured, ["x"]);
    await assert.rejects(failing());
    assert.equal(await d.run(`document.body.childElementCount`), 0);
  }
});
