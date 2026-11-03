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
import { MemoryRouter } from "react-router"; // workspace Task 6
import { expect, test } from "vitest";
import { Markdown, parseMarkdown } from "./markdown";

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

/*
 * workspace Task 4: the upgrade for agent transcripts, Chat and plan pages
 * (spec 2026-10-28-workspace-ui §4). Failure modes, written before the code:
 * 6. A GFM table renders as a paragraph of pipes, loses a cell, takes its
 *    header from a body row, or ignores its alignment; a lone pipe line is
 *    called a table.
 * 7. A blockquote drops its quoted Markdown, or deep nesting (`>>>>>…`)
 *    recurses without bound.
 * 8. A `---` rule becomes a list item; a rule inside code is a rule.
 * 9. A nested list flattens (two levels), or a task list loses its done
 *    state or shows its `[ ]` as text.
 * 10. A box diagram (box-drawing characters, or ASCII `+--+` with `|`) is
 *    reflowed: its spaces collapse in a paragraph instead of a `<pre>`.
 * 11. A file reference becomes a link without a worktree to open it in, or a
 *    path outside the worktree becomes one (only relative paths do).
 * 12. Transcript headings are pushed down to h3 or come out as an h1.
 * 13. A 1 MB message takes more than 200 ms, or is cut.
 */

test("a GFM table with alignment, and pipes that are no table", () => {
  const { container } = render(
    <Markdown
      text={[
        "| Name | Size | Note |",
        "|:-----|-----:|:----:|",
        "| a.py | 12 | `x|y` ok |",
        "| b.py | 3 |",
        "",
        "a | b on one line",
      ].join("\n")}
    />,
  );
  const table = container.querySelector("table");
  expect(table).not.toBeNull();
  expect([...table!.querySelectorAll("thead th")].map((th) => th.textContent)).toEqual([
    "Name",
    "Size",
    "Note",
  ]);
  const rows = [...table!.querySelectorAll("tbody tr")];
  expect(rows.map((r) => [...r.querySelectorAll("td")].map((td) => td.textContent))).toEqual([
    ["a.py", "12", "x|y ok"],
    ["b.py", "3", ""],
  ]);
  const align = [...table!.querySelectorAll("thead th")].map((th) => (th as HTMLElement).style.textAlign);
  expect(align).toEqual(["left", "right", "center"]);
  expect(container.querySelectorAll("table")).toHaveLength(1);
  // 053: the table's scroller is a named region a keyboard can focus
  const scroller = table!.parentElement!;
  expect(scroller.className).toBe("md-table");
  expect(scroller.tabIndex).toBe(0);
  expect(scroller.getAttribute("role")).toBe("region");
  expect(scroller.getAttribute("aria-label")).toBe("Table");
  expect(container.querySelector("p")?.textContent).toBe("a | b on one line");
});

test("blockquotes hold Markdown, and deep nesting stays bounded", () => {
  const { container } = render(
    <Markdown text={["> **Note:** keep", "> - one", "> - two", "", ">".repeat(5000) + " deep"].join("\n")} />,
  );
  const quote = container.querySelector("blockquote");
  expect(quote?.querySelector("strong")?.textContent).toBe("Note:");
  expect([...quote!.querySelectorAll("li")].map((li) => li.textContent)).toEqual(["one", "two"]);
  expect(container.textContent).toContain("deep");
  expect(container.querySelectorAll("blockquote blockquote blockquote blockquote blockquote")).toHaveLength(0);
});

