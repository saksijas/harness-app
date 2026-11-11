#!/usr/bin/env python3
# ruff: noqa: E501
"""083 T1: turn the Jo design tokens (platform @jo/ui, read-only) into Switchboard's colour tokens.

Usage: python scripts/jo_tokens.py PATH/TO/packages/ui [--format table|css|json]

Reads tokens/jo-primitives.json, jo-theme-dark.json and jo-theme-light.json, follows the alias chain of
each mapped Jo token to a hex, composites translucent overlays over the page (and surfaces over the
surface below), then checks every text/surface pair the dashboard draws at the WCAG level the vitest
suite (src/themeContrast.test.ts) enforces. A failing pair is never hand-fixed: the token is moved along
its own Jo ramp (same hue) to the nearest step that passes, and the row is reported as SUBSTITUTED.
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

    @staticmethod
    def _walk_node(tree: dict, path: str):
        node = tree
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return None
            node = node[part]
        return node if isinstance(node, dict) else None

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


def _ramp(jo, ramps: dict, name: str, prim_path: str, base: str) -> None:
    """Remember which primitive ramp a token came from, if it came from a numbered step."""
    head, _, key = prim_path.rpartition(".")
    if (
        key.isdigit()
        and name != "bg"
        and JoTokens._walk_node(jo.prim, head) is not None
    ):
        ramps[name] = (head, key, base)


def build(ui_dir: Path, mode: str) -> Result:
    jo = JoTokens(ui_dir, mode)
    res = Result(mode)
    v = res.values
    info: dict[str, Row] = {}
    ramps: dict[
        str, tuple[str, str, str]
    ] = {}  # token -> (ramp path, step, base token)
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
            _ramp(jo, ramps, name, chain[-1], "bg")
        elif kind == "over":
            cur = v[spec[1]]
            raws, chains = [], []
            for p in spec[2]:
                raw, chain = jo.chain(p)
                cur = over(raw, cur)
                raws.append(raw)
                chains.append(" > ".join(chain))
            v[name] = cur
            if len(spec[2]) == 1:
                _ramp(jo, ramps, name, chains[0].split(" > ")[-1], spec[1])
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
    # Contrast: a failing pair is fixed by walking the token's own Jo ramp (same hue, the
    # direction that raises the failing ratio) to the nearest step that passes every pair it is
    # in. No colour is ever invented: a token with no passing step is reported and the run fails.
    extremes = [jo.hex("Color.Base.White")[:7], jo.hex("Color.Neutral.950")[:7]]
    fixed: dict[
        str, tuple[str, str, str]
    ] = {}  # token -> (original, label, ratio before)
    steps: dict[str, str] = {}  # token -> "Color.Red.400 -> Color.Red.300"
    dead: set[str] = set()

    def passes(tok: str) -> bool:
        return all(
            ratio(fg, bg) >= need
            for _l, fg, bg, need, t in _checks(v, mode)
            if t == tok
        )

    def candidates(tok: str, label: str):
        ramp_path, key, base = ramps[tok]
        ramp = JoTokens._walk_node(jo.prim, ramp_path)
        keys = sorted((k for k in ramp if k.isdigit()), key=int)
        i = keys.index(key)
        up, down = keys[i + 1 :], keys[:i][::-1]

        def val(k: str) -> tuple[str, str]:
            raw, _ = jo.chain(f"{ramp_path}.{k}")
            return raw, over(raw, v[base])

        def gain(side: list[str]) -> float:
            if not side:
                return -1.0
            old = v[tok]
            v[tok] = val(side[0])[1]
            lab = next(c for c in _checks(v, mode) if c[0] == label)
            g = ratio(lab[1], lab[2])
            v[tok] = old
            return g

        order = up if gain(up) >= gain(down) else down
        return [(k, *val(k)) for k in order], ramp_path, key

    for _ in range(300):
        bad = next(
            (
                (c, ratio(c[1], c[2]))
                for c in _checks(v, mode)
                if ratio(c[1], c[2]) < c[3] and c[4] not in dead
            ),
            None,
        )
        if bad is None:
            break
        (label, fg, bg, need, tok), r = bad
        if tok not in fixed:
            fixed[tok] = (v[tok], label, f"{r:.2f}")
        if tok in ("on-accent", "on-danger"):
            # a label on a fill is one of the two Jo extremes: white or Neutral.950
            v[tok] = max(extremes, key=lambda c: ratio(c, bg))
            steps[tok] = "Color.Base.White / Color.Neutral.950"
            if not passes(tok):
                dead.add(tok)
            continue
        if tok not in ramps:
            dead.add(tok)
            continue
        cands, ramp_path, key = candidates(tok, label)
        old = v[tok]
        for k, raw, comp in cands:
            v[tok] = comp
            if passes(tok):
                steps[tok] = f"{ramp_path}.{key} -> {ramp_path}.{k}"
                info[tok].jo_value = raw
                break
        else:
            v[tok] = old
            dead.add(tok)
    for label, fg, bg, need, _tok in _checks(v, mode):
        if ratio(fg, bg) < need:
            res.failures.append(
                f"{mode}: {label} = {ratio(fg, bg):.2f} < {need}: no step of its Jo ramp passes"
            )
    for name in NAMES:
        row = info[name]
        row.value = v[name]
        if name in fixed:
            orig, label, before = fixed[name]
            row.status = "SUBSTITUTED"
            row.note = f"{orig} -> {v[name]} ({steps.get(name, '?')}); failed {label} at {before}"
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
