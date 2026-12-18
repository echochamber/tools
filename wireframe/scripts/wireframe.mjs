#!/usr/bin/env node
// Render a gray-box wireframe of a live web page, optionally with a dashed
// placeholder where a proposed new section would go. See README.md.
import { existsSync, mkdirSync, readFileSync, realpathSync, statSync } from "node:fs";
import { createRequire } from "node:module";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { parseArgs } from "node:util";

const PLAYWRIGHT_PACKAGES = ["playwright", "playwright-core", "@playwright/test"];
const PLAYWRIGHT_INSTALL_HINT =
  "Playwright not found. Install it with:\n  npm install && npx playwright install chromium\nOr set WIREFRAME_PLAYWRIGHT_FROM / PLAYWRIGHT_PATH to a directory, package.json, or Playwright module.";

export const USAGE = `usage: wireframe <url> [options]

options:
  -h, --help                    show this help and exit
  --out <file.png>              output PNG path (default: $WIREFRAME_OUT_DIR or OS tmpdir)
  --mobile                      use mobile viewport (390x844, touch enabled)
  --width <px>                  desktop viewport width in px (default: 1440)
  --viewport <W>x<H>            explicit viewport size (overrides --width and --mobile size)
  --click <selector>            click element before capture (repeatable)
  --insert-after <css>          insert placeholder after CSS selector
  --insert-before <css>         insert placeholder before CSS selector
  --insert-after-text <text>    insert placeholder after section matching heading text
  --insert-before-text <text>   insert placeholder before section matching heading text
  --label <text>                placeholder label (default: "NEW SECTION")
  --height <px>                 placeholder height in px (default: 260)
  --tiles <n>                   placeholder card tiles count (default: 0)
  --max-height <px>             max screenshot height in px (default: 6000)
  --wait <ms>                   settle wait after scroll in ms (default: 2500)
  --keep-text                   render real body text instead of gray bars`;

function parseIntStrict(raw, flagName, minValue) {
  if (typeof raw !== "string" || !/^\d+$/.test(raw)) {
    const kind = minValue >= 1 ? "a positive integer" : "a non-negative integer";
    throw new Error(`${flagName} must be ${kind} (got "${raw}")`);
  }
  const value = Number(raw);
  if (!Number.isSafeInteger(value) || value < minValue) {
    const kind = minValue >= 1 ? "a positive integer" : "a non-negative integer";
    throw new Error(`${flagName} must be ${kind} (got "${raw}")`);
  }
  return value;
}

function parseViewport(raw) {
  const match = /^(\d+)x(\d+)$/i.exec(raw ?? "");
  if (!match) {
    throw new Error(`--viewport must match <width>x<height> (got "${raw}")`);
  }
  const width = Number(match[1]);
  const height = Number(match[2]);
  if (!Number.isSafeInteger(width) || !Number.isSafeInteger(height) || width < 1 || height < 1) {
    throw new Error(`--viewport dimensions must be positive integers (got "${raw}")`);
  }
  return { width, height };
}

