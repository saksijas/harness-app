// 083 C1: the dashboard's CSS as the old single styles.css read: index.css's
// imports, concatenated in import order. Tests that parse a fence read this.
import { readFileSync } from "node:fs";

const dir = new URL("./", import.meta.url);

export function allCss(): string {
  const index = readFileSync(new URL("index.css", dir), "utf8");
  const files = [...index.matchAll(/@import "\.\/([^"]+)"/g)].map((m) => m[1] as string);
  return files.map((f) => readFileSync(new URL(f, dir), "utf8")).join("");
}

export function importedFiles(): string[] {
  const index = readFileSync(new URL("index.css", dir), "utf8");
  return [...index.matchAll(/@import "\.\/([^"]+)"/g)].map((m) => m[1] as string);
}
