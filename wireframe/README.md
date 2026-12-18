# wireframe

A Node CLI and agent skill that renders live web pages as gray-box wireframe PNGs with proposed placeholders.

Use this to capture the layout of any local or public web page and show where a new section belongs.

- **You want full-color, pixel-accurate browser screenshots:** use [Playwright](https://playwright.dev) directly.
- **You are a coding agent:** read [SKILL.md](SKILL.md) instead.

## Install and run

Requires Node 18.3 or newer and a Playwright Chromium install.

```bash
npm install                                                          # install Playwright dependency
npx playwright install chromium                                      # download headless Chromium
node scripts/wireframe.mjs http://localhost:3000 --label "New row"   # render a desktop wireframe PNG
```

> [!NOTE]
> Point `WIREFRAME_PLAYWRIGHT_FROM` or `PLAYWRIGHT_PATH` at an existing project directory, `package.json`, or module entrypoint to reuse Playwright.

## Configure viewport and placeholders

Choose viewport dimensions, pre-capture clicks, and where a dashed placeholder box appears.

| Flag | What it controls |
| --- | --- |
| **Capture and layout** |  |
| `--mobile` | 390x844 touch viewport instead of 1440x900 desktop |
| `--viewport <W>x<H>` | Explicit viewport size overriding desktop and mobile defaults |
| `--click "<css>"` | Click matching element before capture; repeatable |
| `--keep-text` | Render readable body copy instead of gray bars |
| `--out <file.png>` | Output file path (default uses `WIREFRAME_OUT_DIR` or temp dir) |
| **Placeholder** |  |
| `--insert-before-text "<heading>"` | Insert placeholder before section matching heading text |
| `--insert-before` / `--insert-after` | Insert placeholder relative to a CSS selector |
| `--label "<text>"` | Placeholder heading label (default `NEW SECTION`) |
| `--height <px>` | Placeholder height in pixels (default 260) |
| `--tiles <n>` | Card tiles inside the placeholder (default 0) |

## Files and tests

The CLI script, test suite, package manifest, and agent instructions live in this folder.

| Path | Purpose |
| --- | --- |
| `scripts/wireframe.mjs` | CLI entrypoint and browser wireframe renderer |
| `scripts/wireframe.test.mjs` | Unit and local HTTP Playwright smoke tests |
| [SKILL.md](SKILL.md) | Agent workflow instructions and option reference |
| `package.json` | Package metadata, bin entry, and test script |
| [LICENSE](LICENSE) | MIT license terms |

```bash
npm test                            # run CLI unit and browser tests
node scripts/wireframe.mjs --help   # print all flags and defaults
```

<!-- Built by noslop from README.noslop.json. Edit the plan, then run: readme build README.noslop.json -->
