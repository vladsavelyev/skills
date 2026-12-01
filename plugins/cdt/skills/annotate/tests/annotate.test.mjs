import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, test } from "node:test";
import { inflateSync } from "node:zlib";

const FUNCTION = readFileSync(new URL("../annotate.js", import.meta.url), "utf8")
  .trimEnd()
  .replace(/;$/, "");
const CHROME = process.env.CHROME ?? "google-chrome";
const VIEWPORT = { width: 800, height: 600 };
const layerIn = (realm = "window") => `${realm}[Symbol.for("cdt annotate layer")]`;
const DEADLINE_MS = 10_000;

function within(promise, what) {
  let timer;
  const late = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`no ${what} after ${DEADLINE_MS} ms`)), DEADLINE_MS);
  });
  return Promise.race([promise, late]).finally(() => clearTimeout(timer));
}

let browser;
before(async () => {
  browser = await launchChrome();
});
after(() => browser?.close());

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

async function page(html) {
  const origin = `http://${new URL(browser.url).host}`;
  const target = await within(
    fetch(`${origin}/json/new`, { method: "PUT" }).then((response) => response.json()),
    "new tab from /json/new",
  );
  const { send, next, close } = await connect(target.webSocketDebuggerUrl);

  async function run(expression, contextId) {
    const { result, exceptionDetails } = await send("Runtime.evaluate", {
      expression,
      contextId,
      returnByValue: true,
      awaitPromise: true,
    });
    if (exceptionDetails) {
      throw new Error(exceptionDetails.exception?.description ?? exceptionDetails.text);
    }
    return result.value;
  }

  const metrics = { ...VIEWPORT, deviceScaleFactor: 1, mobile: false };
  await send("Emulation.setDeviceMetricsOverride", metrics);
  await send("Page.enable");
  const loaded = next("Page.loadEventFired");
  await send("Page.navigate", { url: `data:text/html,${encodeURIComponent(html)}` });
  await loaded;

  return {
    run,
    load: (realm) => inRealm(run, realm).load(),
    marks: (realm) => inRealm(run, realm).marks(),
    // The page's script can't reach a cross-origin frame, but the MCP can, by a uid in it.
    async crossOriginFrame() {
      const { frameTree } = await send("Page.getFrameTree");
      const { executionContextId } = await send("Page.createIsolatedWorld", {
        frameId: frameTree.childFrames[0].frame.id,
      });
      const evaluate = (expression) => run(expression, executionContextId);
      return { run: evaluate, ...inRealm(evaluate) };
    },
    async paintedRgbAt(x, y) {
      const clip = { x, y, width: 1, height: 1, scale: 1 };
      const { data } = await send("Page.captureScreenshot", { format: "png", clip });
      return firstPixel(Buffer.from(data, "base64"));
    },
    async close() {
      close();
      await within(fetch(`${origin}/json/close/${target.id}`), "answer to /json/close");
    },
  };
}

// `realm` is the page's window, or a same-origin frame's, where the MCP runs a function whose
// `args` hold an element of that frame.
function inRealm(run, realm = "window") {
  return {
    // Calls annotate.js as evaluate_script calls a `function`.
    load: () => run(`${realm}.eval(${JSON.stringify(`(\n${FUNCTION}\n)()`)})`),
    marks: () =>
      run(`[...(${layerIn(realm)}?.shadowRoot.children ?? [])].map((mark) => {
        const rect = (e) => {
          const { left, top, right, bottom } = e.getBoundingClientRect();
          return { left, top, right, bottom };
        };
        const painted = (length) => parseFloat(length) * outline.currentCSSZoom;
        const outline = mark.querySelector(".outline");
        const { borderTopWidth, boxShadow } = getComputedStyle(outline);
        const tag = mark.querySelector(".tag");
        return {
          number: Number(mark.dataset.number),
          text: tag.textContent,
          outline: {
            ...rect(outline),
            border: painted(borderTopWidth),
            glow: painted(boxShadow.match(/(\\S+)px$/)[1]),
          },
          tag: rect(tag),
        };
      })`),
  };
}

// A PNG's first pixel: the bytes after its first scanline's filter byte, which no filter changes.
function firstPixel(png) {
  const idat = [];
  for (let at = 8; at < png.length;) {
    const length = png.readUInt32BE(at);
    if (png.toString("latin1", at + 4, at + 8) === "IDAT") {
      idat.push(png.subarray(at + 8, at + 8 + length));
    }
    at += 12 + length;
  }
  return [...inflateSync(Buffer.concat(idat)).subarray(1, 4)];
}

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

