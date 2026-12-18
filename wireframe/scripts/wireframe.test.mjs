import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import {
  mkdirSync,
  mkdtempSync,
  readFileSync,
  realpathSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  buildDefaultOutPath,
  drawWireframe,
  insertPlaceholder,
  main,
  parseCliArgs,
  resolvePlaywright,
} from "./wireframe.mjs";

const SCRIPT_PATH = fileURLToPath(new URL("./wireframe.mjs", import.meta.url));
const PNG_SIGNATURE = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

function makeTempDir(t, prefix = "wf-test-") {
  const dir = realpathSync(mkdtempSync(path.join(os.tmpdir(), prefix)));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function writeFakePkg(rootDir, pkgName, entryFile = "index.js") {
  const pkgDir = path.join(rootDir, pkgName);
  mkdirSync(pkgDir, { recursive: true });
  writeFileSync(
    path.join(pkgDir, "package.json"),
    JSON.stringify({ name: pkgName, main: entryFile }),
  );
  const fullEntry = path.join(pkgDir, entryFile);
  mkdirSync(path.dirname(fullEntry), { recursive: true });
  writeFileSync(fullEntry, "export const chromium = { async launch() { throw new Error('fake'); } };\n");
  return fullEntry;
}

test("parseCliArgs handles --help and -h without requiring a URL", () => {
  assert.deepEqual(parseCliArgs(["--help"]), { help: true });
  assert.deepEqual(parseCliArgs(["-h"]), { help: true });
});

test("parseCliArgs validates URL requirement, extra positionals, and http/https schemes", () => {
  assert.throws(() => parseCliArgs([]), /Missing required <url>/);
  assert.throws(
    () => parseCliArgs(["https://example.com", "https://extra.example"]),
    /Unexpected extra positional/,
  );
  assert.throws(() => parseCliArgs(["not a url"]), /Invalid URL/);
  assert.throws(() => parseCliArgs(["file:///etc/passwd"]), /Unsupported URL protocol/);
  assert.throws(() => parseCliArgs(["ftp://example.com/file"]), /Unsupported URL protocol/);
  assert.throws(() => parseCliArgs(["javascript:alert(1)"]), /Unsupported URL protocol/);

  const parsed = parseCliArgs(["https://example.com/cards?x=1"]);
  assert.equal(parsed.help, false);
  assert.equal(parsed.url, "https://example.com/cards?x=1");
  assert.deepEqual(parsed.viewport, { width: 1440, height: 900 });
});

test("parseCliArgs validates viewport, numeric bounds, anchor mutex, and empty label", () => {
  assert.deepEqual(parseCliArgs(["http://localhost:3000", "--mobile"]).viewport, {
    width: 390,
    height: 844,
  });
  assert.deepEqual(parseCliArgs(["http://localhost:3000", "--width", "1280"]).viewport, {
    width: 1280,
    height: 900,
  });
  assert.deepEqual(
    parseCliArgs(["http://localhost:3000", "--mobile", "--width", "1280", "--viewport", "1915X990"])
      .viewport,
    { width: 1915, height: 990 },
  );

  for (const badViewport of ["1440", "abcx900", "0x900", "1440x0", "-10x20", ""]) {
    assert.throws(
      () => parseCliArgs(["http://localhost:3000", "--viewport", badViewport]),
      /--viewport/,
    );
  }

  for (const flag of ["--width", "--height", "--max-height"]) {
    for (const bad of ["0", "-5", "10.5", "10px", "abc", ""]) {
      assert.throws(() => parseCliArgs(["http://localhost:3000", flag, bad]), new RegExp(flag));
    }
  }

  for (const flag of ["--tiles", "--wait"]) {
    const okZero = parseCliArgs(["http://localhost:3000", flag, "0"]);
    assert.equal(flag === "--tiles" ? okZero.placeholder.tiles : okZero.wait, 0);
    for (const bad of ["-1", "1.5", "abc", ""]) {
      assert.throws(() => parseCliArgs(["http://localhost:3000", flag, bad]), new RegExp(flag));
    }
  }

  assert.throws(
    () =>
      parseCliArgs([
        "http://localhost:3000",
        "--insert-before",
        "h2",
        "--insert-after-text",
        "Details",
      ]),
    /mutually exclusive/,
  );
  assert.throws(
    () => parseCliArgs(["http://localhost:3000", "--insert-before", "  "]),
    /must not be empty/,
  );

  const emptyLabel = parseCliArgs([
    "http://localhost:3000",
    "--insert-before",
    "section",
    "--label",
    "",
    "--click",
    "button.one",
    "--click",
    "button.two",
    "--keep-text",
  ]);
  assert.equal(emptyLabel.placeholder.label, "");
  assert.deepEqual(emptyLabel.click, ["button.one", "button.two"]);
  assert.equal(emptyLabel.keepText, true);
});

test("buildDefaultOutPath sanitizes IPv6/non-alnum hostnames and respects WIREFRAME_OUT_DIR", () => {
  const customOut = buildDefaultOutPath("http://[::1]:3000/test", {
    env: { WIREFRAME_OUT_DIR: "/tmp/wf-custom" },
    now: 12345,
    tmpdir: "/tmp/fallback",
  });
  assert.equal(customOut, path.join("/tmp/wf-custom", "wireframe-1-12345.png"));

  const ipv6Long = buildDefaultOutPath("http://[2001:db8::1]/", {
    env: {},
    now: 99,
    tmpdir: "/tmp/fallback",
  });
  assert.equal(ipv6Long, path.join("/tmp/fallback", "wireframe-2001-db8-1-99.png"));

  const normal = buildDefaultOutPath("https://example.com/a", {
    env: { WIREFRAME_OUT_DIR: "   " },
    now: 42,
    tmpdir: "/tmp/fallback",
  });
  assert.equal(normal, path.join("/tmp/fallback", "wireframe-example.com-42.png"));
});

test("resolvePlaywright honors env override forms, cwd walk-up, script dir, and NODE_PATH", (t) => {
  const root = makeTempDir(t);
  const emptyCwd = path.join(root, "empty-cwd");
  mkdirSync(emptyCwd, { recursive: true });
  const fakeScriptUrl = pathToFileURL(path.join(root, "tool/scripts/wireframe.mjs")).href;

  // 1a. Directory containing package.json + node_modules
  const projDir = path.join(root, "proj-dir");
  mkdirSync(projDir, { recursive: true });
  writeFileSync(path.join(projDir, "package.json"), JSON.stringify({ name: "proj-dir" }));
  const projEntry = writeFakePkg(path.join(projDir, "node_modules"), "@playwright/test");
  assert.equal(
    resolvePlaywright({
      env: { WIREFRAME_PLAYWRIGHT_FROM: projDir },
      cwd: emptyCwd,
      scriptUrl: fakeScriptUrl,
      resolveStandard: () => {
        throw new Error("skip");
      },
    }),
    projEntry,
  );

  // 1b. Explicit package.json path via PLAYWRIGHT_PATH
  const pkgJsonPath = path.join(projDir, "package.json");
  assert.equal(
    resolvePlaywright({
      env: { PLAYWRIGHT_PATH: pkgJsonPath },
      cwd: emptyCwd,
      scriptUrl: fakeScriptUrl,
      resolveStandard: () => {
        throw new Error("skip");
      },
    }),
    projEntry,
  );

  // 1c. Direct Playwright package directory itself
  const directPkgDir = path.join(root, "direct-pkg-dir");
  const directPkgEntry = writeFakePkg(root, "direct-pkg-dir", "main.mjs");
  writeFileSync(
    path.join(directPkgDir, "package.json"),
    JSON.stringify({ name: "playwright", main: "main.mjs" }),
  );
  assert.equal(
    resolvePlaywright({
      env: { WIREFRAME_PLAYWRIGHT_FROM: directPkgDir },
      cwd: emptyCwd,
      scriptUrl: fakeScriptUrl,
      resolveStandard: () => {
        throw new Error("skip");
      },
    }),
    directPkgEntry,
  );

  // 1d. Direct module entrypoint file
  const directFile = path.join(root, "direct-pw.mjs");
  writeFileSync(directFile, "export const chromium = {};\n");
  assert.equal(
    resolvePlaywright({
      env: { WIREFRAME_PLAYWRIGHT_FROM: directFile, PLAYWRIGHT_PATH: pkgJsonPath },
      cwd: emptyCwd,
      scriptUrl: fakeScriptUrl,
      resolveStandard: () => {
        throw new Error("skip");
      },
    }),
    directFile,
  );

  // 1e. Missing explicit path fails with install instructions
  assert.throws(
    () =>
      resolvePlaywright({
        env: { WIREFRAME_PLAYWRIGHT_FROM: path.join(root, "missing") },
        cwd: emptyCwd,
        scriptUrl: fakeScriptUrl,
        resolveStandard: () => {
          throw new Error("skip");
        },
      }),
    /npm install && npx playwright install chromium/,
  );

  // 2. Walk up from cwd checking playwright, playwright-core, @playwright/test
  const ancestor = path.join(root, "workspace");
  const child = path.join(ancestor, "apps/web");
  mkdirSync(child, { recursive: true });
  writeFakePkg(path.join(ancestor, "node_modules"), "playwright");
  const childTestEntry = writeFakePkg(path.join(child, "node_modules"), "@playwright/test");
  assert.equal(
    resolvePlaywright({
      env: {},
      cwd: child,
      scriptUrl: fakeScriptUrl,
      resolveStandard: () => {
        throw new Error("skip");
      },
    }),
    childTestEntry,
  );

  // Same level prefers playwright over playwright-core
  const sameLevel = path.join(root, "same-level");
  writeFakePkg(path.join(sameLevel, "node_modules"), "playwright-core");
  const pwEntry = writeFakePkg(path.join(sameLevel, "node_modules"), "playwright");
  assert.equal(
    resolvePlaywright({
      env: {},
      cwd: sameLevel,
      scriptUrl: fakeScriptUrl,
      resolveStandard: () => {
        throw new Error("skip");
      },
    }),
    pwEntry,
  );

  // 3. Script's own directory / package root node_modules
  const toolRoot = path.join(root, "tool");
  const toolEntry = writeFakePkg(path.join(toolRoot, "node_modules"), "playwright-core");
  assert.equal(
    resolvePlaywright({
      env: {},
      cwd: emptyCwd,
      scriptUrl: fakeScriptUrl,
      resolveStandard: () => {
        throw new Error("skip");
      },
    }),
    toolEntry,
  );

  // 4. NODE_PATH fallback when steps 1-3 do not match
  const npDir = path.join(root, "node-path-lib");
  const npEntry = writeFakePkg(npDir, "playwright");
  const unrelatedScriptUrl = pathToFileURL(path.join(root, "elsewhere/scripts/wireframe.mjs")).href;
  assert.equal(
    resolvePlaywright({
      env: { NODE_PATH: npDir },
      cwd: emptyCwd,
      scriptUrl: unrelatedScriptUrl,
      resolveStandard: () => {
        throw new Error("skip");
      },
    }),
    npEntry,
  );

  // 5. None found throws actionable install instructions
  assert.throws(
    () =>
      resolvePlaywright({
        env: {},
        cwd: emptyCwd,
        scriptUrl: unrelatedScriptUrl,
        resolveStandard: () => {
          throw new Error("not found");
        },
      }),
    /npm install && npx playwright install chromium/,
  );
});

test("main handles --help, invalid CLI args (lazily before Playwright), and missing Playwright", async (t) => {
  const emptyCwd = makeTempDir(t);
  const out = [];
  const err = [];

  const helpCode = await main(["--help"], {
    env: {},
    cwd: emptyCwd,
    stdout: (m) => out.push(m),
    stderr: (m) => err.push(m),
  });
  assert.equal(helpCode, 0);
  assert.match(out.join("\n"), /usage: wireframe/);
  assert.equal(err.length, 0);

  const badFlagCode = await main(["--definitely-unknown"], {
    env: {},
    cwd: emptyCwd,
    stdout: () => {},
    stderr: (m) => err.push(m),
  });
  assert.equal(badFlagCode, 2);

  const badSchemeCode = await main(["file:///etc/passwd"], {
    env: {},
    cwd: emptyCwd,
    stdout: () => {},
    stderr: (m) => err.push(m),
  });
  assert.equal(badSchemeCode, 2);
  assert.match(err.join("\n"), /Unsupported URL protocol/);

  const missingPwErr = [];
  const missingPwCode = await main(["http://localhost:3000"], {
    env: {},
    cwd: emptyCwd,
    stdout: () => {},
    stderr: (m) => missingPwErr.push(m),
  });
  assert.equal(missingPwCode, 1);
  assert.match(missingPwErr.join("\n"), /npm install && npx playwright install chromium/);
});

test("CLI runs when invoked directly or through a symlink via realpathSync isMain guard", (t) => {
  const dir = makeTempDir(t);
  const linkPath = path.join(dir, "wireframe-cli");
  symlinkSync(SCRIPT_PATH, linkPath);
  const out = execFileSync(process.execPath, [linkPath, "--help"], { encoding: "utf8" });
  assert.match(out, /usage: wireframe/);
});

test("Playwright smoke test: CLI PNG output, --keep-text, positioned body, <dialog>, Trusted Types, and scroll reset", async (t) => {
  let chromium;
  try {
    const pwPath = resolvePlaywright({ scriptUrl: pathToFileURL(SCRIPT_PATH).href });
    const mod = await import(pathToFileURL(pwPath).href);
    const pw = mod.chromium ? mod : mod.default;
    chromium = pw?.chromium;
  } catch {
    t.skip("Playwright package is not available");
    return;
  }

  let browser;
  try {
    browser = await chromium.launch({
      headless: true,
      args: ["--mute-audio", "--disable-audio-output"],
    });
  } catch (err) {
    t.skip(`Chromium executable unavailable: ${err.message}`);
    return;
  }

  const server = http.createServer((req, res) => {
    const reqUrl = new URL(req.url, "http://127.0.0.1");
    if (reqUrl.pathname === "/standard") {
      res.writeHead(200, {
        "Content-Type": "text/html; charset=utf-8",
        "Content-Security-Policy": "require-trusted-types-for 'script'",
      });
      res.end(`<!doctype html>
        <html>
          <body style="margin:0;padding:24px;font-family:sans-serif">
            <h1>Catalog</h1>
            <button id="filter-btn" type="button">Filter</button>
            <p id="wrapped" style="width:140px;font-size:14px;line-height:1.4">
              This paragraph has plenty of words so that it wraps onto multiple lines inside a narrow column.
            </p>
            <div id="colored-panel" style="width:220px;height:60px;background:oklch(0.82 0.1 240);border:1px solid oklch(0.6 0.1 240)">
              Blue panel
            </div>
            <div id="near-white-panel" style="width:220px;height:60px;background:oklch(0.995 0 0)">
              Near white
            </div>
            <svg width="100" height="80" viewBox="0 0 100 80"><rect width="100" height="80" fill="#888"/></svg>
            <h2 style="opacity:0">Other Items</h2>
            <div style="visibility:hidden"><h2>Other Items</h2></div>
            <section id="other">
              <h2>Other Items</h2>
              <p>Section below placeholder</p>
            </section>
          </body>
        </html>`);
      return;
    }

    if (reqUrl.pathname === "/positioned-dialog") {
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      res.end(`<!doctype html>
        <html>
          <head>
            <style>
              html, body {
                margin: 48px;
                padding: 24px;
                position: relative;
                transform: translateX(12px);
                overflow: hidden;
                height: 200px;
              }
              #bg-covered {
                position: fixed;
                inset: 0;
                padding: 40px;
                background: #eee;
              }
              dialog {
                width: 320px;
                padding: 20px;
                border: 2px solid #333;
                background: #fff;
              }
            </style>
          </head>
          <body>
            <div id="bg-covered"><span id="covered-label">Covered background</span></div>
            <dialog id="modal">
              <h2>Confirm Action</h2>
              <p>Dialog content</p>
              <button type="button">Confirm</button>
            </dialog>
            <script>document.getElementById("modal").showModal();</script>
          </body>
        </html>`);
      return;
    }

    if (reqUrl.pathname === "/scrolled-click") {
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      res.end(`<!doctype html>
        <html>
          <body style="margin:0;padding:16px">
            <div id="top-panel" style="width:300px;height:80px;background:#3b82f6;color:#fff">Top Banner</div>
            <div style="height:1600px"></div>
            <button id="reveal-btn" type="button">Reveal</button>
            <div id="revealed" style="display:none;width:200px;height:50px;background:#10b981">Revealed</div>
            <script>
              document.getElementById("reveal-btn").addEventListener("click", () => {
                document.getElementById("revealed").style.display = "block";
              });
            </script>
          </body>
        </html>`);
      return;
    }

    res.writeHead(404).end("Not found");
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  const baseUrl = `http://127.0.0.1:${port}`;
  const tmpDir = makeTempDir(t);

  try {
    // 1. End-to-end CLI smoke test with --keep-text, --label "", --tiles, and Trusted Types CSP
    const standardOut = path.join(tmpDir, "nested/standard.png");
    const stdoutLines = [];
    const stderrLines = [];
    const code1 = await main(
      [
        `${baseUrl}/standard`,
        "--out",
        standardOut,
        "--insert-before-text",
        "Other Items",
        "--label",
        "",
        "--tiles",
        "3",
        "--wait",
        "0",
        "--keep-text",
      ],
      {
        stdout: (m) => stdoutLines.push(m),
        stderr: (m) => stderrLines.push(m),
      },
    );
    assert.equal(code1, 0, `stderr: ${stderrLines.join("\n")}`);
    assert.equal(stdoutLines[0], standardOut);
    const pngBytes = readFileSync(standardOut);
    assert.ok(pngBytes.length > 100);
    assert.deepEqual(pngBytes.subarray(0, 8), PNG_SIGNATURE);

    // 2. End-to-end CLI smoke test for positioned body + open modal <dialog>
    const dialogOut = path.join(tmpDir, "dialog.png");
    const code2 = await main([`${baseUrl}/positioned-dialog`, "--out", dialogOut, "--wait", "0"], {
      stdout: () => {},
      stderr: () => {},
    });
    assert.equal(code2, 0);
    assert.deepEqual(readFileSync(dialogOut).subarray(0, 8), PNG_SIGNATURE);

    // 3. End-to-end CLI smoke test for --click scrolling down then returning to (0, 0)
    const clickOut = path.join(tmpDir, "click.png");
    const code3 = await main(
      [`${baseUrl}/scrolled-click`, "--out", clickOut, "--click", "#reveal-btn", "--wait", "0"],
      { stdout: () => {}, stderr: () => {} },
    );
    assert.equal(code3, 0);
    assert.deepEqual(readFileSync(clickOut).subarray(0, 8), PNG_SIGNATURE);

    // 4. Verify DOM invariants directly with Playwright
    const context = await browser.newContext({
      viewport: { width: 1000, height: 700 },
      reducedMotion: "reduce",
    });

    // 4a. Check --keep-text wrapped-line deduplication, empty label, oklch colors, and insertPlaceholder guards
    const page1 = await context.newPage();
    await page1.goto(`${baseUrl}/standard`, { waitUntil: "domcontentloaded" });
    assert.equal(
      await page1.evaluate(insertPlaceholder, { beforeCss: "div[broken" }),
      false,
    );
    assert.equal(
      await page1.evaluate(insertPlaceholder, { beforeCss: "body" }),
      false,
    );
    assert.equal(
      await page1.evaluate(insertPlaceholder, {
        beforeText: "Other Items",
        label: "",
        height: 180,
        tiles: 3,
      }),
      true,
    );
    assert.equal(
      await page1.evaluate(() =>
        Boolean(
          document.querySelector("#other")?.previousElementSibling?.hasAttribute("data-wf-placeholder"),
        ),
      ),
      true,
    );
    await page1.evaluate(drawWireframe, { keepText: true });

    const dom1 = await page1.evaluate(() => {
      const overlay = document.querySelector("[data-wf-overlay]");
      const children = [...overlay.children];
      const wrappedMatches = children.filter((el) =>
        el.textContent.includes("This paragraph has plenty of words"),
      );
      const placeholderBox = children.find((el) => el.style.borderStyle === "dashed");
      const tiles = placeholderBox ? [...placeholderBox.children].slice(1) : [];
      const filledPanels = children.filter(
        (el) => el.style.backgroundColor === "rgb(244, 245, 247)",
      );
      const svgLine = overlay.querySelector("svg line");
      const placeholderTop = placeholderBox ? parseFloat(placeholderBox.style.top) : -1;
      const otherHeading = children.find((el) => el.textContent === "Other Items");
      const otherTop = otherHeading ? parseFloat(otherHeading.style.top) : -1;
      return {
        bodyChildCount: document.body.children.length,
        wrappedCount: wrappedMatches.length,
        wrappedWhiteSpace: wrappedMatches[0]?.style.whiteSpace,
        wrappedLineHeight: wrappedMatches[0]?.style.lineHeight,
        wrappedOverflow: wrappedMatches[0]?.style.overflow,
        hasPlaceholder: Boolean(placeholderBox),
        placeholderTag: placeholderBox?.firstElementChild?.textContent,
        placeholderBeforeVisibleOther: placeholderTop > 0 && otherTop > placeholderTop,
        tileCount: tiles.length,
        tileOverflow: tiles[0]?.style.overflow,
        filledPanelCount: filledPanels.length,
        svgVectorEffect: svgLine?.getAttribute("vector-effect"),
      };
    });
    assert.equal(dom1.bodyChildCount, 1);
    assert.equal(dom1.wrappedCount, 1);
    assert.equal(dom1.wrappedWhiteSpace, "normal");
    assert.equal(dom1.wrappedLineHeight, "normal");
    assert.equal(dom1.wrappedOverflow, "hidden");
    assert.equal(dom1.hasPlaceholder, true);
    assert.equal(dom1.placeholderTag, "NEW");
    assert.equal(dom1.placeholderBeforeVisibleOther, true);
    assert.equal(dom1.tileCount, 3);
    assert.equal(dom1.tileOverflow, "hidden");
    assert.equal(dom1.filledPanelCount, 1);
    assert.equal(dom1.svgVectorEffect, "non-scaling-stroke");

    // 4b. Check positioned body reset and top-layer <dialog> isolation
    const page2 = await context.newPage();
    await page2.goto(`${baseUrl}/positioned-dialog`, { waitUntil: "domcontentloaded" });
    await page2.evaluate(drawWireframe, { keepText: false });
    const dom2 = await page2.evaluate(() => {
      const bodyCs = getComputedStyle(document.body);
      const htmlCs = getComputedStyle(document.documentElement);
      const overlay = document.body.firstElementChild;
      const overlayRect = overlay.getBoundingClientRect();
      return {
        bodyChildCount: document.body.children.length,
        hasDialogLeft: document.querySelector("dialog") !== null,
        bodyPos: bodyCs.position,
        bodyMarginTop: bodyCs.marginTop,
        bodyTransform: bodyCs.transform,
        bodyOverflow: bodyCs.overflow,
        htmlOverflow: htmlCs.overflow,
        overlayLeft: overlayRect.left,
        overlayTop: overlayRect.top,
        hasDialogTitle: [...overlay.children].some((el) => el.textContent === "Confirm Action"),
        hasCoveredText: [...overlay.children].some((el) =>
          el.textContent.includes("Covered background"),
        ),
      };
    });
    assert.equal(dom2.bodyChildCount, 1);
    assert.equal(dom2.hasDialogLeft, false);
    assert.equal(dom2.bodyPos, "static");
    assert.equal(dom2.bodyMarginTop, "0px");
    assert.equal(dom2.bodyTransform, "none");
    assert.equal(dom2.bodyOverflow, "visible");
    assert.equal(dom2.htmlOverflow, "visible");
    assert.equal(dom2.overlayLeft, 0);
    assert.equal(dom2.overlayTop, 0);
    assert.equal(dom2.hasDialogTitle, true);
    assert.equal(dom2.hasCoveredText, false);

    // 4c. Check shown() when page is scrolled (viewport coord conversion)
    const page3 = await context.newPage();
    await page3.goto(`${baseUrl}/scrolled-click`, { waitUntil: "domcontentloaded" });
    await page3.locator("#reveal-btn").click();
    const scrollAfterClick = await page3.evaluate(() => window.scrollY);
    assert.ok(scrollAfterClick > 0, "clicking bottom button should scroll page");
    await page3.evaluate(drawWireframe, { keepText: false });
    const dom3 = await page3.evaluate(() => {
      const overlay = document.body.firstElementChild;
      const topPanelDrawn = [...overlay.children].some(
        (el) =>
          el.style.backgroundColor === "rgb(244, 245, 247)" &&
          parseFloat(el.style.top) < 50 &&
          parseFloat(el.style.height) >= 75,
      );
      return { topPanelDrawn };
    });
    assert.equal(dom3.topPanelDrawn, true);

    await context.close();
  } finally {
    await browser.close();
    server.close();
  }
});
