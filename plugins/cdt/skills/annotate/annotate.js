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
  const LAYER = "annotate-layer";
  const OUTLINE_COLOR = "rgb(220 38 38 / 0.6)";
  const OUTLINE_GLOW = "rgb(220 38 38 / 0.1)";
  const TAG_BACKGROUND = "rgb(220 38 38 / 0.5)";
  const OUTLINE_PADDING = 6;
  const TAG_GAP = 4;

  function check(mark) {
    if (!Array.isArray(mark)) throw new TypeError("annotate([element, label, number?], ...)");
    const [element, label, number] = mark;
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
    return {
      element,
      label,
      number,
      outline: new DOMRect(
        r.left - OUTLINE_PADDING,
        r.top - OUTLINE_PADDING,
        r.width + 2 * OUTLINE_PADDING,
        r.height + 2 * OUTLINE_PADDING,
      ),
    };
  }

  function raiseLayer() {
    let layer = document.querySelector(LAYER);
    if (!layer) {
      layer = document.createElement(LAYER);
      layer.popover = "manual";
      const style = {
        all: "initial",
        display: "block",
        position: "fixed",
        inset: "0",
        "pointer-events": "none",
      };
      for (const [property, value] of Object.entries(style)) {
        layer.style.setProperty(property, value, "important");
      }
      layer.attachShadow({ mode: "open" });
      document.body.append(layer);
    } else if (layer.matches(":popover-open")) {
      layer.hidePopover();
    }
    layer.showPopover();
    return layer;
  }

  function createMark(number, text, font, outline) {
    const mark = document.createElement("div");
    mark.dataset.number = number;
    mark.style.display = "contents";
    mark.append(createOutline(outline), createTag(text, font));
    return mark;
  }

  function createOutline(rect) {
    const outline = document.createElement("div");
    outline.className = "outline";
    Object.assign(outline.style, {
      position: "absolute",
      left: `${rect.left}px`,
      top: `${rect.top}px`,
      width: `${rect.width}px`,
      height: `${rect.height}px`,
      boxSizing: "border-box",
      border: `2px solid ${OUTLINE_COLOR}`,
      borderRadius: "8px",
      boxShadow: `0 0 0 3px ${OUTLINE_GLOW}`,
    });
    return outline;
  }

  function createTag(text, font) {
    const tag = document.createElement("div");
    tag.className = "tag";
    tag.textContent = text;
    Object.assign(tag.style, {
      position: "absolute",
      left: "0",
      top: "0",
      background: TAG_BACKGROUND,
      color: "white",
      webkitTextStroke: "2px black",
      paintOrder: "stroke fill",
      letterSpacing: "0.02em",
      fontFamily: font,
      fontWeight: "600",
      fontSize: "13px",
      lineHeight: "1.2",
      padding: "0 4px",
      borderRadius: "3px",
      whiteSpace: "nowrap",
    });
    return tag;
  }

  const overlaps = (a, b) =>
    a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;

  function tagSpot(outline, width, height, occupied) {
    const above = outline.top - TAG_GAP - height;
    const below = outline.bottom + TAG_GAP;
    const spots = [
      new DOMRect(outline.left, above, width, height),
      new DOMRect(outline.left, below, width, height),
    ];
    if (above < 0 && below + height > innerHeight) {
      const inside = Math.max(outline.top, 0) + TAG_GAP;
      if (inside + height <= outline.bottom) {
        spots.push(new DOMRect(outline.left + TAG_GAP, inside, width, height));
      }
    }
    for (const spot of spots) {
      spot.x = Math.max(0, Math.min(spot.x, innerWidth - width));
      const onScreen = spot.top >= 0 && spot.bottom <= innerHeight && spot.right <= innerWidth;
      if (onScreen && !occupied.some((rect) => overlaps(spot, rect))) return spot;
    }
    return null;
  }

  function annotate(...marks) {
    if (!marks.length) throw new TypeError("annotate([element, label, number?], ...)");
    const checked = marks.map(check);
    const layer = raiseLayer();
    const root = layer.shadowRoot;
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
        const mark = createMark(n, `${n}. ${label}`, getComputedStyle(element).fontFamily, outline);
        root.append(mark);
        added.push(mark);
        const tag = mark.querySelector(".tag");
        const spot = tagSpot(outline, tag.offsetWidth, tag.offsetHeight, occupied);
        if (!spot) {
          throw new Error(
            `"${label}": no spot by its outline fits its tag on screen without covering another ` +
              "mark; mark a tighter element, or fewer marks per screenshot",
          );
        }
        Object.assign(tag.style, { left: `${spot.left}px`, top: `${spot.top}px` });
        occupied.push(outline, spot);
        return tag.textContent;
      });
    } catch (error) {
      for (const mark of added) mark.remove();
      if (!root.children.length) layer.remove();
      throw error;
    }
  }

  annotate.clear = () => {
    for (const layer of document.querySelectorAll(LAYER)) layer.remove();
  };

  window.annotate = annotate;
}
