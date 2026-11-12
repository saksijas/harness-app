// 083 F1/T2: the bundle budget. Run after `vite build` (part of `pnpm run
// build`). Reads Vite's manifest (build.manifest) and fails when the entry
// chunk is over 300 KB. Prints the entry and total JS sizes.
// Usage: node scripts/check-bundle.mjs [dist-dir]   (default: ../dist)
import { readFileSync, statSync } from "node:fs";
import { fileURLToPath } from "node:url";

export const ENTRY_BUDGET = 300 * 1024;

const arg = process.argv[2];
const dist = arg ? new URL(`file://${arg.replace(/\/?$/, "/")}`) : new URL("../dist/", import.meta.url);
const manifest = JSON.parse(readFileSync(new URL(".vite/manifest.json", dist), "utf8"));
const size = (file) => statSync(fileURLToPath(new URL(file, dist))).size;
const kb = (n) => `${(n / 1024).toFixed(1)} KB`;

const chunks = Object.values(manifest).filter((c) => c.file.endsWith(".js"));
const entries = chunks.filter((c) => c.isEntry);
if (entries.length === 0) {
  console.error("dist/.vite/manifest.json: no entry chunk");
  process.exit(1);
}
const entry = entries.reduce((n, c) => n + size(c.file), 0);
const total = chunks.reduce((n, c) => n + size(c.file), 0);
console.log(`bundle: entry ${kb(entry)} (budget ${kb(ENTRY_BUDGET)}), ${chunks.length} chunks, total ${kb(total)}`);
if (entry > ENTRY_BUDGET) {
  console.error(`bundle: entry chunk ${kb(entry)} is over the ${kb(ENTRY_BUDGET)} budget`);
  process.exit(1);
}
