"""The Jo token values a doc page inlines (087 T5; spec R14).

A served doc page loads nothing, so it cannot link `web-ui/src/styles/
tokens.css`. Its CSS carries the values instead, light by default and dark
under `prefers-color-scheme: dark`. `tests/test_087_tokens.py` compares every
value here with `tokens.css`, so a token change fails a test instead of
drifting.
"""

# The light theme: tokens.css's `:root[data-theme="light"]` block.
LIGHT = {
    "bg": "#f9faf9",
    "surface-1": "#fdfefd",
    "surface-2": "#f3f4f3",
    "surface-3": "#e0e1e0",
    "border-subtle": "rgb(0 0 0 / 0.04)",
    "border": "rgb(0 0 0 / 0.06)",
    "border-strong": "rgb(0 0 0 / 0.08)",
    "text": "#0a0a0a",
    "text-2": "#323232",
    "text-3": "#646464",
    "accent": "#005c17",
    "accent-bubble": "#effaf2",
    "on-accent": "#ffffff",
    "working": "#004fc0",
    "attention": "#5f4800",
    "success": "#005c17",
    "danger": "#b01600",
    "info": "#005748",
    "on-danger": "#ffffff",
    "control-border": "#828282",
    "scrim": "rgb(0 0 0 / 0.24)",
    "working-surface": "color-mix(in srgb, var(--working) 8%, transparent)",
    "attention-surface": "color-mix(in srgb, var(--attention) 8%, transparent)",
    "success-surface": "color-mix(in srgb, var(--success) 8%, transparent)",
    "danger-surface": "color-mix(in srgb, var(--danger) 8%, transparent)",
    "info-surface": "color-mix(in srgb, var(--info) 8%, transparent)",
}

# The dark theme: the same names from tokens.css's first `:root` block.
DARK = {
    "bg": "#151615",
    "surface-1": "#272827",
    "surface-2": "#343534",
    "surface-3": "#444544",
    "border-subtle": "rgb(255 255 255 / 0.04)",
    "border": "rgb(255 255 255 / 0.06)",
    "border-strong": "rgb(255 255 255 / 0.08)",
    "text": "#f6f6f6",
    "text-2": "#d0d0d0",
    "text-3": "#bebebe",
    "accent": "#76e190",
    "accent-bubble": "#243f2b",
    "on-accent": "#151615",
    "working": "#b7d5ff",
    "attention": "#f3d784",
    "success": "#9aefaf",
    "danger": "#ffc6bd",
    "info": "#97e9db",
    "on-danger": "#151615",
    "control-border": "color-mix(in srgb, var(--text) 40%, transparent)",
    "scrim": "rgb(0 0 0 / 0.4)",
    "working-surface": "color-mix(in srgb, var(--working) 14%, transparent)",
    "attention-surface": "color-mix(in srgb, var(--attention) 14%, transparent)",
    "success-surface": "color-mix(in srgb, var(--success) 14%, transparent)",
    "danger-surface": "color-mix(in srgb, var(--danger) 14%, transparent)",
    "info-surface": "color-mix(in srgb, var(--info) 14%, transparent)",
}

# Theme-free values, from tokens.css's first `:root` block.
SHARED = {
    "working-edge": "color-mix(in srgb, var(--working) 40%, transparent)",
    "attention-edge": "color-mix(in srgb, var(--attention) 40%, transparent)",
    "success-edge": "color-mix(in srgb, var(--success) 40%, transparent)",
    "danger-edge": "color-mix(in srgb, var(--danger) 40%, transparent)",
    "info-edge": "color-mix(in srgb, var(--info) 40%, transparent)",
    "font": (
        '"Inter Variable", ui-sans-serif, -apple-system, "SF Pro Text", Inter,'
        " system-ui, sans-serif"
    ),
    "mono": 'ui-monospace, "SF Mono", "JetBrains Mono", monospace',
    "fs-xs": "12px",
    "fs-13": "13px",
    "fs-sm": "14px",
    "fs-md": "16px",
    "fs-lg": "20px",
    "fs-xl": "28px",
    "lh": "1.5",
    "s1": "4px",
    "s2": "8px",
    "s3": "12px",
    "s4": "16px",
    "s5": "24px",
    "s6": "32px",
    "r-sm": "8px",
    "r-md": "12px",
    "r-sheet": "14px",
    "r-pill": "999px",
    "content-max": "46rem",
    "tap": "44px",
    "safe-b": "env(safe-area-inset-bottom)",
    "safe-t": "env(safe-area-inset-top)",
}

# R20: figures are drawn once, light, so their card (and the source shown
# in place of an undrawn figure) keeps the light values in both themes.
FIGURE = {
    "figure-card": LIGHT["surface-1"],
    "figure-text": LIGHT["text-2"],
    "figure-text-3": LIGHT["text-3"],
    "figure-code": LIGHT["surface-2"],
}


def _decls(values: dict[str, str]) -> str:
    return "".join(f"--{name}:{value};" for name, value in values.items())


def css() -> str:
    """The `:root` custom properties: light, then dark under the media query."""
    return (
        f":root{{color-scheme:light;{_decls(LIGHT)}{_decls(SHARED)}"
        f"{_decls(FIGURE)}}}"
        "@media (prefers-color-scheme: dark){"
        f":root{{color-scheme:dark;{_decls(DARK)}}}}}"
    )
