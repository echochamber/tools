---
name: wireframe
description: Make abstracted mockups and quick UI prototypes as gray-box wireframe PNGs rendered from a live web page, with a dashed blue placeholder where a proposed new section, row, panel or component would go. Use when the user asks for an abstracted mockup, abstracted layout, wireframe, prototype UI, UI sketch, low-fi mockup, "show me where this would go", "what would this look like on the page", or a placement picture of a proposed feature to share in a PR or chat. Works on any local or public web app. Not for pixel-accurate screenshots, building the real component, or comparing existing before/after screenshot pairs.
---

# wireframe: abstracted mockups from a live page

The script draws the whole image: the existing page from its rendered HTML, plus a placeholder box. Your job is to choose the inputs, check the result, and say which parts were scripted and which you chose.

## Run

```sh
node ~/.claude/skills/wireframe/scripts/wireframe.mjs http://localhost:3000/items \
  --insert-before-text "<heading of the section below the new one>" \
  --label "<new section name>" --tiles 5 \
  --out /tmp/wf-<slug>.png
```

Then run it again with `--mobile --tiles 2` for the mobile view. Run one at a time. Each launches Chromium.

| Option | Default |
|---|---|
| `-h`, `--help` | show usage and exit |
| `--insert-before-text` / `--insert-after-text "<heading>"` | none |
| `--insert-before` / `--insert-after <css>` | none |
| `--label` | `NEW SECTION` |
| `--height <px>` | 260 |
| `--tiles <n>` | 0 |
| `--mobile` | off (1440x900 desktop) |
| `--width <px>` | 1440 |
| `--viewport <W>x<H>` | none (overrides `--width` and `--mobile` size) |
| `--click "<selector>"` (repeatable) | none |
| `--keep-text` | off |
| `--max-height <px>` | 6000 |
| `--wait <ms>` | 2500 |
| `--out <png>` | `$WIREFRAME_OUT_DIR` or OS temp dir (`wireframe-<host>-<ts>.png`) |

Notes:
- `--tiles` draws card tiles inside the placeholder, for carousel rows. Leave it at 0 for panels and banners.
- `--keep-text` shows real text instead of gray bars. Headings and button labels always stay readable.

## Steps

1. **Pick the URL.** Use an `http://` or `https://` URL for a local dev server or public page. Pages behind authentication are not supported unless accessible without login; say so when a target page requires signing in.
2. **Pick the anchor.** Prefer `--insert-before-text` with the heading of the section that should end up below the new one. An "after" text anchor climbs to the biggest wrapper whose text starts with that heading, which can swallow later sections. Use `--insert-before` or `--insert-after` with a CSS selector when no heading fits.
3. **Match the user's view** when comparing against their own browser. Headless Chromium starts at 1440x900 with no saved UI state, so apps open with their defaults (drawers open, default sidebar). Ask for or read their window size and pass `--viewport`. Pass `--click` with Playwright selectors (for example `'button[aria-label="Collapse"]'`) to put panels in the state they use. Find selectors by inspecting the page's buttons and their `aria-label` attributes if needed.
4. **Run it and look at the PNG** with your file or image viewer. If stderr says `placeholder anchor not found`, the heading did not render headless. Pick the nearest heading that did render, and report the actual placement.
5. **Report** the output image paths (for example as `file://` links), plus anything that differs between the desktop and mobile placement. State plainly that the existing layout is generated from the page, and that the placeholder's position, size, label and tiles were your choices, not a render of the real component.

## Limits

- Sections that only render for signed-in users, or that fail in a headless browser, are missing from the image.
- Labels clipped by their own containers can appear cut off.
- App-shell pages (fixed panes, inner scroll areas) work: content scrolled out of a pane is clipped and anything covered by another layer on the first screen is dropped. Covered content below the first screen is not checked.
- Dark themes come out light. The wireframe ignores page colors.
- Playwright is resolved from `WIREFRAME_PLAYWRIGHT_FROM` or `PLAYWRIGHT_PATH` (directory, `package.json`, or module entrypoint), then `node_modules` walking up from the working directory, the script's directory, and `NODE_PATH`.
