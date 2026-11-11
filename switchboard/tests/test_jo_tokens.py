# ruff: noqa: E501
"""083 T1: scripts/jo_tokens.py, the Jo palette to Switchboard tokens.

Ways it can go wrong (written before the script, one test each):
- an alias chain stops early or loops (a theme token that points at another theme token);
- a translucent overlay is emitted as its own hex instead of composited over the page;
- a pair below the WCAG level is shipped, or fixed without being reported;
- a Switchboard name is missing from one theme, or tokens.css drifts from the script's output;
- a missing Jo token, or an unknown format, ends in success instead of an error.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "jo_tokens", ROOT / "scripts" / "jo_tokens.py"
)
jo = importlib.util.module_from_spec(spec)
sys.modules["jo_tokens"] = jo
assert spec.loader
spec.loader.exec_module(jo)

FIXTURE = Path(__file__).parent / "fixtures" / "jo_tokens"
TOKENS_CSS = ROOT / "web-ui" / "src" / "styles" / "tokens.css"

EXPECTED_NAMES = {
    "bg",
    "surface-1",
    "surface-2",
    "surface-3",
    "border-subtle",
    "border",
    "border-strong",
    "text",
    "text-2",
    "text-3",
    "accent",
    "accent-bubble",
    "on-accent",
    "working",
    "attention",
    "success",
    "danger",
    "info",
    "on-danger",
    "control-border",
    "scrim",
}


def test_alias_chain_resolves_to_hex():
    tokens = jo.JoTokens(FIXTURE, "light")
    # theme -> theme -> primitive -> primitive
    value, chain = tokens.chain("Color.Components.Input.Border.Enabled")
    assert value == "#0000000f"
    assert chain == [
        "Color.Components.Input.Border.Enabled",
        "Color.Border.Default",
        "Color.Overlay.Darken.200",
    ]
    assert jo.JoTokens(FIXTURE, "dark").chain("Color.Text.Accent")[0] == "#76e190"


def test_overlay_composited_over_page():
    res = jo.build(FIXTURE, "dark")
    assert res.values["bg"] == "#151615"
    # Surface/Card is white at 8% alpha: the emitted surface is that over the page, never #ffffff14
    assert res.values["surface-1"] == jo.over("#ffffff14", "#151615") == "#272827"
    assert res.values["surface-2"] == jo.over("#ffffff0f", res.values["surface-1"])
    light = jo.build(FIXTURE, "light")
    assert light.values["surface-1"] == jo.over("#ffffffb8", "#f9faf9")
    for r in (res, light):
        for name in ("bg", "surface-1", "surface-2", "surface-3", "text", "accent"):
            assert re.fullmatch(r"#[0-9a-f]{6}", r.values[name]), (r.mode, name)


def _fixture_with(tmp_path: Path, edit) -> Path:
    dst = tmp_path / "ui"
    shutil.copytree(FIXTURE, dst)
    prim = dst / "tokens" / "jo-primitives.json"
    data = json.loads(prim.read_text())
    edit(data)
    prim.write_text(json.dumps(data))
    return dst


def test_failing_pair_substituted_and_reported(tmp_path, capsys):
    # Make Text/Default (the --text-3 source) in dark nearly invisible: 8% white
    def faint(d):
        d["Color"]["Overlay"]["Lighten"]["1000"]["$value"] = "#ffffff14"

    ui = _fixture_with(tmp_path, faint)
    res = jo.build(ui, "dark")
    row = next(r for r in res.rows if r.name == "text-3")
    assert row.status == "SUBSTITUTED" and "-> " in row.note
    for s in jo.SURFACES:
        assert jo.ratio(res.values["text-3"], res.values[s]) >= 4.5, s
    assert res.failures == []
    # the report carries the row; the pristine fixture's passing tokens stay OK
    assert jo.main([str(ui), "--format", "table"]) == 0
    assert "SUBSTITUTED" in capsys.readouterr().out
    assert (
        next(r for r in jo.build(FIXTURE, "dark").rows if r.name == "text").status
        == "OK"
    )


def test_on_fill_label_jumps_to_the_better_extreme():
    res = jo.build(FIXTURE, "dark")
    assert (
        res.values["on-accent"] == "#151615"
    )  # white failed on the bright dark accent
    assert jo.build(FIXTURE, "light").values["on-accent"] == "#ffffff"


@pytest.mark.parametrize("mode", ["dark", "light"])
def test_output_has_every_switchboard_name_for_both_themes(mode):
    res = jo.build(FIXTURE, mode)
    assert set(res.values) == EXPECTED_NAMES
    assert [r.name for r in res.rows] == jo.NAMES
    assert res.failures == []


def _blocks(css: str) -> dict[str, str]:
    dark = css[css.index(":root {") : css.index("@media (prefers-color-scheme: light)")]
    media = css[css.index(':root:not([data-theme="dark"]) {') :]
    media = media[: media.index("}")]
    attr = css[css.index(':root[data-theme="light"] {') :]
    attr = attr[: attr.index("}")]
    return {"dark": dark, "light-media": media, "light-attr": attr}


def test_tokens_css_matches_the_script_output():
    blocks = _blocks(TOKENS_CSS.read_text())
    for block, mode in (
        ("dark", "dark"),
        ("light-media", "light"),
        ("light-attr", "light"),
    ):
        res = jo.build(FIXTURE, mode)
        for name, value in res.values.items():
            m = re.search(rf"--{re.escape(name)}:\s*([^;]+);", blocks[block])
            assert m, f"{block}: --{name} missing from tokens.css"
            assert m.group(1).strip() == value, (
                f"{block}: --{name} drifted from jo_tokens.py"
            )


def test_cli_formats_and_errors(tmp_path, capsys):
    assert jo.main([str(FIXTURE), "--format", "css"]) == 0
    out = capsys.readouterr().out
    assert "--surface-1: #272827;" in out and "/* light */" in out
    assert jo.main([str(FIXTURE), "--format", "json"]) == 0
    assert set(json.loads(capsys.readouterr().out)) == {"dark", "light"}

    # fail closed: a Jo token the mapping needs is gone
    def drop(d):
        del d["Color"]["Overlay"]["Lighten"]["300"]

    assert jo.main([str(_fixture_with(tmp_path, drop))]) == 1
    assert "jo_tokens:" in capsys.readouterr().err
    # no tokens at all
    assert jo.main([str(tmp_path / "nowhere")]) == 1
    capsys.readouterr()
