// 087 T4: the Mermaid build the daemon pre-renders doc-page figures with
// (src/switchboard/docpages/mermaid.py, spec R16/R17). Run after `vite build`
// (part of `pnpm run build`). Copies node_modules/mermaid/dist/mermaid.min.js
// to dist/vendor/mermaid-<version>.min.js and writes its sha256 beside it.
// The daemon refuses a file whose sha256 is not the one pinned in mermaid.py,
// so a version bump here needs MERMAID_VERSION and MERMAID_SHA256 there too.
// Nothing in the dashboard loads this file.
// Usage: node scripts/vendor-mermaid.mjs [dist-dir]   (default: ../dist)
import { createHash } from "node:crypto";
import { copyFileSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

export const VERSION = "11.4.1";

const arg = process.argv[2];
const dist = arg ? new URL(`file://${arg.replace(/\/?$/, "/")}`) : new URL("../dist/", import.meta.url);
const pkg = new URL("../node_modules/mermaid/", import.meta.url);
// 087 final fix: a checkout that has not run `pnpm install` since mermaid was
// added says so, instead of an ENOENT stack trace
let installed;
try {
  installed = JSON.parse(readFileSync(new URL("package.json", pkg), "utf8")).version;
} catch (err) {
  if (err?.code !== "ENOENT") throw err;
  console.error(
    "vendor-mermaid: the mermaid package is not installed (node_modules/mermaid is missing); run pnpm install",
  );
  process.exit(1);
}
if (installed !== VERSION) {
  console.error(`vendor-mermaid: node_modules has mermaid ${installed}, not the pinned ${VERSION}`);
  process.exit(1);
}
const source = fileURLToPath(new URL("dist/mermaid.min.js", pkg));
const vendor = new URL("vendor/", dist);
mkdirSync(vendor, { recursive: true });
const target = fileURLToPath(new URL(`mermaid-${VERSION}.min.js`, vendor));
copyFileSync(source, target);
const sha = createHash("sha256").update(readFileSync(target)).digest("hex");
writeFileSync(`${target}.sha256`, `${sha}  mermaid-${VERSION}.min.js\n`);
console.log(`vendor-mermaid: dist/vendor/mermaid-${VERSION}.min.js sha256 ${sha}`);
