// What of each element a viewport screenshot of the page will show, as the browser's own clipping
// reports it, for draw.html to mark on that screenshot. Pass this file's text to cdt's
// evaluate_script as `function`, with the elements' uids as `args`, then take the screenshot. It
// only reads the page: it adds nothing to it, not even a global.
//
// It returns { viewport: { width, height, dpr }, rects: [{ x, y, width, height }, ...] }, one rect
// per element in `args` order, in viewport CSS px. The rects come from an IntersectionObserver,
// which reports them on the page's next frame, so it returns a promise, which evaluate_script
// awaits.
async (...elements) => {
  const RENDER_DEADLINE_MS = 5000;
  if (!elements.length) throw new TypeError("pass the uids of the elements to mark as args");
  if (window !== window.top) {
    throw new Error(
      "the elements are inside a frame, where the browser doesn't say where the screenshot shows " +
        "them; mark the <iframe> itself, or open the frame's URL as its own page",
    );
  }
  const { scale, offsetLeft, offsetTop } = visualViewport;
  if (scale !== 1 || offsetLeft || offsetTop) {
    throw new Error(
      `the page is pinch-zoomed (${scale}x, at ${offsetLeft},${offsetTop}), and the screenshot ` +
        "shows the zoomed part where the measured rects are unzoomed; reset its zoom",
    );
  }
  const name = (i) => `element ${i + 1} (<${elements[i].localName}>)`;
  const painted = { opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true };
  elements.forEach((element, i) => {
    if (!element.checkVisibility(painted)) {
      throw new Error(
        `${name(i)} isn't painted (display none, opacity 0, visibility hidden, or its ` +
          "content skipped); show it first",
      );
    }
  });
  const shown = await new Promise((resolve, reject) => {
    const parts = new Map();
    const observer = new IntersectionObserver((entries) => {
      for (const { target, intersectionRect } of entries) parts.set(target, intersectionRect);
      if (parts.size < new Set(elements).size) return;
      clearTimeout(late);
      observer.disconnect();
      resolve(parts);
    });
    const late = setTimeout(() => {
      observer.disconnect();
      reject(
        new Error(
          `the page drew no frame in ${RENDER_DEADLINE_MS} ms; select_page it with ` +
            "bringToFront: true first",
        ),
      );
    }, RENDER_DEADLINE_MS);
    for (const element of elements) observer.observe(element);
  });
  const rects = elements.map((element, i) => {
    const { x, y, width, height } = shown.get(element);
    if (!width || !height) {
      throw new Error(
        `${name(i)} doesn't show: it has no box, or it's off the screen or scrolled away ` +
          "inside its container; scroll it into view first",
      );
    }
    return { x, y, width, height };
  });
  const viewport = { width: innerWidth, height: innerHeight, dpr: devicePixelRatio };
  return { viewport, rects };
};
