// Marks what changed on a page before a PR screenshot: a red outline around each element, with a
// numbered tag above it. Load it with cdt's evaluate_script (this file's text as `function`,
// `format: "script"`); it defines `annotate` and `annotate.clear` on the page until it navigates.
//
//   annotate([el, "New: the folder and form name"], [el2, "New: the plan items it answers"])
//   annotate([el, "Only the form code and field", 2])
//
// Tags number on from the highest number drawn so far, so calls can add marks one by one; a mark's
// third item sets its number instead, to keep a before's mark on the number of its after's. The marks live
// in a manual popover, which puts them in the top layer, above the page's own modal dialogs and
// popovers. They are drawn where each element sits in the viewport now, so scroll first and take a
// viewport screenshot, not a full-page one.
(() => {
  // Translucent, so a mark lets through what it overlaps: the tag the text above its element, the
  // outline the element's edge.
  const TAG = "rgb(220 38 38 / 0.45)";
  const LINE = "rgb(220 38 38 / 0.6)";
  const PAD = 6; // between the element and its outline
  const GAP = 4; // between the outline and its tag
  let layer = null;
  let count = 0; // the highest number drawn so far
  let outlines = []; // viewport rects of the outlines drawn so far

  function ensureLayer() {
    if (layer?.isConnected) return layer;
    count = 0;
    outlines = [];
    layer = document.createElement("div");
    layer.popover = "manual";
    layer.dataset.annotate = "";
    Object.assign(layer.style, {
      position: "fixed",
      inset: "0",
      width: "100vw",
      height: "100vh",
      margin: "0",
      padding: "0",
      border: "0",
      background: "transparent",
      overflow: "visible",
      pointerEvents: "none",
      fontFamily: getComputedStyle(document.body).fontFamily,
    });
    document.body.append(layer);
    layer.showPopover();
    return layer;
  }

  function place(element, label, number) {
    if (!(element instanceof Element)) throw new TypeError(`not an element: ${element}`);
    if (typeof label !== "string" || !label.trim()) throw new TypeError("each mark needs a label");
    if (number !== undefined && !(Number.isInteger(number) && number > 0)) {
      throw new TypeError(`"${label}": the number must be a positive integer, not ${number}`);
    }
    const r = element.getBoundingClientRect();
    if (!r.width || !r.height) throw new Error(`"${label}": the element has no size`);
    if (r.bottom <= 0 || r.right <= 0 || r.top >= innerHeight || r.left >= innerWidth) {
      throw new Error(`"${label}": the element is outside the viewport; scroll it into view first`);
    }
    const root = ensureLayer();

    const box = document.createElement("div");
    Object.assign(box.style, {
      position: "absolute",
      left: `${r.left - PAD}px`,
      top: `${r.top - PAD}px`,
      width: `${r.width + 2 * PAD}px`,
      height: `${r.height + 2 * PAD}px`,
      boxSizing: "border-box",
      border: `2px solid ${LINE}`,
      borderRadius: "8px",
      boxShadow: "0 0 0 3px rgb(220 38 38 / 0.1)",
    });

    const n = number ?? count + 1;
    count = Math.max(count, n);
    const tag = document.createElement("div");
    tag.textContent = `${n}. ${label}`;
    Object.assign(tag.style, {
      position: "absolute",
      background: TAG,
      color: "white",
      // A dark red stroke drawn under each glyph keeps the label readable on whatever shows through.
      webkitTextStroke: "2px rgb(127 29 29)",
      letterSpacing: "0.02em",
      paintOrder: "stroke fill",
      fontWeight: "600",
      fontSize: "13px",
      lineHeight: "1.3",
      padding: "2px 8px",
      borderRadius: "5px",
      whiteSpace: "nowrap",
    });
    root.append(box, tag);

    // Above the outline, unless that runs off the top or covers an earlier mark's outline: then
    // below it. Shifted left to stay on screen.
    const left = Math.max(0, Math.min(r.left - PAD, innerWidth - tag.offsetWidth));
    const width = tag.offsetWidth;
    const height = tag.offsetHeight;
    const covers = (top) =>
      outlines.some(
        (o) => left < o.right && left + width > o.left && top < o.bottom && top + height > o.top,
      );
    const above = r.top - PAD - GAP - height;
    const below = r.bottom + PAD + GAP;
    const top = above >= 0 && !covers(above) ? above : below;
    Object.assign(tag.style, { top: `${top}px`, left: `${left}px` });
    outlines.push(box.getBoundingClientRect());
    return tag.textContent;
  }

  function annotate(...marks) {
    if (!marks.length) throw new TypeError("annotate([element, label, number?], ...)");
    return marks.map(([element, label, number]) => place(element, label, number));
  }

  annotate.clear = () => {
    layer?.remove();
    layer = null;
    count = 0;
    outlines = [];
  };

  window.annotate = annotate;
})();