test("rules, nested lists and task lists", () => {
  const { container } = render(
    <Markdown
      text={[
        "above",
        "",
        "---",
        "",
        "- top",
        "  - child one",
        "  - child two",
        "- [ ] open task",
        "- [x] done task",
        "1. first",
        "   1. sub",
        "",
        "```",
        "---",
        "```",
      ].join("\n")}
    />,
  );
  expect(container.querySelectorAll("hr")).toHaveLength(1);
  const top = container.querySelector("ul")!;
  const items = [...top.children];
  expect(items).toHaveLength(3);
  expect([...items[0]!.querySelectorAll("ul li")].map((li) => li.textContent)).toEqual([
    "child one",
    "child two",
  ]);
  const boxes = [...container.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
  expect(boxes.map((b) => [b.checked, b.disabled])).toEqual([
    [false, true],
    [true, true],
  ]);
  expect(container.textContent).not.toContain("[ ]");
  expect(container.textContent).not.toContain("[x]");
  expect(container.querySelector("ol ol li")?.textContent).toBe("sub");
  expect(container.querySelector("pre code")?.textContent).toBe("---");
});

test("box diagrams keep their whitespace in a pre", () => {
  const unicode = ["┌──────┐   ┌─────┐", "│ core │──▶│ web │", "└──────┘   └─────┘"];
  const ascii = ["+------+    +-----+", "| a    | -> |  b  |", "+------+    +-----+"];
  const { container } = render(<Markdown text={[...unicode, "", ...ascii, "", "plain  two  spaces"].join("\n")} />);
  const pres = [...container.querySelectorAll("pre.md-diagram")];
  expect(pres.map((p) => p.textContent)).toEqual([unicode.join("\n"), ascii.join("\n")]);
  expect(pres.map((p) => [(p as HTMLElement).tabIndex, p.getAttribute("aria-label")])).toEqual([
    [0, "Diagram"],
    [0, "Diagram"],
  ]);
  expect(container.querySelector("table")).toBeNull();
  expect(container.querySelector("p")?.textContent).toBe("plain  two  spaces");
});

test("file references link into the worktree only when there is one", () => {
  const text = "Changed `src/x.py:42` and web/App.tsx#L10, not /etc/passwd:1 or https://example.com/a.py:3.";
  const off = render(<Markdown text={text} />).container;
  expect([...off.querySelectorAll("a")].map((a) => a.getAttribute("href"))).toEqual([]);
  // workspace Task 6: router links, so they keep the app's base path (/app)
  const on = render(
    <MemoryRouter basename="/app" initialEntries={["/app/workspace"]}>
      <Markdown text={text} fileLinks={{ task: "t_1" }} />
    </MemoryRouter>,
  ).container;
  expect([...on.querySelectorAll("a")].map((a) => [a.getAttribute("href"), a.textContent])).toEqual([
    ["/app/workspace/w/t_1?file=src%2Fx.py&line=42", "src/x.py:42"],
    ["/app/workspace/w/t_1?file=web%2FApp.tsx&line=10", "web/App.tsx#L10"],
  ]);
  // end workspace Task 6
  expect(on.querySelector("a code")?.textContent).toBe("src/x.py:42");
  expect(on.textContent).toContain("/etc/passwd:1");
  expect(on.querySelector('a[href^="/app/workspace"]')).not.toHaveAttribute("target"); // workspace Task 6: /app
});

test("transcript headings keep their outline, one level down from h2", () => {
  // 053: `#` and `##` were both h2 (Math.max), so a recap's sections read as
  // its title's siblings
  const { container } = render(<Markdown text={"# Top\n## Recap\n### Detail\n###### Deep"} headings="real" />);
  expect([...container.querySelectorAll("h2, h3, h4, h5, h6")].map((h) => [h.tagName, h.textContent])).toEqual([
    ["H2", "Top"],
    ["H3", "Recap"],
    ["H4", "Detail"],
    ["H6", "Deep"],
  ]);
  expect(container.querySelector("h1")).toBeNull();
});

test("a 1 MB message parses whole in under 200 ms", () => {
  // the renderer's own work (jsdom's DOM building is not the browser's)
  const unit = "## Part\n\n- item `src/x.py:1` **bold** text\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n";
  const count = Math.ceil((1024 * 1024) / unit.length);
  const text = unit.repeat(count);
  const started = performance.now();
  const parsed = parseMarkdown(text);
  const took = performance.now() - started;
  expect(parsed.filter((b) => b.kind === "table")).toHaveLength(count);
  expect(parsed.filter((b) => b.kind === "heading")).toHaveLength(count);
  expect(took).toBeLessThan(200);
});
