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

  const USAGE = "annotate([element, label, number?], ...)";

  function parseMark(mark) {
    if (!Array.isArray(mark)) throw new TypeError(USAGE);
    const [element, label, number] = mark;
    if (!(element instanceof Element)) throw new TypeError(`not an element: ${element}`);
    if (typeof label !== "string" || !label.trim()) throw new TypeError("each mark needs a label");
    if (number !== undefined && !(Number.isInteger(number) && number > 0)) {
      throw new TypeError(`"${label}": the number must be a positive integer, not ${number}`);
    }
    return { element, label, number };
  }

  function measure(mark) {
    const box = mark.element.getBoundingClientRect();
    if (!box.width || !box.height) throw new Error(`"${mark.label}": the element has no size`);
    const shown = intersect(box, clipRegion(mark.element));
    if (!shown.width || !shown.height) {
      throw new Error(
        `"${mark.label}": the element is out of view, off the screen or scrolled away inside its ` +
          "container; scroll it into view first",
      );
    }
    mark.outline = inflate(shown, OUTLINE_PADDING);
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

  function toLayerStyle(layer) {
    const origin = layer.getBoundingClientRect();
    const zoom = layer.currentCSSZoom;
    return (rect) => ({
      left: `${(rect.left - origin.left) / zoom}px`,
      top: `${(rect.top - origin.top) / zoom}px`,
      width: `${rect.width / zoom}px`,
      height: `${rect.height / zoom}px`,
    });
  }

  function draw(mark, toStyle) {
    const outline = document.createElement("div");
    outline.className = "outline";
    Object.assign(outline.style, toStyle(mark.outline));
    const tag = document.createElement("div");
    tag.className = "tag";
    tag.textContent = `${mark.number}. ${mark.label}`;
    tag.style.fontFamily = textFont(mark);
    const node = document.createElement("div");
    node.className = "mark pending";
    node.dataset.number = mark.number;
    node.append(outline, tag);
    Object.assign(mark, { node, tagNode: tag });
  }

  // The font of the element's text, or of the text around it when the element's is an icon font,
  // whose ligatures would turn the tag's words into icons.
  function textFont({ element, label }) {
    for (let e = element; e; e = flatParent(e)) {
      const family = styleOf(e).fontFamily;
      if (!ICON_FONT.test(family.split(",")[0])) return family;
    }
    throw new Error(`"${label}": no text font around this icon; mark its labelled parent`);
  }

  function readMark(mark) {
    return {
      number: Number(mark.dataset.number),
      outline: mark.querySelector(".outline").getBoundingClientRect(),
      tag: mark.querySelector(".tag").getBoundingClientRect(),
    };
  }

  function numberMarks(marks, drawn) {
    const drawnNumbers = new Set(drawn.map((mark) => mark.number));
    const taken = new Set(drawnNumbers);
    let highest = Math.max(0, ...taken);
    for (const mark of marks) {
      mark.number ??= highest + 1;
      if (taken.has(mark.number)) {
        const by = drawnNumbers.has(mark.number)
          ? "already drawn"
          : "taken by an earlier mark in this call";
        throw new Error(`"${mark.label}": number ${mark.number} is ${by}`);
      }
      taken.add(mark.number);
      highest = Math.max(highest, mark.number);
    }
  }

  const overlaps = (a, b) =>
    a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;

  const crossesBorder = (rect, outline) =>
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

  function planTags(marks, drawn, region) {
    const outlines = [...drawn, ...marks].map((mark) => mark.outline);
    for (const mark of marks) {
      const { width, height } = mark.size;
      if (width > region.width) {
        throw new Error(`"${mark.label}": its tag is wider than the screen; shorten the label`);
      }
      mark.spots = candidateSpots(mark.outline, width, height, region).filter(
        (spot) =>
          !outlines.some((other) => crossesBorder(spot, other)) &&
          !drawn.some(({ tag }) => overlaps(spot, tag)),
      );
      if (!mark.spots.length) {
        throw new Error(
          `"${mark.label}": no spot above, below or inside its outline fits its tag on screen ` +
            "without covering another mark; mark a tighter element, or fewer marks per screenshot",
        );
      }
    }
    const fit = (i) =>
      i === marks.length ||
      marks[i].spots.some((spot) => {
        if (marks.slice(0, i).some((other) => overlaps(spot, other.spot))) return false;
        marks[i].spot = spot;
        return fit(i + 1);
      });
    if (!fit(0)) {
      const labels = marks.map(({ label }) => `"${label}"`).join(", ");
      throw new Error(
        `the tags of ${labels} don't all fit without covering each other; mark fewer per screenshot`,
      );
    }
  }

  function annotate(...args) {
    if (!args.length) throw new TypeError(USAGE);
    const marks = args.map(parseMark);
    const layer = raiseLayer();
    const root = layer.shadowRoot;
    const drawn = [...root.children].map(readMark);
    try {
      marks.forEach(measure);
      numberMarks(marks, drawn);
      for (const { label, outline } of marks) {
        const crossed = drawn.find(({ tag }) => crossesBorder(tag, outline));
        if (crossed) {
          throw new Error(
            `"${label}": its outline would cross tag ${crossed.number}, drawn earlier; mark a ` +
              "tighter element, or clear and mark both in one call",
          );
        }
      }
      const toStyle = toLayerStyle(layer);
      for (const mark of marks) draw(mark, toStyle);
      root.append(...marks.map(({ node }) => node));
      for (const mark of marks) mark.size = mark.tagNode.getBoundingClientRect();
      planTags(marks, drawn, shownRegion(window));
      for (const { tagNode, spot } of marks) {
        const { left, top } = toStyle(spot);
        Object.assign(tagNode.style, { left, top });
      }
    } catch (error) {
      for (const { node } of marks) node?.remove();
      if (!root.children.length) annotate.clear();
      throw error;
    }
    for (const { node } of marks) node.classList.remove("pending");
    return marks.map(({ tagNode }) => tagNode.textContent);
  }

  annotate.clear = () => {
    window[LAYER]?.remove();
    delete window[LAYER];
  };

  window.annotate = annotate;
}
