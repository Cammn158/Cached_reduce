import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import * as esbuild from "esbuild";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(__dirname, "..");
const staticDir = path.join(rootDir, "static");
const distDir = path.join(__dirname, "dist");
fs.mkdirSync(distDir, { recursive: true });
fs.mkdirSync(staticDir, { recursive: true });

const commonJsOpts = {
  bundle: true,
  minify: true,
  format: "esm",
  target: ["es2022"],
  jsx: "automatic",
  jsxImportSource: "preact",
  loader: { ".js": "jsx", ".jsx": "jsx" },
  write: false,
};

// 1. Minify CSS once via esbuild.
const cssRes = await esbuild.build({
  entryPoints: [path.join(__dirname, "src", "styles.css")],
  bundle: true,
  minify: true,
  write: false,
});
const minCss = cssRes.outputFiles[0].text;

// 2. Build single-file MCP App bundle (includes @modelcontextprotocol/ext-apps + Preact + Lucide + uPlot).
const mcpJsRes = await esbuild.build({
  ...commonJsOpts,
  entryPoints: [path.join(__dirname, "entry.js")],
});
const safeMcpJs = mcpJsRes.outputFiles[0].text.replace(/<\/script>/gi, "<\\/script>");

const mcpHtml =
  `<!doctype html><html lang="vi"><head><meta charset="utf-8">` +
  `<meta name="viewport" content="width=device-width,initial-scale=1">` +
  `<title>KenShield Defender</title><style>${minCss}</style></head>` +
  `<body><div id="root"></div><script type="module">${safeMcpJs}</script></body></html>`;

const mcpOutPath = path.join(distDir, "app.html");
fs.writeFileSync(mcpOutPath, mcpHtml, "utf8");

// 3. Build shared Standalone Web HUD bundle (Preact + Lucide + uPlot without MCP ext-apps overhead).
const webJsRes = await esbuild.build({
  ...commonJsOpts,
  entryPoints: [path.join(__dirname, "src", "web_entry.jsx")],
});
const webJs = webJsRes.outputFiles[0].text;

fs.writeFileSync(path.join(staticDir, "styles.css"), minCss, "utf8");
fs.writeFileSync(path.join(staticDir, "bundle.js"), webJs, "utf8");

// Standalone index.html keeps hud_logo.png icon + btnShutdownHud anchor for backward E2E compatibility.
const webHtml =
  `<!doctype html><html lang="vi"><head><meta charset="utf-8">` +
  `<meta name="viewport" content="width=device-width,initial-scale=1">` +
  `<title>KenShield Defender</title>` +
  `<link rel="icon" type="image/png" href="/static/hud_logo.png">` +
  `<link rel="stylesheet" href="/static/styles.css"></head>` +
  `<body><div id="root" data-shutdown-anchor="btnShutdownHud"></div>` +
  `<script type="module" src="/static/bundle.js"></script></body></html>\n`;

fs.writeFileSync(path.join(staticDir, "index.html"), webHtml, "utf8");

const mcpKb = (Buffer.byteLength(mcpHtml, "utf8") / 1024).toFixed(1);
const webKb = (Buffer.byteLength(webJs, "utf8") / 1024).toFixed(1);
console.log(`Built MCP App HTML: ${mcpOutPath} (${mcpKb} KB) | Web JS: ${webKb} KB`);
