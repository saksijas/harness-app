/*
 * Failure modes for the text-only Markdown renderer (M4 Task 19, written
 * before the code). Plan text is agent- or operator-written and untrusted:
 * 1. Raw HTML (`<img onerror>`, `<script>`) becomes elements: it must stay
 *    visible text.
 * 2. A `javascript:`/`data:`/relative link becomes an anchor: only
 *    `https://` links are anchors, with rel="noreferrer noopener".
 * 3. Markdown inside a fenced code block is interpreted (a heading or a
 *    list inside code): code is shown verbatim.
 * 4. An unclosed fence or emphasis swallows or drops the rest of the text.
 * 5. Plan headings outrank the page's own heading (an `h1` inside the page):
 *    Markdown headings start at h3.
 */
import { render } from "@testing-library/react";
import { expect, test } from "vitest";
import { Markdown } from "./markdown";

test("raw HTML and javascript links stay text", () => {
  const { container } = render(
    <Markdown
      text={
        "# Plan\n<img src=x onerror=alert(1)>\n<script>x</script>\n[a](javascript:alert(1)) [b](https://example.com) [c](data:text/html,x) [d](/relative)"
      }
    />,
  );
  expect(container.querySelector("img")).toBeNull();
  expect(container.querySelector("script")).toBeNull();
  const links = [...container.querySelectorAll("a")];
  expect(links.map((a) => a.getAttribute("href"))).toEqual(["https://example.com"]);
  expect(links[0]).toHaveAttribute("rel", "noreferrer noopener");
  expect(container.textContent).toContain("<img src=x onerror=alert(1)>");
  expect(container.textContent).toContain("<script>x</script>");
  expect(container.textContent).toContain("[a](javascript:alert(1))");
});

test("headings, lists, code and emphasis", () => {
  const { container } = render(
    <Markdown
      text={[
        "# Title",
        "## Steps",
        "Some *soft* and **strong** text with `inline <b>code</b>`.",
        "",
        "- one",
        "- two",
        "",
        "1. first",
        "2. second",
        "",
        "```ts",
        "# not a heading",
        "- not a list",
        "```",
      ].join("\n")}
    />,
  );
  expect(container.querySelector("h3")?.textContent).toBe("Title");
  expect(container.querySelector("h4")?.textContent).toBe("Steps");
  expect(container.querySelector("h1, h2")).toBeNull();
  expect(container.querySelector("em")?.textContent).toBe("soft");
  expect(container.querySelector("strong")?.textContent).toBe("strong");
  expect(container.querySelector("p code")?.textContent).toBe("inline <b>code</b>");
  expect(container.querySelector("b")).toBeNull();
  expect([...container.querySelectorAll("ul li")].map((li) => li.textContent)).toEqual([
    "one",
    "two",
  ]);
  expect([...container.querySelectorAll("ol li")].map((li) => li.textContent)).toEqual([
    "first",
    "second",
  ]);
  expect(container.querySelector("pre code")?.textContent).toBe("# not a heading\n- not a list");
});

test("an unclosed fence and unclosed emphasis keep every character", () => {
  const { container } = render(<Markdown text={"a *b and `c\n```\nlast line"} />);
  expect(container.textContent).toContain("a *b and `c");
  expect(container.querySelector("pre")?.textContent).toBe("last line");
});

test("intraword underscores never create italics", () => {
  const { container } = render(
    <Markdown text={"Set remote_plugin and browser_use, plus snake_case_word here. _real emphasis_ and __bold__ work."} />,
  );
  expect(container.querySelectorAll("em")).toHaveLength(1);
  expect(container.querySelector("em")?.textContent).toBe("real emphasis");
  expect(container.querySelector("strong")?.textContent).toBe("bold");
  expect(container.textContent).toContain("remote_plugin and browser_use");
  expect(container.textContent).toContain("snake_case_word");
});

test("backtick code renders as a code element and hostile input stays inert", () => {
  const { container } = render(
    <Markdown text={"Use `remote_plugin` ok. `<img src=x onerror=alert(1)>` _<script>x</script>_ [x](javascript:alert(1))"} />,
  );
  expect(container.querySelector("code")?.textContent).toBe("remote_plugin");
  expect(container.querySelector("img")).toBeNull();
  expect(container.querySelector("script")).toBeNull();
  expect(container.querySelector("a")).toBeNull();
});