// Each outline sits 6px outside its element's box, as both read now.
function assertAround(marks, boxes) {
  assert.equal(marks.length, boxes.length);
  marks.forEach(({ text, outline }, i) => {
    const padded = grow(boxes[i], 6);
    for (const side of Object.keys(padded)) {
      const where = `${text}'s outline ${side} is ${outline[side]}, not ${padded[side]}`;
      assert.ok(Math.abs(outline[side] - padded[side]) < 0.5, where);
    }
  });
}

const boxOf = (element) => `${element}.getBoundingClientRect().toJSON()`;

async function assertReadable(p) {
  const marks = await p.marks();
  const { clientWidth, clientHeight } = await p.run(
    `(({ clientWidth, clientHeight }) => ({ clientWidth, clientHeight }))(document.scrollingElement)`,
  );
  for (const { text, tag } of marks) {
    const onScreen =
      tag.left >= 0 && tag.top >= 0 && tag.right <= clientWidth && tag.bottom <= clientHeight;
    assert.ok(onScreen, `${text} off-screen: ${JSON.stringify(tag)}`);
    for (const other of marks) {
      const where = `${text} covers ${other.text}`;
      assert.ok(!crossesBorder(tag, other.outline), `${where}'s outline: ${JSON.stringify(tag)}`);
      if (other.tag !== tag)
        assert.ok(!overlap(tag, other.tag), `${where}: ${JSON.stringify(tag)}`);
    }
  }
}

test("a tag with no room above or below its outline goes inside its top", async (t) => {
  const p = await page(`<div id=p style="position:fixed;top:0;bottom:0;left:100px;width:200px">`);
  t.after(p.close);
  await p.load();
  assert.deepEqual(await p.run(`cdtAnnotate([p, "Panel"])`), ["1. Panel"]);
  await assertReadable(p);
});

test("a tag that fits nowhere throws, and draws nothing", async (t) => {
  const p = await page(`<style>button{position:fixed;left:10px;height:20px;margin:0}</style>
    <button id=a style="top:550px">A</button><button id=b style="top:575px">B</button>`);
  t.after(p.close);
  await p.load();
  await assert.rejects(p.run(`cdtAnnotate([a, "Upper"], [b, "Lower"])`), /"Lower": .*tag/);
  assert.deepEqual(await p.marks(), []);
});

test("a call that throws on a later mark draws none of its marks", async (t) => {
  const p = await page(`<button id=a>First</button><div style="height:2000px"></div>
    <button id=b>Second</button>`);
  t.after(p.close);
  await p.load();
  await assert.rejects(
    p.run(`cdtAnnotate([a, "First"], [b, "Second"])`),
    /"Second": .*out of view/,
  );
  assert.deepEqual(await p.marks(), []);
  assert.deepEqual(await p.run(`cdtAnnotate([a, "First"])`), ["1. First"]);
});

test("a call that fails placing its tags leaves the marks of earlier calls", async (t) => {
  const p = await page(`<style>button{position:fixed;left:10px;height:20px;margin:0}</style>
    <button id=e style="top:100px">Earlier</button>
    <button id=a style="top:550px">A</button><button id=b style="top:575px">B</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([e, "Earlier"])`);
  await assert.rejects(p.run(`cdtAnnotate([a, "Upper"], [b, "Lower"])`), /"Lower": .*tag/);
  assert.equal(await p.run(`${layerIn()}.isConnected`), true);
  assert.deepEqual(
    (await p.marks()).map((m) => m.text),
    ["1. Earlier"],
  );
});

test("a tag avoids earlier tags as well as outlines", async (t) => {
  const p = await page(
    `<div style="margin-top:100px"><button id=a>A</button><button id=b>B</button>`,
  );
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "A long label that runs past its button"], [b, "Second"])`);
  await assertReadable(p);
});

test("loading the script again keeps the drawn marks in the session", async (t) => {
  const p = await page(`<button id=a style="margin:100px">A</button><button id=b>B</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "x"])`);
  await p.load();
  assert.deepEqual(await p.run(`cdtAnnotate([b, "y"])`), ["2. y"]);
  await p.run(`cdtAnnotate.clear()`);
  assert.equal(await p.run(`${layerIn()}?.isConnected ?? "none"`), "none");
});

test("marks drawn after the app opens a modal go above it", async (t) => {
  const p = await page(`<button id=out>Out</button>
    <dialog id=d style="inset:0;margin:0;width:100vw;height:100vh;max-width:none;max-height:none;
      border:0;padding:0;background:blue"><button id=inside style="margin:100px">In</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([out, "Before modal"])`);
  await p.run(`d.showModal()`);
  await p.run(`cdtAnnotate([inside, "Inside modal"])`);
  const { left, top, bottom } = (await p.marks()).at(-1).tag;
  const [red, , blue] = await p.paintedRgbAt(left + 1, (top + bottom) / 2);
  assert.ok(red > 50 && blue < 200, `the tag's pixel is the dialog's blue: ${[red, blue]}`);
});

