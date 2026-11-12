// 087 T9: a stand-in for the daemon's page routes, for the docpages Playwright
// config only. `vite preview` proxies /api here (SWITCHBOARD_URL), so a request
// no spec route answers never reaches a real daemon. It serves what
// web/doc_pages_api.py serves: `/api/doc-pages/<id>` is a relative 307 to
// `<id>/briefing.html`, `/api/doc-pages/<id>/<page>.html` is T5's rendered
// fixture with the production headers, anything else is a 404.
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { resolve } from "node:path";

const PORT = Number(process.argv[2]);
const FIXTURES = resolve(import.meta.dirname, "fixtures/087");
const CSP =
  "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'";
const HEADERS = {
  "content-type": "text/html; charset=utf-8",
  "content-security-policy": CSP,
  "x-content-type-options": "nosniff",
  "cross-origin-resource-policy": "same-origin",
  "referrer-policy": "no-referrer",
  "cache-control": "private, max-age=3600",
};

createServer((req, res) => {
  const path = new URL(req.url ?? "/", "http://x").pathname;
  if (path === "/health") return res.writeHead(200).end("ok");
  const open = /^\/api\/doc-pages\/(dp_[0-9a-f]{12})$/.exec(path);
  if (open) return res.writeHead(307, { location: `${open[1]}/briefing.html` }).end();
  const page = /^\/api\/doc-pages\/dp_[0-9a-f]{12}\/(briefing|spec|review|questions)\.html$/.exec(path);
  if (page) return res.writeHead(200, HEADERS).end(readFileSync(`${FIXTURES}/${page[1]}.html`));
  res.writeHead(404, { "content-type": "application/json" }).end('{"detail":"No such page, or it is not ready."}');
}).listen(PORT, "127.0.0.1");