export function parseCliArgs(argv = process.argv.slice(2)) {
  let values;
  let positionals;
  try {
    ({ values, positionals } = parseArgs({
      args: argv,
      allowPositionals: true,
      options: {
        help: { type: "boolean", short: "h", default: false },
        out: { type: "string" },
        mobile: { type: "boolean", default: false },
        width: { type: "string" },
        viewport: { type: "string" },
        click: { type: "string", multiple: true, default: [] },
        "insert-after": { type: "string" },
        "insert-before": { type: "string" },
        "insert-after-text": { type: "string" },
        "insert-before-text": { type: "string" },
        label: { type: "string", default: "NEW SECTION" },
        height: { type: "string", default: "260" },
        tiles: { type: "string", default: "0" },
        "max-height": { type: "string", default: "6000" },
        wait: { type: "string", default: "2500" },
        "keep-text": { type: "boolean", default: false },
      },
    }));
  } catch (err) {
    throw new Error(err.message);
  }

  if (values.help) {
    return { help: true };
  }

  if (positionals.length === 0) {
    throw new Error("Missing required <url> argument");
  }
  if (positionals.length > 1) {
    throw new Error(`Unexpected extra positional argument: ${positionals[1]}`);
  }

  const rawUrl = positionals[0];
  let parsedUrl;
  try {
    parsedUrl = new URL(rawUrl);
  } catch {
    throw new Error(`Invalid URL: ${rawUrl}`);
  }
  if (parsedUrl.protocol !== "http:" && parsedUrl.protocol !== "https:") {
    throw new Error(
      `Unsupported URL protocol "${parsedUrl.protocol}": only http: and https: are supported`,
    );
  }

  const anchorKeys = ["insert-after", "insert-before", "insert-after-text", "insert-before-text"];
  const providedAnchors = anchorKeys.filter((k) => values[k] !== undefined);
  if (providedAnchors.length > 1) {
    const flags = providedAnchors.map((k) => `--${k}`).join(", ");
    throw new Error(`Anchor flags are mutually exclusive (got ${flags})`);
  }
  for (const key of providedAnchors) {
    if (!values[key].trim()) {
      throw new Error(`--${key} must not be empty`);
    }
  }

  if (values.out !== undefined && !values.out.trim()) {
    throw new Error("--out must not be empty");
  }

  const explicitWidth =
    values.width !== undefined ? parseIntStrict(values.width, "--width", 1) : null;
  const explicitViewport =
    values.viewport !== undefined ? parseViewport(values.viewport) : null;
  const viewport = explicitViewport
    ? explicitViewport
    : values.mobile
      ? { width: 390, height: 844 }
      : { width: explicitWidth ?? 1440, height: 900 };

  const height = parseIntStrict(values.height, "--height", 1);
  const maxHeight = parseIntStrict(values["max-height"], "--max-height", 1);
  const tiles = parseIntStrict(values.tiles, "--tiles", 0);
  const wait = parseIntStrict(values.wait, "--wait", 0);

  return {
    help: false,
    url: parsedUrl.href,
    parsedUrl,
    out: values.out,
    mobile: values.mobile,
    viewport,
    click: values.click,
    keepText: values["keep-text"],
    maxHeight,
    wait,
    placeholder: {
      afterCss: values["insert-after"],
      beforeCss: values["insert-before"],
      afterText: values["insert-after-text"],
      beforeText: values["insert-before-text"],
      label: values.label,
      height,
      tiles,
    },
  };
}

export function buildDefaultOutPath(
  url,
  { env = process.env, now = Date.now(), tmpdir = os.tmpdir() } = {},
) {
  const parsed = url instanceof URL ? url : new URL(url);
  const rawHost = parsed.hostname || "page";
  const safeHost =
    rawHost.replace(/[^a-zA-Z0-9.-]+/g, "-").replace(/^-+|-+$/g, "") || "page";
  const outDir = env.WIREFRAME_OUT_DIR?.trim() || tmpdir;
  return path.join(outDir, `wireframe-${safeHost}-${now}.png`);
}

function resolveFromPackageAnchor(pkgJsonPath) {
  const req = createRequire(pkgJsonPath);
  for (const pkg of PLAYWRIGHT_PACKAGES) {
    try {
      return req.resolve(pkg);
    } catch {
      // Try next candidate package name.
    }
  }
  if (existsSync(pkgJsonPath)) {
    try {
      const pkg = JSON.parse(readFileSync(pkgJsonPath, "utf8"));
      if (PLAYWRIGHT_PACKAGES.includes(pkg?.name)) {
        return req.resolve(".");
      }
    } catch {
      // Ignore malformed package.json and continue fallback chain.
    }
  }
  return null;
}

