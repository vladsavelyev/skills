// Marks what changed on a page before a PR screenshot: a red outline around each element, with a
// numbered tag beside it. Load it with cdt's evaluate_script, this file's text as `function`: it
// defines `annotate` and `annotate.clear` until the page navigates, in the frame of the element
// whose uid is in `args` (to mark elements inside an iframe), else in the page.
//
//   annotate([el, "New: the folder and form name"], [el2, "New: the plan items it answers"])
//   annotate([el, "Only the form code and field", 2])
//
// Tags number on from the highest number drawn so far, so calls can add marks one by one; a mark's
// third item sets its number instead, to keep a before's mark on the number of its after's. A tag
// goes in the first spot that stays in the viewport and covers no other mark: above its outline,
// below it, or inside its top when the element fills the viewport's height. A call that can't place
// every mark throws and draws none. The marks live in a manual popover, which puts them in the top layer,
// above the page's own modal dialogs and popovers, and in its shadow root, out of the page's CSS.
// They are drawn where each element sits in the viewport now, so scroll first and take a viewport
// screenshot, not a full-page one.
() => {
  const LAYER = Symbol.for("cdt annotate layer");
  const OUTLINE_PADDING = 6;
  const OUTLINE_BORDER = 2;
  const OUTLINE_GLOW = 3;
  const TAG_GAP = 4;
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
    mark.className = "mark";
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

  const overlaps = (a, b) =>
    a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;

  function tagSpot(outline, width, height, occupied, region) {
    const above = outline.top - TAG_GAP - height;
    const below = outline.bottom + TAG_GAP;
    const spots = [
      new DOMRect(outline.left, above, width, height),
      new DOMRect(outline.left, below, width, height),
    ];
    if (above < region.top && below + height > region.bottom) {
      const inside = Math.max(outline.top, region.top) + TAG_GAP;
      if (inside + height <= outline.bottom) {
        spots.push(new DOMRect(outline.left + TAG_GAP, inside, width, height));
      }
    }
    for (const spot of spots) {
      spot.x = Math.max(region.left, Math.min(spot.x, region.right - width));
      if (contains(region, spot) && !occupied.some((rect) => overlaps(spot, rect))) return spot;
    }
    return null;
  }

  function annotate(...marks) {
    if (!marks.length) throw new TypeError("annotate([element, label, number?], ...)");
    const checked = marks.map(check);
    const layer = raiseLayer();
    const root = layer.shadowRoot;
    const toLayer = layerSpace(layer);
    const region = shownRegion(window);
    const drawn = [...root.children];
    const occupied = drawn.flatMap((mark) =>
      [...mark.children].map((part) => part.getBoundingClientRect()),
    );
    let highestNumber = Math.max(0, ...drawn.map((mark) => Number(mark.dataset.number)));
    const added = [];
    try {
      return checked.map(({ element, label, number, outline }) => {
        const n = number ?? highestNumber + 1;
        highestNumber = Math.max(highestNumber, n);
        const font = getComputedStyle(element).fontFamily;
        const mark = createMark(n, `${n}. ${label}`, font, toLayer(outline));
        root.append(mark);
        added.push(mark);
        const tag = mark.querySelector(".tag");
        const { width, height } = tag.getBoundingClientRect();
        const spot = tagSpot(outline, width, height, occupied, region);
        if (!spot) {
          throw new Error(
            `"${label}": no spot by its outline fits its tag on screen without covering another ` +
              "mark; mark a tighter element, or fewer marks per screenshot",
          );
        }
        const { left, top } = toLayer(spot);
        Object.assign(tag.style, { left, top });
        occupied.push(outline, spot);
        return tag.textContent;
      });
    } catch (error) {
      for (const mark of added) mark.remove();
      if (!root.children.length) annotate.clear();
      throw error;
    }
  }

  annotate.clear = () => {
    window[LAYER]?.remove();
    delete window[LAYER];
  };

  window.annotate = annotate;
}