test("the app's CSS doesn't reach the marks", async (t) => {
  const p =
    await page(`<style>[popover]{opacity:0;transform:scale(0)}div{display:none !important}</style>
    <button id=a style="margin:100px">A</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "x"])`);
  const visible = await p.run(`[...${layerIn()}.shadowRoot.querySelectorAll(".outline, .tag")]
    .map((e) => e.checkVisibility({ opacityProperty: true, visibilityProperty: true })
      && e.getBoundingClientRect().width > 0)`);
  assert.deepEqual(visible, [true, true]);
});

test("a tag takes the font of the element it marks", async (t) => {
  const p = await page(`<main style="font-family:monospace">
    <button id=a style="font:inherit;margin:100px">A</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "x"])`);
  const font = await p.run(
    `getComputedStyle(${layerIn()}.shadowRoot.querySelector(".tag")).fontFamily`,
  );
  assert.equal(font, "monospace");
});

test("a tag on an icon takes the font of the text around it", async (t) => {
  const p = await page(`<main style="font-family:Georgia;margin:100px">
    <span id=i style="font-family:'Material Icons'">delete</span></main>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([i, "Removed"])`);
  const tag = `${layerIn()}.shadowRoot.querySelector(".tag")`;
  assert.equal(await p.run(`getComputedStyle(${tag}).fontFamily`), "Georgia");
});

test("an element inside an iframe is marked in its frame", async (t) => {
  const p = await page(`<iframe style="margin:100px" srcdoc="<button>Frame target</button>">`);
  t.after(p.close);
  const frame = "frames[0]";
  await p.load(frame);
  assert.deepEqual(
    await p.run(
      `${frame}.cdtAnnotate([${frame}.document.querySelector("button"), "Inside frame"])`,
    ),
    ["1. Inside frame"],
  );
  assert.equal(await p.run(`${layerIn(frame)}.ownerDocument === ${frame}.document`), true);
});

test("the page's own popovers, open or closed, are left alone", async (t) => {
  const p = await page(`<div id=shown popover=manual>Shown</div><div id=hidden popover>Hidden</div>
    <button id=a style="margin:100px">A</button>`);
  t.after(p.close);
  await p.run(`shown.showPopover()`);
  await p.load();
  const state = `[shown, hidden].map((e) => [e.isConnected, e.matches(":popover-open")])`;
  assert.deepEqual(await p.run(`cdtAnnotate([a, "x"])`), ["1. x"]);
  assert.deepEqual(await p.run(state), [
    [true, true],
    [true, false],
  ]);
  await p.run(`cdtAnnotate.clear()`);
  assert.deepEqual(await p.run(state), [
    [true, true],
    [true, false],
  ]);
});

test("the page's ::backdrop rule doesn't shade the screenshot", async (t) => {
  const p = await page(`<style>::backdrop{background:rgb(0 0 0 / 0.6)}</style>
    <button id=a style="margin:100px">A</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "x"])`);
  assert.deepEqual(await p.paintedRgbAt(5, 5), [255, 255, 255]);
});

test("tags read left to right on a right-to-left page", async (t) => {
  const p = await page(`<html dir=rtl><button id=a style="margin:100px">A</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "New: label"])`);
  const tag = `${layerIn()}.shadowRoot.querySelector(".tag")`;
  assert.equal(await p.run(`getComputedStyle(${tag}).direction`), "ltr");
});

test("the outline sits on its element on a zoomed page", async (t) => {
  const p = await page(`<body style="zoom:1.25">
    <button id=a style="position:fixed;left:100px;top:100px;width:40px;height:20px">A</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "x"])`);
  assertAround(await p.marks(), [await p.run(boxOf("a"))]);
});

