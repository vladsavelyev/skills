---
name: annotate
description: Use when taking a before or after screenshot for a PR, to mark what changed on it with numbered red callouts drawn in the page.
---

# annotate

A PR's screenshot pair reads at a glance when each change carries a red outline and a numbered
tag ("1. New: the plan items it answers"), and the before marks the same spot with the same
number. [annotate.js](annotate.js) draws them in the page itself, in cdt's browser, so they sit
exactly on the element, each tag in the font of its element's text (the text around it, for an
icon), above the app's modal dialogs too.

1. **Frame both halves alike.** Same viewport (`resize_page`), same data, same scroll, same panel
   open: the before from the base branch's app, the after from the PR's, so the two line up side
   by side.
2. **Load the script** once per page load (a navigation drops it): Read `annotate.js` from this
   skill's base directory and pass its whole text to `evaluate_script` as `function`. Its
   `sourcePath` refuses files outside the session's workspace roots, and this directory is
   outside them. `evaluate_script` runs in the frame of the uids in its `args`, so to mark
   elements inside an iframe, load it with one of them as `args`: it defines `cdtAnnotate` and
   draws in that frame. Then each call marks one frame's elements (the MCP refuses uids from two
   frames at once), each frame numbers its own marks from 1 (set the numbers when the page has
   marks too), and the clear in step 4 takes a uid of that frame too.
3. **Mark.** `take_snapshot` for the uids of the changed elements (a text line's uid arrives as
   the element holding it), then `evaluate_script` with them as `args`:

   ```js
   (a, b) => cdtAnnotate([a, "New: folder, form name, how to check it in Rave"],
                         [b, "New: the plan items it answers"])
   ```

   It returns the tags it drew, once the page has painted a frame (it reads what of each element
   shows from the browser's own clipping). Pick the tightest element that holds the change. Label
   the after with what's new in a few words; on the before, mark the same spot with what was
   there ("Only the form code and field"). Tags number on by themselves; a third item sets the
   number (`[a, "Only the form code and field", 2]`), so a before whose first mark answers the
   after's second keeps it at 2, and a number already drawn is refused. A spot the before doesn't
   have stays unmarked there. It throws, and draws none of that call's marks, when an element has
   no size or is out of view, off-screen or scrolled away inside its container (scroll it into
   view and mark again); when an element isn't painted, at opacity 0 or hidden (show it first);
   when an outline would cross a tag an earlier call drew (mark both in one call); when an icon
   has no text font around it for its tag (mark its labelled parent); or when the call's tags
   can't all find spots above, below or inside their outlines that stay on screen and cover no
   other tag and no outline's border (mark a tighter element, or fewer per screenshot). A page
   that paints no frame for 5 s fails the call (a tab in the background may paint none:
   `select_page` it to bring it to the front).
4. **Shoot and clear.** `take_screenshot` with a `filePath` and no `fullPage` (the marks sit
   where the elements are in the viewport), then `evaluate_script` with
   `() => cdtAnnotate.clear()` before the page moves on.
5. **Check** each PNG with Read: every mark sits on its change and covers nothing the reader
   needs. A tag goes below its outline, or inside its top, when the space above is off-screen or
   taken, and may sit inside a larger outline, over its element; if one hides something, mark a
   tighter element.
6. **Place** each scene in the PR body as a one-line caption of what it shows, then a table:

   ```markdown
   An EDC query on an AE log line: folder, form and log line, and the plan item.

   | Before | After |
   |---|---|
   | ![](./02-before.png) | ![](./02-after.png) |
   ```

   and attach the files as "Prove the PR works" in your instructions says.