function resolveAtDirectoryNodeModules(dir) {
  const nmDir = path.join(dir, "node_modules");
  if (!existsSync(nmDir)) return null;
  const req = createRequire(path.join(dir, "package.json"));
  for (const pkg of PLAYWRIGHT_PACKAGES) {
    if (!existsSync(path.join(nmDir, pkg))) continue;
    try {
      return req.resolve(pkg);
    } catch {
      // Try next candidate package name.
    }
  }
  return null;
}

export function resolvePlaywright({
  env = process.env,
  cwd = process.cwd(),
  scriptUrl = import.meta.url,
  resolveStandard,
} = {}) {
  const explicit = [
    ["WIREFRAME_PLAYWRIGHT_FROM", env.WIREFRAME_PLAYWRIGHT_FROM?.trim()],
    ["PLAYWRIGHT_PATH", env.PLAYWRIGHT_PATH?.trim()],
  ].filter(([, val]) => Boolean(val));

  if (explicit.length > 0) {
    const [envName, rawTarget] = explicit[0];
    const target = path.resolve(cwd, rawTarget);
    if (!existsSync(target)) {
      throw new Error(`${envName} not found: ${target}\n${PLAYWRIGHT_INSTALL_HINT}`);
    }
    const st = statSync(target);
    if (st.isDirectory()) {
      const resolved = resolveFromPackageAnchor(path.join(target, "package.json"));
      if (resolved) return resolved;
      throw new Error(
        `Could not resolve Playwright from ${envName} directory (${target}).\n${PLAYWRIGHT_INSTALL_HINT}`,
      );
    }
    if (path.basename(target) === "package.json") {
      const resolved = resolveFromPackageAnchor(target);
      if (resolved) return resolved;
      throw new Error(
        `Could not resolve Playwright from ${envName} (${target}).\n${PLAYWRIGHT_INSTALL_HINT}`,
      );
    }
    return target;
  }

  let cur = path.resolve(cwd);
  while (true) {
    const found = resolveAtDirectoryNodeModules(cur);
    if (found) return found;
    const parent = path.dirname(cur);
    if (parent === cur) break;
    cur = parent;
  }

  const rawScriptPath = fileURLToPath(scriptUrl);
  const scriptPath = existsSync(rawScriptPath) ? realpathSync(rawScriptPath) : rawScriptPath;
  const scriptDir = path.dirname(scriptPath);
  const scriptCandidates = [scriptDir];
  if (path.basename(scriptDir) === "scripts") {
    scriptCandidates.push(path.dirname(scriptDir));
  }
  for (const dir of scriptCandidates) {
    const found = resolveAtDirectoryNodeModules(dir);
    if (found) return found;
  }

  const nodePathEntries = (env.NODE_PATH ?? "").split(path.delimiter).filter(Boolean);
  for (const entry of nodePathEntries) {
    const dir = path.resolve(cwd, entry);
    if (!existsSync(dir)) continue;
    const req = createRequire(path.join(dir, "_"));
    for (const pkg of PLAYWRIGHT_PACKAGES) {
      if (existsSync(path.join(dir, pkg))) {
        try {
          return req.resolve(`./${pkg}`);
        } catch {
          // Try next candidate package name.
        }
      }
    }
    const nested = resolveAtDirectoryNodeModules(dir);
    if (nested) return nested;
  }

  const standardResolver = resolveStandard ?? ((pkg) => createRequire(scriptUrl).resolve(pkg));
  for (const pkg of PLAYWRIGHT_PACKAGES) {
    try {
      return standardResolver(pkg);
    } catch {
      // Try next candidate package name.
    }
  }

  throw new Error(PLAYWRIGHT_INSTALL_HINT);
}

