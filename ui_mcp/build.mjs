import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import * as esbuild from "esbuild";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(__dirname, "..");
const distDir = path.join(__dirname, "dist");
const logoAssetPath = path.join(rootDir, "assets", "hud_logo.png");
fs.mkdirSync(distDir, { recursive: true });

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

const cssRes = await esbuild.build({
  entryPoints: [path.join(__dirname, "src", "styles.css")],
  bundle: true,
  minify: true,
  write: false,
});
const minCss = cssRes.outputFiles[0].text;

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

if (!fs.existsSync(logoAssetPath)) {
  console.warn(`Warning: plugin logo asset not found at ${logoAssetPath}`);
}

const mcpKb = (Buffer.byteLength(mcpHtml, "utf8") / 1024).toFixed(1);
console.log(`Built MCP App HTML: ${mcpOutPath} (${mcpKb} KB)`);
