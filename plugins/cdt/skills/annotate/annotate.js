// Marks what changed on a page before a PR screenshot: a red outline around each element, with a
// numbered tag beside it. Load it with cdt's evaluate_script, this file's text as `function`: it
// defines `annotate` and `annotate.clear` until the page navigates, in the frame of the element
// whose uid is in `args` (to mark elements inside an iframe), else in the page.
//
//   annotate([el, "New: the folder and form name"], [el2, "New: the plan items it answers"])
//   annotate([el, "Only the form code and field", 2])
//
// Tags number on from the highest number drawn so far, so calls can add marks one by one; a mark's
// third item sets its number instead, to keep a before's mark on the number of its after's. A call
// plans all its tags before it draws: each goes above its outline, below it or inside its top, on
// the part of the page the screenshot shows, covering no other tag and no outline's border (a tag
// may sit inside a larger outline). A call that can't place every mark throws and draws none. The
// marks live in a manual popover, which puts them in the top layer, above the page's own modal
// dialogs and popovers, and in its shadow root, whose own stylesheet keeps the page's CSS off them.
// They are drawn where each element shows in the viewport now, so scroll first and take a viewport
// screenshot, not a full-page one.
() => {
  const LAYER = Symbol.for("cdt annotate layer");
  const OUTLINE_PADDING = 6;
  const OUTLINE_BORDER = 2;
  const OUTLINE_GLOW = 3;
  const TAG_GAP = 4;
  const ICON_FONT = /icon|symbol|awesome|glyph|codicon|mdl2/i;
  const STYLE = `
    :host {
      all: initial !important;
      display: block !important;
      position: fixed !important;
      inset: 0 !important;
      pointer-events: none !important;
      direction: ltr !important;
      unicode-bidi: isolate !important;
    }
    :host::backdrop {
      display: none !important;
    }
    .mark {
      display: contents;
    }
    .pending {
      visibility: hidden;
    }
    .outline {
      position: absolute;
      box-sizing: border-box;
      border: ${OUTLINE_BORDER}px solid rgb(220 38 38 / 0.6);
      border-radius: 8px;
      box-shadow: 0 0 0 ${OUTLINE_GLOW}px rgb(220 38 38 / 0.1);
    }
    .tag {
      position: absolute;
      background: rgb(220 38 38 / 0.5);
      color: white;
      -webkit-text-stroke: 2px black;
      paint-order: stroke fill;
      letter-spacing: 0.02em;
      font-weight: 600;
      font-size: 13px;
      line-height: 1.2;
      padding: 0 4px;
      border-radius: 3px;
      white-space: nowrap;
    }
  `;

  function check(mark) {
    if (!Array.isArray(mark)) throw new TypeError("annotate([element, label, number?], ...)");
    const [element, label, number] = mark;
    if (!(element instanceof Element)) throw new TypeError(`not an element: ${element}`);
    if (typeof label !== "string" || !label.trim()) throw new TypeError("each mark needs a label");
    if (number !== undefined && !(Number.isInteger(number) && number > 0)) {
      throw new TypeError(`"${label}": the number must be a positive integer, not ${number}`);
    }
    const box = element.getBoundingClientRect();
    if (!box.width || !box.height) throw new Error(`"${label}": the element has no size`);
    const shown = intersect(box, clipRegion(element));
    if (!shown.width || !shown.height) {
      throw new Error(
        `"${label}": the element is out of view, off the screen or scrolled away inside its ` +
          "container; scroll it into view first",
      );
    }
    return { element, label, number, outline: inflate(shown, OUTLINE_PADDING) };
  }

  function intersect(a, b) {
    const left = Math.max(a.left, b.left);
    const top = Math.max(a.top, b.top);
    const right = Math.min(a.right, b.right);
    const bottom = Math.min(a.bottom, b.bottom);
    return new DOMRect(left, top, Math.max(0, right - left), Math.max(0, bottom - top));
  }

  const inflate = (rect, by) =>
    new DOMRect(rect.x - by, rect.y - by, rect.width + 2 * by, rect.height + 2 * by);

  const contains = (outer, inner) =>
    inner.left >= outer.left &&
    inner.top >= outer.top &&
    inner.right <= outer.right &&
    inner.bottom <= outer.bottom;

  const styleOf = (element) => element.ownerDocument.defaultView.getComputedStyle(element);

  // The part of a window's viewport, scrollbars aside, that the page's viewport shows, in that
  // window's coordinates: a same-origin frame's is cut to what shows of its frame element.
  function shownRegion(win) {
    const viewport = new DOMRect(0, 0, win.visualViewport.width, win.visualViewport.height);
    const frame = win.frameElement;
    if (!frame) return viewport;
    const style = styleOf(frame);
    const content = frame.getBoundingClientRect();
    content.x += frame.clientLeft + parseFloat(style.paddingLeft);
    content.y += frame.clientTop + parseFloat(style.paddingTop);
    const shown = intersect(content, clipRegion(frame));
    shown.x -= content.x;
    shown.y -= content.y;
    return intersect(viewport, shown);
  }

  // Where an element's painting can show: its window's shown region, cut by the padding box of
  // every ancestor whose overflow clips it. A positioned element escapes the ancestors below its
  // containing block.
  function clipRegion(element) {
    const { body, documentElement, defaultView } = element.ownerDocument;
    let region = shownRegion(defaultView);
    let position = styleOf(element).position;
    for (let a = flatParent(element); a && a !== body && a !== documentElement; a = flatParent(a)) {
      const style = styleOf(a);
      const containsFixed =
        style.transform !== "none" ||
        style.filter !== "none" ||
        style.perspective !== "none" ||
        /paint|layout|strict|content/.test(style.contain);
      if (position === "fixed" && !containsFixed) continue;
      if (position === "absolute" && style.position === "static" && !containsFixed) continue;
      const box = a.getBoundingClientRect();
      const padding = new DOMRect(
        box.left + a.clientLeft,
        box.top + a.clientTop,
        a.clientWidth,
        a.clientHeight,
      );
      if (style.overflowX !== "visible") {
        region = intersect(region, new DOMRect(padding.x, region.y, padding.width, region.height));
      }
      if (style.overflowY !== "visible") {
        region = intersect(region, new DOMRect(region.x, padding.y, region.width, padding.height));
      }
      position = style.position;
    }
    return region;
  }

  const flatParent = (element) =>
    element.assignedSlot ?? element.parentElement ?? element.parentNode?.host ?? null;

  function raiseLayer() {
    let layer = window[LAYER];
    if (!layer?.isConnected) {
      layer = document.createElement("div");
      layer.popover = "manual";
      const sheet = new CSSStyleSheet();
      sheet.replaceSync(STYLE);
      layer.attachShadow({ mode: "open" }).adoptedStyleSheets = [sheet];
      document.body.append(layer);
      window[LAYER] = layer;
    } else if (layer.matches(":popover-open")) {
      layer.hidePopover();
    }
    layer.showPopover();
    return layer;
  }

  // Viewport rects as the layer's own CSS lengths, which a page's zoom scales.
  function layerSpace(layer) {
    const origin = layer.getBoundingClientRect();
    const zoom = layer.currentCSSZoom;
    return (rect) => ({
      left: `${(rect.left - origin.left) / zoom}px`,
      top: `${(rect.top - origin.top) / zoom}px`,
      width: `${rect.width / zoom}px`,
      height: `${rect.height / zoom}px`,
    });
  }

  function createMark(number, text, font, outline) {
    const mark = document.createElement("div");
    mark.className = "mark pending";
    mark.dataset.number = number;
    mark.append(createOutline(outline), createTag(text, font));
    return mark;
  }

  function createOutline(box) {
    const outline = document.createElement("div");
    outline.className = "outline";
    Object.assign(outline.style, box);
    return outline;
  }

  function createTag(text, font) {
    const tag = document.createElement("div");
    tag.className = "tag";
    tag.textContent = text;
    tag.style.fontFamily = font;
    return tag;
  }

  // The font of the element's text, or of the text around it when the element's is an icon font,
  // whose ligatures would turn the tag's words into icons.
  function textFont(element) {
    for (let e = element; e; e = e.parentElement) {
      const family = styleOf(e).fontFamily;
      if (!ICON_FONT.test(family.split(",")[0])) return family;
    }
    return "sans-serif";
  }

  function readMark(mark) {
    return {
      number: Number(mark.dataset.number),
      outline: mark.querySelector(".outline").getBoundingClientRect(),
      tag: mark.querySelector(".tag").getBoundingClientRect(),
    };
  }

  function numberMarks(requested, drawn) {
    const drawnNumbers = new Set(drawn.map((mark) => mark.number));
    const taken = new Set(drawnNumbers);
    let highest = Math.max(0, ...taken);
    return requested.map(({ label, number }) => {
      const n = number ?? highest + 1;
      if (taken.has(n)) {
        const by = drawnNumbers.has(n) ? "already drawn" : "taken by an earlier mark in this call";
        throw new Error(`"${label}": number ${n} is ${by}`);
      }
      taken.add(n);
      highest = Math.max(highest, n);
      return n;
    });
  }

  const overlaps = (a, b) =>
    a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;

  // A rect crosses an outline when it covers the outline's border or glow; inside it is free.
  const crosses = (rect, outline) =>
    overlaps(rect, inflate(outline, OUTLINE_GLOW)) &&
    !contains(inflate(outline, -OUTLINE_BORDER), rect);

  function candidateSpots(outline, width, height, region) {
    const x = (left) => Math.max(region.left, Math.min(left, region.right - width));
    const insideTop = Math.max(outline.top, region.top) + TAG_GAP;
    return [
      new DOMRect(x(outline.left), outline.top - TAG_GAP - height, width, height),
      new DOMRect(x(outline.left), outline.bottom + TAG_GAP, width, height),
      new DOMRect(x(outline.left + TAG_GAP), insideTop, width, height),
    ].filter((spot) => contains(region, spot));
  }

  // One spot per tag, in the order requested: every outline of the call and every drawn mark is
  // reserved first, then the call's tags are fitted together, trying each tag's spots in turn.
  function planTags(requested, sizes, drawn, region) {
    const outlines = [...drawn, ...requested].map((mark) => mark.outline);
    const options = requested.map(({ label, outline }, i) => {
      const { width, height } = sizes[i];
      if (width > region.width) {
        throw new Error(`"${label}": its tag is wider than the screen; shorten the label`);
      }
      const free = candidateSpots(outline, width, height, region).filter(
        (spot) =>
          !outlines.some((other) => crosses(spot, other)) &&
          !drawn.some(({ tag }) => overlaps(spot, tag)),
      );
      if (!free.length) {
        throw new Error(
          `"${label}": no spot above, below or inside its outline fits its tag on screen without ` +
            "covering another mark; mark a tighter element, or fewer marks per screenshot",
        );
      }
      return free;
    });
    const chosen = [];
    const fit = (i) =>
      i === options.length ||
      options[i].some((spot) => {
        if (chosen.some((other) => overlaps(spot, other))) return false;
        chosen.push(spot);
        if (fit(i + 1)) return true;
        chosen.pop();
        return false;
      });
    if (!fit(0)) {
      const labels = requested.map(({ label }) => `"${label}"`).join(", ");
      throw new Error(
        `the tags of ${labels} don't all fit without covering each other; mark fewer per screenshot`,
      );
    }
    return chosen;
  }

  function annotate(...marks) {
    if (!marks.length) throw new TypeError("annotate([element, label, number?], ...)");
    const requested = marks.map(check);
    const drawn = window[LAYER]?.isConnected
      ? [...window[LAYER].shadowRoot.children].map(readMark)
      : [];
    const numbers = numberMarks(requested, drawn);
    for (const { label, outline } of requested) {
      const crossed = drawn.find(({ tag }) => crosses(tag, outline));
      if (crossed) {
        throw new Error(
          `"${label}": its outline would cross tag ${crossed.number}, drawn earlier; mark a ` +
            "tighter element, or clear and mark both in one call",
        );
      }
    }

    const layer = raiseLayer();
    const root = layer.shadowRoot;
    const toLayer = layerSpace(layer);
    const added = requested.map(({ element, label, outline }, i) =>
      createMark(numbers[i], `${numbers[i]}. ${label}`, textFont(element), toLayer(outline)),
    );
    root.append(...added);
    const tags = added.map((mark) => mark.querySelector(".tag"));
    try {
      const sizes = tags.map((tag) => tag.getBoundingClientRect());
      const spots = planTags(requested, sizes, drawn, shownRegion(window));
      tags.forEach((tag, i) => {
        const { left, top } = toLayer(spots[i]);
        Object.assign(tag.style, { left, top });
      });
    } catch (error) {
      for (const mark of added) mark.remove();
      if (!root.children.length) annotate.clear();
      throw error;
    }
    for (const mark of added) mark.classList.remove("pending");
    return tags.map((tag) => tag.textContent);
  }

  annotate.clear = () => {
    window[LAYER]?.remove();
    delete window[LAYER];
  };

  window.annotate = annotate;
}
