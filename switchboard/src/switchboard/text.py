"""Text helpers shared by channels and core (Telegram measures UTF-16 units)."""

MAX_UNITS = 3500  # Telegram allows 4096 UTF-16 code units per message


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def truncate(text: str, link: str, limit: int = MAX_UNITS) -> str:
    """Cut text to `limit` UTF-16 units (Telegram's measure), ending with `link`."""
    if utf16_len(text) <= limit:
        return text
    suffix = f"\n… (truncated) {link}".rstrip()
    budget = limit - utf16_len(suffix)
    cut = used = 0
    for char in text:
        width = 2 if ord(char) > 0xFFFF else 1
        if used + width > budget:
            break
        used += width
        cut += 1
    return text[:cut] + suffix