export async function main(
  argv = process.argv.slice(2),
  { env = process.env, cwd = process.cwd(), stdout = console.log, stderr = console.error } = {},
) {
  let opts;
  try {
    opts = parseCliArgs(argv);
  } catch (err) {
    stderr(err.message);
    stderr(USAGE);
    return 2;
  }

  if (opts.help) {
    stdout(USAGE);
    return 0;
  }

  let chromium;
  try {
    const pwPath = resolvePlaywright({ env, cwd, scriptUrl: import.meta.url });
    const mod = await import(pathToFileURL(pwPath).href);
    const pw = mod.chromium ? mod : mod.default;
    if (!pw?.chromium) {
      throw new Error(`Resolved Playwright module has no chromium export: ${pwPath}`);
    }
    chromium = pw.chromium;
  } catch (err) {
    stderr(err.message);
    return 1;
  }

  const out = opts.out
    ? path.resolve(cwd, opts.out)
    : buildDefaultOutPath(opts.parsedUrl, { env });
  mkdirSync(path.dirname(out), { recursive: true });

  let browser;
  try {
    browser = await chromium.launch({
      headless: true,
      args: ["--mute-audio", "--disable-audio-output"],
    });
    const context = await browser.newContext({
      viewport: opts.viewport,
      deviceScaleFactor: 2,
      isMobile: opts.mobile,
      hasTouch: opts.mobile,
      reducedMotion: "reduce",
    });
    const page = await context.newPage();
    await page.goto(opts.url, { waitUntil: "domcontentloaded", timeout: 60_000 });
    await page.waitForLoadState("networkidle", { timeout: 15_000 }).catch(() => {});

    // Scroll through so lazy rows and carousels load, capped by maxHeight and 40 steps.
    await page.evaluate(async (limit) => {
      const stepSize = 600;
      const maxSteps = 40;
      for (
        let step = 0, y = 0;
        step < maxSteps && y < Math.min(document.documentElement.scrollHeight, limit);
        step++, y += stepSize
      ) {
        window.scrollTo(0, y);
        await new Promise((r) => setTimeout(r, 150));
      }
      window.scrollTo(0, 0);
    }, opts.maxHeight);
    await page.waitForTimeout(opts.wait);

    for (const selector of opts.click) {
      try {
        await page.locator(selector).first().click({ timeout: 10_000 });
        await page.waitForTimeout(600);
      } catch (err) {
        const detail = String(err?.message ?? err).split("\n")[0];
        stderr(`warning: could not click ${selector} (${detail}); skipped`);
      }
    }
    if (opts.click.length > 0) {
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.waitForTimeout(100);
    }

    const inserted = await page.evaluate(insertPlaceholder, opts.placeholder);
    if (inserted === false) stderr("warning: placeholder anchor not found; skipped");
    await page.waitForTimeout(300);

    const contentBottom = await page.evaluate(drawWireframe, { keepText: opts.keepText });

    const fullHeight = Math.min(
      contentBottom,
      await page.evaluate(() => document.documentElement.scrollHeight),
    );
    const clipHeight = Math.max(1, Math.min(fullHeight, opts.maxHeight));
    await page.screenshot({
      path: out,
      fullPage: true,
      clip: { x: 0, y: 0, width: opts.viewport.width, height: clipHeight },
    });
    stdout(out);
    return 0;
  } catch (err) {
    stderr(err?.message ?? String(err));
    return 1;
  } finally {
    await browser?.close();
  }
}

// Serialized via page.evaluate(); must remain self-contained (no module-scope closures).