test("an element scrolled out of its container's view is refused", async (t) => {
  const p = await page(`<div style="height:60px;overflow:auto;margin-top:100px">
    <div style="height:200px"></div><button id=b>Below the fold</button></div><p>After the panel`);
  t.after(p.close);
  await p.load();
  await assert.rejects(p.run(`cdtAnnotate([b, "Not visible"])`), /"Not visible": .*out of view/);
  assert.deepEqual(await p.marks(), []);
});

test("a positioned element shows past the clipping ancestors below its containing block", async (t) => {
  const p = await page(`<div style="position:relative">
    <div style="overflow:hidden;height:10px">
      <button id=f style="position:fixed;top:200px;left:100px">Fixed</button>
      <button id=a style="position:absolute;top:300px;left:100px">Absolute</button>
    </div></div>`);
  t.after(p.close);
  await p.load();
  assert.deepEqual(await p.run(`cdtAnnotate([f, "Fixed"], [a, "Absolute"])`), [
    "1. Fixed",
    "2. Absolute",
  ]);
});

test("a tag in a frame stays on the part of the frame the page shows", async (t) => {
  const p = await page(`<iframe style="position:fixed;top:-48px;left:100px;border:0;width:300px"
    srcdoc="<body style='margin:0'><button style='margin-top:50px'>Frame target</button>">`);
  t.after(p.close);
  const frame = "frames[0]";
  await p.load(frame);
  await p.run(`${frame}.cdtAnnotate([${frame}.document.querySelector("button"), "Frame target"])`);
  const [{ tag }] = await p.marks(frame);
  const frameTop = await p.run(`document.querySelector("iframe").getBoundingClientRect().top`);
  assert.ok(frameTop + tag.top >= 0, `the tag's top is at ${frameTop + tag.top} on the page`);
});

test("a tag stays clear of the page's scrollbar", async (t) => {
  const p = await page(`<!doctype html><div style="height:2000px"></div>
    <button id=a style="position:fixed;right:0;top:100px;margin:0">A</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "By the scrollbar"])`);
  await assertReadable(p);
});

test("a tag clamped to the right edge ends on it, though its width isn't whole", async (t) => {
  const p = await page(`<button id=a style="position:fixed;right:0;top:100px;margin:0">A</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "ABCD"])`);
  await assertReadable(p);
});

test("a later mark's outline doesn't cross an earlier mark's tag", async (t) => {
  const p = await page(`<style>button{position:fixed;left:100px;width:30px;height:20px;margin:0}
    </style><button id=b style="top:125px">B</button><button id=a style="top:150px">A</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "Lower field"], [b, "Upper field"])`);
  await assertReadable(p);
});

test("tags take the spots that fit them all, in either order", async (t) => {
  const p = await page(`<style>#b,#a{position:fixed;left:100px;margin:0}</style>
    <button id=b style="top:10px;height:20px">Header</button>
    <div id=a style="top:66px;bottom:0;width:200px;background:#eee"></div>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "Panel"], [b, "Header"])`);
  await assertReadable(p);
  await p.run(`cdtAnnotate.clear()`);
  await p.run(`cdtAnnotate([b, "Header"], [a, "Panel"])`);
  await assertReadable(p);
});

test("a mark inside a marked element gets its tag inside the outer outline", async (t) => {
  const p = await page(`<div id=panel style="margin:100px;padding:40px;width:300px;background:#eee">
    <button id=child>Child</button></div>`);
  t.after(p.close);
  await p.load();
  assert.deepEqual(await p.run(`cdtAnnotate([panel, "Panel"], [child, "Child"])`), [
    "1. Panel",
    "2. Child",
  ]);
  await assertReadable(p);
});

test("an outline that would cross a tag drawn earlier is refused", async (t) => {
  const p = await page(`<style>button{position:fixed;height:20px;margin:0}</style>
    <button id=a style="top:100px;left:100px">A</button>
    <button id=b style="top:70px;left:120px">B</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "First"])`);
  await assert.rejects(p.run(`cdtAnnotate([b, "Second"])`), /"Second": .*cross tag 1/);
  assert.deepEqual(
    (await p.marks()).map((m) => m.text),
    ["1. First"],
  );
});

test("a label wider than the screen says so", async (t) => {
  const p = await page(`<button id=a style="margin:100px">A</button>`);
  t.after(p.close);
  await p.load();
  await assert.rejects(p.run(`cdtAnnotate([a, "wide ".repeat(40)])`), /wider than the screen/);
});

