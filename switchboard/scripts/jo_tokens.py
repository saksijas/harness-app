#!/usr/bin/env python3
# ruff: noqa: E501
"""083 T1: turn the Jo design tokens (platform @jo/ui, read-only) into Switchboard's colour tokens.

Usage: python scripts/jo_tokens.py PATH/TO/packages/ui [--format table|css|json]

Reads tokens/jo-primitives.json, jo-theme-dark.json and jo-theme-light.json, follows the alias chain of
each mapped Jo token to a hex, composites translucent overlays over the page (and surfaces over the
surface below), then checks every text/surface pair the dashboard draws at the WCAG level the vitest
suite (src/themeContrast.test.ts) enforces. A failing pair is never hand-fixed: the foreground (or the
tint) is stepped toward the better extreme until it passes, and the row is reported as SUBSTITUTED.
Standard library only. Exit 1 when a pair cannot be fixed or a mapped token is missing.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Switchboard token -> how it is built. ("solid", jo path) composites over the page; ("over", base token,
# jo paths) composites each overlay over the token below it; ("alpha", jo path) keeps its alpha as
# rgb(r g b / a); ("fixed", dark value, light value) is not a Jo colour (reason in the report).
# Order matters: a token may only read tokens above it.
MAPPING: dict[str, tuple] = {
    "bg": ("solid", "Color.Surface.Background"),
    "surface-1": ("over", "bg", ["Color.Surface.Card"]),
    "surface-2": ("over", "surface-1", ["Color.Surface.Subtle"]),
    "surface-3": ("over", "surface-2", ["Color.Interactive.State.Pressed"]),
    "border-subtle": ("alpha", "Color.Border.Weak"),
    "border": ("alpha", "Color.Border.Default"),
    "border-strong": ("alpha", "Color.Border.Strong"),
    "text": ("solid", "Color.Text.Title"),
    "text-2": ("solid", "Color.Text.Strong"),
    "text-3": ("solid", "Color.Text.Default"),
    "accent": ("solid", "Color.Text.Accent"),
    "accent-bubble": (
        "over",
        "surface-1",
        ["Color.Interactive.Fill.Accent.Subtle.Enabled"],
    ),
    "on-accent": ("solid", "Color.Text.On Accent"),
    "working": ("solid", "Color.Text.Sentiment.Informative"),
    "attention": ("solid", "Color.Text.Sentiment.Caution"),
    "success": ("solid", "Color.Text.Sentiment.Positive"),
    "danger": ("solid", "Color.Text.Sentiment.Negative"),
    "info": ("solid", "Color.Text.Category.Teal"),
    "on-danger": ("solid", "Color.Text.On Accent"),
    "control-border": ("over", "bg", ["Color.Components.Input.Border.Enabled"]),
    # a scrim must darken the page in both themes; Jo's dark Surface/Scrim lightens it
    "scrim": ("alpha-by-theme", "Color.Overlay.Darken.800", "Color.Surface.Scrim"),
}
NAMES = list(MAPPING)
# Dark keeps the 40% text mix the contrast suite pins (it is derived from --text, not from Jo).
DARK_FIXED = {"control-border": "color-mix(in srgb, var(--text) 40%, transparent)"}

SURFACES = ["bg", "surface-1", "surface-2", "surface-3"]
BODY = ["text", "text-2", "text-3"]
TONES = ["working", "attention", "success", "danger", "info"]
STATUS_TEXT = [*TONES, "accent"]


def parse_hex(h: str) -> tuple[int, int, int, float]:
    h = h.lstrip("#")
    r, g, b = (int(h[i : i + 2], 16) for i in (0, 2, 4))
    a = int(h[6:8], 16) / 255 if len(h) == 8 else 1.0
    return r, g, b, a


def to_hex(rgb) -> str:
    return "#" + "".join(f"{round(max(0, min(255, v))):02x}" for v in rgb)


def over(fg: str, bg: str) -> str:
    """fg (hex, maybe with alpha) composited over the opaque bg."""
    r, g, b, a = parse_hex(fg)
    br, bgc, bb, _ = parse_hex(bg)
    return to_hex([r * a + br * (1 - a), g * a + bgc * (1 - a), b * a + bb * (1 - a)])


def mix(fg: str, bg: str, p: float) -> str:
    """The same arithmetic as mixOver in themeContrast.test.ts."""
    f, b = parse_hex(fg)[:3], parse_hex(bg)[:3]
    return to_hex([f[i] * p + b[i] * (1 - p) for i in range(3)])


def lum(h: str) -> float:
    def lin(c: float) -> float:
        c /= 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b, _ = parse_hex(h)
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def ratio(a: str, b: str) -> float:
    x, y = sorted((lum(a), lum(b)), reverse=True)
    return (x + 0.05) / (y + 0.05)


class JoTokens:
    """The three Jo files with alias resolution."""

    def __init__(self, ui_dir: Path, mode: str) -> None:
        tok = ui_dir / "tokens"
        self.prim = json.loads((tok / "jo-primitives.json").read_text())
        self.theme = json.loads((tok / f"jo-theme-{mode}.json").read_text())

    @staticmethod
    def _walk(tree: dict, path: str):
        node = tree
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return None
            node = node[part]
        return node if isinstance(node, dict) and "$value" in node else None

    def chain(self, path: str) -> tuple[str, list[str]]:
        """(hex, the alias chain walked). The theme file is tried first, then the primitives."""
        seen: list[str] = []
        cur = path
        while True:
            if cur in seen:
                raise ValueError(f"alias loop at {cur}")
            seen.append(cur)
            node = self._walk(self.theme, cur) or self._walk(self.prim, cur)
            if node is None:
                raise KeyError(f"Jo token {cur} not found")
            val = node["$value"]
            if val.startswith("{") and val.endswith("}"):
                cur = val[1:-1]
                continue
            if not val.startswith("#"):
                raise ValueError(f"{cur}: {val} is not a colour")
            return val.lower(), seen

    def hex(self, path: str) -> str:
        return self.chain(path)[0]


@dataclass
class Row:
    name: str
    jo_path: str
    chain: str
    jo_value: str
    value: str
    status: str = "OK"
    note: str = ""


@dataclass
class Result:
    mode: str
    values: dict[str, str] = field(default_factory=dict)
    rows: list[Row] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)


def _checks(v: dict[str, str], mode: str):
    """(label, fg, bg, minimum, token the substitution moves). Mirrors src/themeContrast.test.ts."""
    pct = 0.14 if mode == "dark" else 0.08
    out = []
    for s in SURFACES:
        for t in BODY:
            out.append((f"--{t} on --{s}", v[t], v[s], 4.5, t))
    for t, f in (("on-accent", "accent"), ("on-danger", "danger")):
        out.append((f"--{t} on --{f}", v[t], v[f], 4.5, t))
    for t in STATUS_TEXT:
        for s in ("surface-1", "surface-2"):
            out.append((f"--{t} as text on --{s}", v[t], v[s], 4.5, t))
    out.append(
        (
            "--text on --accent-bubble",
            v["text"],
            v["accent-bubble"],
            4.5,
            "accent-bubble",
        )
    )
    for s in ("surface-2", "surface-3"):
        for t in TONES:
            out.append(
                (f"--{t} on its tint over --{s}", v[t], mix(v[t], v[s], pct), 4.5, t)
            )
        out.append(
            (
                f"--accent on its 12% tint over --{s}",
                v["accent"],
                mix(v["accent"], v[s], 0.12),
                4.5,
                "accent",
            )
        )
    out.append(
        ("--text-3 on --surface-3 (icon)", v["text-3"], v["surface-3"], 3.0, "text-3")
    )
    if mode == "light":
        for s in ("surface-1", "surface-2"):
            out.append(
                (
                    f"--control-border on --{s}",
                    v["control-border"],
                    v[s],
                    3.0,
                    "control-border",
                )
            )
    return out


def _step(color: str, toward: str) -> str:
    return mix(toward, color, 0.02)  # 2% toward the extreme per step


def build(ui_dir: Path, mode: str) -> Result:
    jo = JoTokens(ui_dir, mode)
    res = Result(mode)
    v = res.values
    info: dict[str, Row] = {}
    for name, spec in MAPPING.items():
        kind = spec[0]
        if name in DARK_FIXED and mode == "dark":
            v[name] = DARK_FIXED[name]
            info[name] = Row(
                name,
                "(derived from --text)",
                "",
                "",
                v[name],
                note="dark: 40% mix of --text, pinned by themeContrast.test.ts",
            )
            continue
        if kind == "solid":
            raw, chain = jo.chain(spec[1])
            v[name] = over(raw, v["bg"]) if name != "bg" else raw[:7]
            info[name] = Row(name, spec[1], " > ".join(chain), raw, v[name])
        elif kind == "over":
            cur = v[spec[1]]
            raws, chains = [], []
            for p in spec[2]:
                raw, chain = jo.chain(p)
                cur = over(raw, cur)
                raws.append(raw)
                chains.append(" > ".join(chain))
            v[name] = cur
            info[name] = Row(
                name,
                " + ".join(spec[2]) + f" over {spec[1]}",
                " | ".join(chains),
                " ".join(raws),
                cur,
            )
        elif kind in ("alpha", "alpha-by-theme"):
            path = (
                spec[1] if kind == "alpha" else (spec[1] if mode == "dark" else spec[2])
            )
            raw, chain = jo.chain(path)
            r, g, b, a = parse_hex(raw)
            v[name] = f"rgb({r} {g} {b} / {round(a, 2):g})"
            info[name] = Row(name, path, " > ".join(chain), raw, v[name])
    # Contrast: fix by stepping the offending token toward the better extreme, never by hand.
    extremes = [
        over(jo.hex("Color.Base.White"), "#ffffff"),
        over(jo.hex("Color.Neutral.950"), "#ffffff"),
    ]
    fixed: dict[
        str, tuple[str, str, str]
    ] = {}  # token -> (original, label, ratio before)
    for _ in range(80):
        changed = False
        for label, fg, bg, need, tok in _checks(v, mode):
            r = ratio(fg, bg)
            if r >= need:
                continue
            if tok not in fixed:
                fixed[tok] = (v[tok], label, f"{r:.2f}")
            if tok in ("on-accent", "on-danger"):
                # a label on a fill jumps to whichever Jo extreme reads best on that fill
                v[tok] = max(extremes, key=lambda c: ratio(c, bg))
            else:
                if tok == "accent-bubble":
                    toward = (
                        "#000000" if lum(v["text"]) > 0.5 else "#ffffff"
                    )  # away from the text colour
                else:
                    toward = "#ffffff" if lum(bg) < 0.18 else "#000000"
                v[tok] = _step(v[tok], toward)
            changed = True
        if not changed:
            break
    for label, fg, bg, need, _tok in _checks(v, mode):
        if ratio(fg, bg) < need:
            res.failures.append(f"{mode}: {label} = {ratio(fg, bg):.2f} < {need}")
    for name in NAMES:
        row = info[name]
        row.value = v[name]
        if name in fixed:
            orig, label, before = fixed[name]
            row.status = "SUBSTITUTED"
            row.note = f"{orig} -> {v[name]}; failed {label} at {before}"
        res.rows.append(row)
    return res


def render_css(res: Result) -> str:
    return "\n".join(f"--{n}: {res.values[n]};" for n in NAMES)


def render_table(results: list[Result]) -> str:
    lines = []
    for res in results:
        lines += [
            f"### {res.mode}",
            "",
            "| token | jo token | alias chain | jo value | emitted | status | note |",
            "|---|---|---|---|---|---|---|",
        ]
        for r in res.rows:
            lines.append(
                f"| --{r.name} | {r.jo_path} | {r.chain} | {r.jo_value} | {r.value} | {r.status} | {r.note} |"
            )
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("ui_dir", type=Path)
    ap.add_argument("--format", choices=["table", "css", "json"], default="table")
    args = ap.parse_args(argv)
    try:
        results = [build(args.ui_dir, m) for m in ("dark", "light")]
    except (KeyError, ValueError, OSError) as e:
        print(f"jo_tokens: {e}", file=sys.stderr)
        return 1
    if args.format == "css":
        for res in results:
            print(f"/* {res.mode} */\n{render_css(res)}")
    elif args.format == "json":
        print(json.dumps({r.mode: r.values for r in results}, indent=2))
    else:
        print(render_table(results))
    failures = [f for r in results for f in r.failures]
    for f in failures:
        print(f"jo_tokens: UNFIXABLE {f}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
