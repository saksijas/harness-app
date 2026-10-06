/*
 * M4R final fix P: numbers as Telegram writes them (switchboard/channels/render.py).
 * Failure mode pinned here (written before the fix): a cap of 100,000 tokens
 * read "0.1M of 0.1M" on both surfaces, because millions began at 100,000.
 * Millions start at 1,000,000; below it a whole number with separators. The
 * Python side pins the same table in tests/test_m4r_render.py.
 */
import { expect, test } from "vitest";
import { amount, pair, tokens } from "./m4r";

test("tokens are millions only from a million up", () => {
  expect(tokens(0)).toBe("0");
  expect(tokens(100_000)).toBe("100,000");
  expect(tokens(360_000)).toBe("360,000");
  expect(tokens(999_999)).toBe("999,999");
  expect(tokens(1_000_000)).toBe("1.0M");
  expect(tokens(1_260_000)).toBe("1.3M");
  expect(tokens(20_000_000)).toBe("20.0M");
});

test("a 100k cap never reads 0.1M of 0.1M", () => {
  expect(pair("tokens", 0, 100_000)).toBe("0 of 100,000 tokens");
  expect(pair("tokens", 120_000, 100_000, false)).toBe("120,000 of 100,000");
  expect(amount("tokens", 100_000)).toBe("100,000 tokens");
  expect(amount("tokens", 500_000)).toBe("500,000 tokens");
  expect(amount("tokens", 1_500_000)).toBe("1.5M tokens");
});