test("a number already drawn, or set twice in one call, is refused", async (t) => {
  const p = await page(`<div style="margin:100px"><button id=a>A</button> <button id=b>B</button>
    <p><button id=c>C</button></div>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "x"], [b, "y"])`);
  await assert.rejects(p.run(`cdtAnnotate([c, "z", 2])`), /"z": number 2 is already drawn/);
  await p.run(`cdtAnnotate.clear()`);
  await assert.rejects(
    p.run(`cdtAnnotate([a, "x", 3], [b, "y", 3])`),
    /"y": number 3 is taken by an earlier mark in this call/,
  );
  assert.deepEqual(await p.marks(), []);
});

test("the layer going into the page doesn't move what it measured", async (t) => {
  const p = await page(`<style>body > button:last-child { margin-top: 120px }</style>
    <button id=b>Target</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([b, "Target"])`);
  assertAround(await p.marks(), [await p.run(boxOf("b"))]);
});

test("a modal dialog shows past the clipping ancestors around it", async (t) => {
  const p = await page(`<div style="overflow:hidden;transform:translateZ(0);height:10px">
    <dialog id=d><button id=b>Dialog button</button></dialog></div>`);
  t.after(p.close);
  await p.run(`d.showModal()`);
  await p.load();
  assert.deepEqual(await p.run(`cdtAnnotate([b, "Dialog button"])`), ["1. Dialog button"]);
  assertAround(await p.marks(), [await p.run(boxOf("b"))]);
});

test("a box overflow doesn't apply to doesn't clip", async (t) => {
  const p =
    await page(`<p style="margin:100px"><span style="overflow:hidden"><b id=a>Bold</b></span>
    <div style="display:contents;overflow:hidden"><button id=b style="margin:100px">B</button></div>`);
  t.after(p.close);
  await p.load();
  assert.deepEqual(await p.run(`cdtAnnotate([a, "Bold"], [b, "B"])`), ["1. Bold", "2. B"]);
});

test("a clip under a transform is where it's painted", async (t) => {
  const p = await page(`<div style="position:absolute;left:100px;top:100px;width:200px;height:40px;
    overflow:hidden;transform:scale(2);transform-origin:0 0">
    <button id=b style="margin:5px 0 0 120px">Scaled</button></div>`);
  t.after(p.close);
  await p.load();
  assert.deepEqual(await p.run(`cdtAnnotate([b, "Scaled"])`), ["1. Scaled"]);
  assertAround(await p.marks(), [await p.run(boxOf("b"))]);
});

test("a clip on a zoomed page is where it's painted", async (t) => {
  const p =
    await page(`<body style="zoom:0.5"><div style="height:300px;overflow:auto;margin-top:200px">
    <div style="height:400px"></div><button id=b>Below the fold</button></div>`);
  t.after(p.close);
  await p.load();
  await assert.rejects(p.run(`cdtAnnotate([b, "Hidden"])`), /"Hidden": .*out of view/);
  assert.deepEqual(await p.marks(), []);
});

test("a fixed element is clipped by an ancestor will-change makes its containing block", async (t) => {
  const p = await page(`<div style="will-change:transform;overflow:hidden;height:10px">
    <button id=b style="position:fixed;top:200px">Fixed</button></div>`);
  t.after(p.close);
  await p.load();
  await assert.rejects(p.run(`cdtAnnotate([b, "Fixed"])`), /"Fixed": .*out of view/);
  assert.deepEqual(await p.marks(), []);
});

test("in a cross-origin frame, only what the page shows is marked, and its tags stay there", async (t) => {
  const p = await page(`<iframe style="position:fixed;top:-100px;left:0;border:0;height:300px"
    src="data:text/html,<body style='margin:0'><button id=hid style='margin-top:45px'>Hidden</button>
    <br><button id=vis style='margin-top:100px'>Shown</button>">`);
  t.after(p.close);
  const f = await p.crossOriginFrame();
  await f.load();
  await assert.rejects(f.run(`cdtAnnotate([hid, "Hidden"])`), /"Hidden": .*out of view/);
  assert.deepEqual(await f.run(`cdtAnnotate([vis, "Shown"])`), ["1. Shown"]);
  const [{ tag }] = await f.marks();
  assert.ok(tag.top >= 100, `the tag's top is at ${tag.top - 100} on the page`);
});

