import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import * as esbuild from "esbuild";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(__dirname, "..");
const staticDir = path.join(rootDir, "static");
const distDir = path.join(__dirname, "dist");
fs.mkdirSync(distDir, { recursive: true });

const built = await esbuild.build({
  entryPoints: [path.join(__dirname, "entry.js")],
  bundle: true,
  minify: true,
  format: "esm",
  target: ["es2022"],
  write: false,
});

const bundledJs = built.outputFiles[0].text;
const cssText = fs.readFileSync(path.join(staticDir, "styles.css"), "utf8");
const logoBase64 = fs.readFileSync(path.join(staticDir, "hud_logo.png")).toString("base64");
const logoDataUri = `data:image/png;base64,${logoBase64}`;

let html = fs.readFileSync(path.join(staticDir, "index.html"), "utf8");
html = html.replace(/<link rel="icon"[^>]*>\s*/g, "");
html = html.replace(
  /<link rel="stylesheet" href="\/static\/styles\.css"\s*\/?>/,
  () => `<style>\n${cssText}\n</style>`,
);
html = html.replaceAll("/static/hud_logo.png", logoDataUri);
html = html.replace(
  /<script type="module" src="\/static\/app\.js"><\/script>/,
  () => `<script type="module">\n${bundledJs}\n</script>`,
);

const outPath = path.join(distDir, "app.html");
fs.writeFileSync(outPath, html, "utf8");
const kb = (Buffer.byteLength(html, "utf8") / 1024).toFixed(1);
console.log(`Built single-file MCP App HTML: ${outPath} (${kb} KB)`);