export function insertPlaceholder(p) {
  const wanted = p.afterCss || p.beforeCss || p.afterText || p.beforeText;
  if (!wanted) return null;

  const visibleMetrics = (el) => {
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden" || Number(cs.opacity) < 0.05) return null;
    const r = el.getBoundingClientRect();
    return r.width >= 2 && r.height >= 2 ? { cs, rect: r } : null;
  };

  // A heading's section is the highest ancestor whose visible text still starts with it.
  const sectionForText = (text) => {
    const needle = text.trim().toLowerCase();
    const candidates = [...document.body.querySelectorAll("h1,h2,h3,h4,h5,h6,p,span,div,a")]
      .filter((el) => el.innerText?.trim().toLowerCase() === needle)
      .filter((el) => visibleMetrics(el) !== null);
    let el = candidates[0];
    if (!el) return null;
    while (
      el.parentElement &&
      el.parentElement !== document.body &&
      el.parentElement.innerText?.trim().toLowerCase().startsWith(needle)
    ) {
      el = el.parentElement;
    }
    return el;
  };

  let anchor = null;
  if (p.afterCss || p.beforeCss) {
    try {
      anchor = document.querySelector(p.afterCss || p.beforeCss);
    } catch {
      return false;
    }
  } else {
    anchor = sectionForText(p.afterText || p.beforeText);
  }
  if (
    !anchor ||
    !anchor.parentElement ||
    anchor === document.body ||
    !document.body.contains(anchor)
  ) {
    return false;
  }

  const box = document.createElement("div");
  box.dataset.wfPlaceholder = String(p.label ?? "");
  box.dataset.wfTiles = String(p.tiles);
  box.style.cssText = `display:block;width:100%;height:${p.height}px;margin:24px 0;box-sizing:border-box;`;
  const after = Boolean(p.afterCss || p.afterText);
  anchor.parentElement.insertBefore(box, after ? anchor.nextSibling : anchor);
  return true;
}