test("an outline in a scaled frame sits on its element in the frame", async (t) => {
  const p = await page(`<iframe style="position:absolute;left:50px;top:-50px;border:0;
    transform:scale(2);transform-origin:0 0"
    srcdoc="<body style='margin:0'><button style='margin:30px'>Frame target</button>">`);
  t.after(p.close);
  const frame = "frames[0]";
  const button = `${frame}.document.querySelector("button")`;
  await p.load(frame);
  await p.run(`${frame}.cdtAnnotate([${button}, "Frame target"])`);
  assertAround(await p.marks(frame), [await p.run(boxOf(button))]);
});

test("a zoomed page's outlines keep their painted glow clear of tags", async (t) => {
  const p = await page(`<body style="zoom:2">
    <button id=a style="position:fixed;top:100px;left:100px;margin:0">Target</button>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "Target"])`);
  await assertReadable(p);
});

test("a tag on an icon in a shadow root takes the font of the text around its host", async (t) => {
  const p = await page(`<main style="font-family:Georgia;margin:100px"><span id=h></span></main>
    <script>h.attachShadow({ mode: "open" }).innerHTML =
      "<span style=\\"font-family:'Material Icons'\\">check</span>";</script>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([h.shadowRoot.firstElementChild, "Check"])`);
  const tag = `${layerIn()}.shadowRoot.querySelector(".tag")`;
  assert.equal(await p.run(`getComputedStyle(${tag}).fontFamily`), "Georgia");
});

test("an icon with no text font around it is refused", async (t) => {
  const p = await page(`<html style="font-family:'Material Icons'">
    <span id=i style="margin:100px;display:inline-block">delete</span>`);
  t.after(p.close);
  await p.load();
  await assert.rejects(p.run(`cdtAnnotate([i, "Removed"])`), /"Removed": no text font/);
  assert.deepEqual(await p.marks(), []);
});

test("an element that paints nothing is refused", async (t) => {
  const p = await page(`<button id=a style="margin:100px;opacity:0">Transparent</button>
    <div style="visibility:hidden"><button id=b style="margin:100px">Invisible</button></div>`);
  t.after(p.close);
  await p.load();
  await assert.rejects(p.run(`cdtAnnotate([a, "Transparent"])`), /"Transparent": .*isn't painted/);
  await assert.rejects(p.run(`cdtAnnotate([b, "Invisible"])`), /"Invisible": .*isn't painted/);
  assert.deepEqual(await p.marks(), []);
});

test("the page's own window.annotate is left alone", async (t) => {
  const p = await page(`<button id=a style="margin:100px">A</button>
    <script>window.annotate = () => "App callback";</script>`);
  t.after(p.close);
  await p.load();
  await p.run(`cdtAnnotate([a, "x"])`);
  await p.run(`cdtAnnotate.clear()`);
  assert.equal(await p.run(`annotate()`), "App callback");
});

test("tags that can't all fit name only the marks that compete for their spots", async (t) => {
  const apart = Array.from({ length: 18 }, (_, i) => {
    const [left, top] = [400 + 150 * (i % 3), 30 + 80 * Math.floor(i / 3)];
    return `<button class=apart style="left:${left}px;top:${top}px">${i}</button>`;
  });
  const p = await page(`<style>button{position:fixed;width:20px;height:20px;margin:0;padding:0}
    </style>${apart.join("")}<button id=a style="left:100px;top:300px"></button>
    <button id=b style="left:130px;top:300px"></button>
    <button id=c style="left:160px;top:300px"></button>`);
  t.after(p.close);
  await p.load();
  const marks = `[...document.querySelectorAll(".apart")].map((e, i) => [e, "Apart " + i])`;
  const wide = "a label too wide for its row";
  const started = Date.now();
  await assert.rejects(
    p.run(`cdtAnnotate(...${marks}, [a, "A: ${wide}"], [b, "B: ${wide}"], [c, "C: ${wide}"])`),
    (error) => {
      assert.match(error.message, /"A: .*", "B: .*", "C: .*" don't all fit/);
      assert.doesNotMatch(error.message, /Apart/);
      return true;
    },
  );
  assert.ok(Date.now() - started < 2000, `it took ${Date.now() - started} ms to fail`);
});

test("a page that draws no frame fails the call, and leaves no layer", async (t) => {
  const p = await page(`<button id=a style="margin:100px">A</button>
    <script>IntersectionObserver = class { observe() {} disconnect() {} };</script>`);
  t.after(p.close);
  await p.load();
  await assert.rejects(p.run(`cdtAnnotate([a, "x"])`), /drew no frame in 5000 ms/);
  assert.equal(await p.run(`${layerIn()}?.isConnected ?? "none"`), "none");
});
