// @vitest-environment node
import { readFileSync } from "node:fs";
import openapiTS, { COMMENT_HEADER, astToString } from "openapi-typescript";
import { expect, test } from "vitest";

// The committed types must be what `pnpm run gen:api` makes from the
// committed openapi.json (which tests/test_openapi.py keeps equal to the
// backend). A stale file fails here instead of at runtime in the browser.
test("src/api/schema.d.ts is generated from openapi.json", async () => {
  const spec = JSON.parse(readFileSync(new URL("../../openapi.json", import.meta.url), "utf8"));
  const expected = COMMENT_HEADER + astToString(await openapiTS(spec));
  const actual = readFileSync(new URL("./schema.d.ts", import.meta.url), "utf8");
  expect(actual, "run `pnpm run gen:api`").toBe(expected);
});