export function drawWireframe({ keepText }) {
  const sx = window.scrollX;
  const sy = window.scrollY;
  const doc = document.documentElement;
  const W = Math.max(doc.scrollWidth, window.innerWidth);
  const H = doc.scrollHeight;
  const rectOf = (r) => ({ x: r.left + sx, y: r.top + sy, w: r.width, h: r.height });

  const metricsCache = new WeakMap();
  const metricsOf = (el) => {
    let m = metricsCache.get(el);
    if (!m) {
      m = { cs: getComputedStyle(el), rect: el.getBoundingClientRect() };
      metricsCache.set(el, m);
    }
    return m;
  };
  const visibleMetrics = (el) => {
    const m = metricsOf(el);
    if (m.cs.display === "none" || m.cs.visibility === "hidden" || Number(m.cs.opacity) < 0.05) {
      return null;
    }
    return m.rect.width >= 2 && m.rect.height >= 2 ? m : null;
  };

  // Normalize CSS Color 4 formats (oklch, lab, color()) to sRGB [r, g, b, a].
  const colorCache = new Map();
  const colorCanvas = document.createElement("canvas");
  colorCanvas.width = 1;
  colorCanvas.height = 1;
  const colorCtx = colorCanvas.getContext("2d", { willReadFrequently: true });
  const toRgba = (c) => {
    if (!c || c === "transparent") return [0, 0, 0, 0];
    const cached = colorCache.get(c);
    if (cached) return cached;
    let rgba;
    if (colorCtx) {
      colorCtx.clearRect(0, 0, 1, 1);
      colorCtx.fillStyle = "rgba(0, 0, 0, 0)";
      colorCtx.fillStyle = c;
      colorCtx.fillRect(0, 0, 1, 1);
      const d = colorCtx.getImageData(0, 0, 1, 1).data;
      rgba = [d[0], d[1], d[2], d[3]];
    } else {
      const m = /rgba?\(\s*(\d+)[\s,]+(\d+)[\s,]+(\d+)(?:[\s,/]+([\d.]+))?\s*\)/.exec(c);
      rgba = m
        ? [
            Number(m[1]),
            Number(m[2]),
            Number(m[3]),
            m[4] === undefined ? 255 : Math.round(Number(m[4]) * 255),
          ]
        : [0, 0, 0, 0];
    }
    colorCache.set(c, rgba);
    return rgba;
  };
  const transparent = (c) => toRgba(c)[3] === 0;
  const near = (c) => {
    const [r, g, b, a] = toRgba(c);
    return a > 0 && r >= 240 && g >= 240 && b >= 240;
  };
  const label = (el) =>
    (el.innerText || el.getAttribute("aria-label") || "").trim().split("\n")[0].slice(0, 40);

  const intersect = (a, b) => {
    const x = Math.max(a.x, b.x);
    const y = Math.max(a.y, b.y);
    return {
      x,
      y,
      w: Math.max(0, Math.min(a.x + a.w, b.x + b.w) - x),
      h: Math.max(0, Math.min(a.y + a.h, b.y + b.h) - y),
    };
  };
  const clipCache = new Map();
  // Visible area left by ancestors that clip overflow (scroll panes in app shells).
  const clipFor = (el) => {
    if (!el || el === document.body || el === document.documentElement) return null;
    if (clipCache.has(el)) return clipCache.get(el);
    let clip = clipFor(el.parentElement);
    const { cs, rect } = metricsOf(el);
    if (cs.overflowX !== "visible" || cs.overflowY !== "visible") {
      const own = rectOf(rect);
      clip = clip ? intersect(clip, own) : own;
    }
    clipCache.set(el, clip);
    return clip;
  };
  const clipped = (r, el) => {
    const c = clipFor(el);
    if (!c) return r;
    const i = intersect(r, c);
    return i.w < 2 || i.h < 2 ? null : { ...r, ...i };
  };

  // Skip things covered by another layer (drawers, modals, app-shell panes). Only the first
  // screen is hit-tested: scrolling to test lower content misplaces sticky and fixed elements.
  const shown = (el, r) => {
    const cy = r.y + r.h / 2;
    const vy = cy - sy;
    if (vy < 0 || vy >= window.innerHeight) return true;
    const points = [
      [r.x + r.w / 2 - sx, vy],
      [r.x + Math.min(6, r.w / 4) - sx, vy],
      [r.x + r.w - Math.min(6, r.w / 4) - sx, vy],
    ].filter(([vx]) => vx >= 0 && vx < window.innerWidth);
    if (points.length === 0) return true;
    return points.some(([vx, py]) => {
      const hit = document.elementFromPoint(vx, py);
      return hit && (el.contains(hit) || hit.contains(el));
    });
  };

  const panels = [];
  const images = [];
  const headings = [];
  const controls = [];
  const placeholders = [];
  const labelled = new Set();

  for (const el of document.body.querySelectorAll("*")) {
    const isPlaceholder = el.hasAttribute("data-wf-placeholder");
    const m = visibleMetrics(el);
    if (!m) continue;
    const r = clipped(rectOf(m.rect), el.parentElement);
    if (!r) continue;
    if (!isPlaceholder && !shown(el, r)) continue;
    const tag = el.tagName.toUpperCase();
    const cs = m.cs;

    if (isPlaceholder) {
      placeholders.push({
        ...r,
        label: el.getAttribute("data-wf-placeholder") ?? "",
        tiles: Number(el.dataset.wfTiles),
      });
      continue;
    }
    if (
      ["IMG", "PICTURE", "VIDEO", "CANVAS", "IFRAME"].includes(tag) ||
      (tag === "SVG" && !el.parentElement.closest("svg"))
    ) {
      if (tag === "IMG" && el.closest("picture")) continue;
      images.push({ ...r, icon: r.w < 40 || r.h < 40 });
      continue;
    }
    if (/^H[1-6]$/.test(tag)) {
      headings.push({ ...r, text: label(el), size: cs.fontSize });
      labelled.add(el);
      continue;
    }
    const isControl =
      tag === "BUTTON" ||
      tag === "SELECT" ||
      tag === "TEXTAREA" ||
      (tag === "INPUT" && !["hidden", "checkbox", "radio"].includes(el.type)) ||
      el.getAttribute("role") === "button" ||
      el.getAttribute("role") === "tab";
    if (isControl && r.w < W * 0.6) {
      controls.push({ ...r, text: label(el) || el.placeholder || "" });
      labelled.add(el);
      continue;
    }
    const bordered =
      ["Top", "Right", "Bottom", "Left"].filter(
        (s) => parseFloat(cs[`border${s}Width`]) > 0 && !transparent(cs[`border${s}Color`]),
      ).length >= 3;
    const filled = !transparent(cs.backgroundColor) && !near(cs.backgroundColor);
    const shadowed = cs.boxShadow && cs.boxShadow !== "none";
    if ((bordered || filled || shadowed) && r.w > 30 && r.h > 20) {
      panels.push({ ...r, filled, radius: cs.borderRadius });
    }
  }

  const bars = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const text = node.textContent.trim();
    if (!text) continue;
    const parent = node.parentElement;
    if (!parent || parent.closest("script,style,noscript,svg,[data-wf-placeholder]")) continue;
    let insideLabelled = false;
    for (let cur = parent; cur && cur !== document.body; cur = cur.parentElement) {
      if (labelled.has(cur)) {
        insideLabelled = true;
        break;
      }
    }
    if (insideLabelled) continue;
    const m = visibleMetrics(parent);
    if (!m) continue;
    const fontSize = parseFloat(m.cs.fontSize) || 14;
    const range = document.createRange();
    range.selectNodeContents(node);
    if (keepText) {
      const cr = range.getBoundingClientRect();
      if (cr.width < 2 || cr.height < 2) continue;
      const r = clipped(rectOf(cr), parent);
      if (!r || !shown(parent, r)) continue;
      bars.push({ ...r, fontSize, text });
    } else {
      for (const cr of range.getClientRects()) {
        if (cr.width < 2 || cr.height < 2) continue;
        const r = clipped(rectOf(cr), parent);
        if (!r || !shown(parent, r)) continue;
        bars.push({ ...r, fontSize, text: null });
      }
    }
  }

  let maxBottom = 0;
  for (const list of [panels, images, headings, controls, placeholders, bars]) {
    for (const b of list) {
      const bottom = b.y + b.h;
      if (bottom > maxBottom) maxBottom = bottom;
    }
  }
  const contentBottom = Math.ceil(maxBottom + 16);

  const SVG_NS = "http://www.w3.org/2000/svg";
  const overlay = document.createElement("div");
  overlay.dataset.wfOverlay = "true";
  overlay.style.cssText = `position:absolute;left:0;top:0;width:${W}px;height:${Math.max(H, contentBottom)}px;background:#fff;z-index:2147483647;overflow:hidden;font-family:ui-sans-serif,system-ui,sans-serif;`;
  const add = (css, text) => {
    const d = document.createElement("div");
    d.style.cssText = `position:absolute;box-sizing:border-box;${css}`;
    if (text) d.textContent = text;
    overlay.appendChild(d);
    return d;
  };
  const pos = (b) => `left:${b.x}px;top:${b.y}px;width:${b.w}px;height:${b.h}px;`;

  for (const p of panels) {
    add(
      `${pos(p)}border:1px solid #c9cdd3;border-radius:${p.radius || "4px"};background:${p.filled ? "#f4f5f7" : "transparent"};`,
    );
  }
  for (const i of images) {
    if (i.icon) {
      add(`${pos(i)}background:#c3c7cd;border-radius:3px;`);
    } else {
      const d = add(`${pos(i)}background:#e3e5e8;border:1px solid #b9bec5;`);
      const svg = document.createElementNS(SVG_NS, "svg");
      svg.setAttribute("width", "100%");
      svg.setAttribute("height", "100%");
      svg.setAttribute("preserveAspectRatio", "none");
      svg.setAttribute("viewBox", "0 0 10 10");
      svg.style.cssText = "position:absolute;inset:0;display:block;";
      for (const [x1, y1, x2, y2] of [
        [0, 0, 10, 10],
        [10, 0, 0, 10],
      ]) {
        const line = document.createElementNS(SVG_NS, "line");
        line.setAttribute("x1", String(x1));
        line.setAttribute("y1", String(y1));
        line.setAttribute("x2", String(x2));
        line.setAttribute("y2", String(y2));
        line.setAttribute("stroke", "#b9bec5");
        line.setAttribute("stroke-width", "1");
        line.setAttribute("vector-effect", "non-scaling-stroke");
        svg.appendChild(line);
      }
      d.appendChild(svg);
    }
  }
  for (const b of bars) {
    if (b.text) {
      add(
        `${pos(b)}color:#555;font-size:${b.fontSize}px;line-height:normal;white-space:normal;overflow:hidden;`,
        b.text,
      );
    } else {
      const barH = Math.max(4, Math.round(b.fontSize * 0.55));
      add(
        `left:${b.x}px;top:${b.y + (b.h - barH) / 2}px;width:${b.w}px;height:${barH}px;background:#d5d8dc;border-radius:2px;`,
      );
    }
  }
  for (const c of controls) {
    add(
      `${pos(c)}border:1.5px solid #8a9099;border-radius:6px;background:#fff;color:#4a5058;font-size:12px;display:flex;align-items:center;justify-content:center;overflow:hidden;white-space:nowrap;padding:0 4px;`,
      c.text,
    );
  }
  for (const h of headings) {
    add(
      `${pos(h)}color:#1f2328;font-weight:700;font-size:${h.size};line-height:${h.h}px;white-space:nowrap;overflow:visible;`,
      h.text,
    );
  }
  for (const p of placeholders) {
    const d = add(
      `${pos(p)}border:2.5px dashed #2563eb;border-radius:8px;background:rgba(37,99,235,0.06);`,
    );
    const tag = document.createElement("div");
    tag.style.cssText =
      "position:absolute;left:12px;top:10px;font:700 15px ui-sans-serif,system-ui;color:#1d4ed8;";
    tag.textContent = p.label ? `NEW: ${p.label}` : "NEW";
    d.appendChild(tag);
    const n = p.tiles;
    if (n > 0) {
      const pad = 12;
      const top = 42;
      const gap = 10;
      const tileW = Math.max(0, (p.w - pad * 2 - gap * (n - 1)) / n);
      const tileH = Math.max(0, p.h - top - pad);
      if (tileW >= 1 && tileH >= 1) {
        const imgH = Math.max(0, Math.round(tileH * 0.6));
        for (let i = 0; i < n; i++) {
          const t = document.createElement("div");
          t.style.cssText = `position:absolute;left:${pad + i * (tileW + gap)}px;top:${top}px;width:${tileW}px;height:${tileH}px;border:1.5px solid #93b4f5;border-radius:6px;background:#fff;overflow:hidden;box-sizing:border-box;`;
          const imgBar = document.createElement("div");
          imgBar.style.cssText = `position:absolute;left:8px;right:8px;top:8px;height:${imgH}px;background:#dbe6fd;`;
          const line1 = document.createElement("div");
          line1.style.cssText = `position:absolute;left:8px;top:${imgH + 16}px;width:45%;height:7px;background:#93b4f5;border-radius:2px;`;
          const line2 = document.createElement("div");
          line2.style.cssText = `position:absolute;left:8px;top:${imgH + 30}px;width:30%;height:7px;background:#c7d7fb;border-radius:2px;`;
          t.append(imgBar, line1, line2);
          d.appendChild(t);
        }
      }
    }
  }

  // Isolate the overlay from positioned/transformed bodies and top-layer <dialog> elements.
  const resetProps = [
    ["margin", "0"],
    ["padding", "0"],
    ["position", "static"],
    ["transform", "none"],
    ["overflow", "visible"],
    ["width", "auto"],
    ["height", "auto"],
    ["max-width", "none"],
  ];
  for (const el of [document.documentElement, document.body]) {
    for (const [prop, val] of resetProps) {
      el.style.setProperty(prop, val, "important");
    }
  }
  document.body.replaceChildren(overlay);
  return contentBottom;
}

let isMain = false;
if (process.argv[1]) {
  try {
    isMain = pathToFileURL(realpathSync(process.argv[1])).href === import.meta.url;
  } catch {
    isMain = false;
  }
}
if (isMain) {
  process.exitCode = await main(process.argv.slice(2));
}
