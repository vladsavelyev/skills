---
name: annotate
description: Use when taking a before or after screenshot for a PR, to mark what changed on it with numbered red callouts.
---

# annotate

A PR's screenshot pair reads at a glance when each change carries a red outline and a numbered
tag ("1. New: the plan items it answers"), and the before marks the same spot with the same
number. The app's page is never drawn on: [measure.js](measure.js) asks the browser what of each
changed element the screenshot shows, and [draw.html](draw.html), in a tab of its own, draws the
marks over the screenshot taken of it.

1. **Frame both halves alike.** Same viewport (`resize_page`), same data, same scroll, same panel
   open: the before from the base branch's app, the after from the PR's, so the two line up side
   by side.
2. **Measure and shoot** each scene in the app's tab, which must be the front one
   (`select_page` it with `bringToFront: true`; a plain `select_page` leaves it behind): a tab
   behind another paints nothing, so measuring it fails after 5 s and shooting it hangs and wedges
   cdt.
   - `take_snapshot` for the uids of the changed elements (a text line's uid arrives as the element
     holding it). Pick the tightest element that holds the change.
   - `evaluate_script` with the whole text of `measure.js`, Read from this skill's base directory,
     as `function` and the uids as `args`. Its `sourcePath` refuses files outside the session's
     workspace roots, and this directory is outside them. It returns the viewport and, per uid in
     order, the rect of the element the screenshot will show. It throws when the page is
     pinch-zoomed (reset its zoom), an element is inside an iframe (mark the `<iframe>`, or open
     its URL as a page of its own), isn't painted (show it first), or doesn't show: off the
     screen, or scrolled away inside its container (scroll it into view and measure again).
   - `take_screenshot` right away, with a `filePath` such as `02-after.raw.png`, and no `fullPage`
     or `uid`.
3. **Draw** once every scene is shot: `new_page` at `file://<this skill's base
   directory>/draw.html`, and `emulate` it with `viewport` set to the measured
   `<width>x<height>x<dpr>`. For each scene, `evaluate_script` there:

   ```js
   () => annotate("/abs/path/02-after.raw.png", <what measure.js returned, as is>,
                  ["New: folder, form name, how to check it in Rave"],
                  ["New: the plan items it answers"])
   ```

   then `take_screenshot` of the tab with a `filePath` (`02-after.png`): the screenshot, pixel for
   pixel, with the marks on it. Marks pair with the measured rects in order. Label the after with
   what's new in a few words; on the before, mark the same spot with what was there ("Only the
   form code and field"). Tags number on by themselves; a second item sets the number
   (`["Only the form code and field", 2]`), so a before whose first mark answers the after's
   second keeps it at 2. A spot the before doesn't have stays unmarked there. It throws, and draws
   nothing, when the tab's viewport isn't the measured one (`emulate` it), the viewport isn't
   whole pixels at its device pixel ratio (`resize_page` the app's tab so it is), the screenshot
   isn't the measured viewport's size (shoot it again as step 2 says), a number is set twice, or
   the tags can't all find spots above, below or inside their outlines that stay on the
   screenshot and cover no other tag and no outline's border (mark a tighter element, or fewer per
   screenshot). `close_page` the tab when done, and `select_page` the app's tab with
   `bringToFront: true` before shooting there again.
4. **Check** each PNG with Read: every mark sits on its change and covers nothing the reader
   needs. The browser's clipping says what of an element shows, not what paints over it: an
   element under a sticky header or a mask gets its outline all the same, so mark another one. A
   tag goes below its outline, or inside its top, when the space above is off the screenshot or
   taken, and may sit inside a larger outline, over its element; if one hides something, mark a
   tighter element.
5. **Place** each scene in the PR body as a one-line caption of what it shows, then, for a pair, a
   table:

   ```markdown
   An EDC query on an AE log line: folder, form and log line, and the plan item.

   | Before | After |
   |---|---|
   | ![](./02-before.png) | ![](./02-after.png) |
   ```

   An after with no before (a feature that didn't exist) goes under its caption on its own, with
   no table. Attach the files as "Prove the PR works" in your instructions says.
