"""Description lines from a release page."""

import re

from selectolax.lexbor import LexborHTMLParser

from .errors import ServiceError
from .web import Page

EXCERPT = 1500
FULL_TEXT = 6000
# Pages of Russian trackers use Russian words; the escapes keep this file in English.
RUSSIAN = (
    r"\u0432\u0438\u0434\u0435\u043e",  # video
    r"\u0430\u0443\u0434\u0438\u043e",  # audio
    r"\u0437\u0432\u0443\u043a",  # sound
    r"\u043f\u0435\u0440\u0435\u0432\u043e\u0434",  # translation
    r"\u043e\u0437\u0432\u0443\u0447",  # voiced, voice-over
    r"\u0441\u0443\u0431\u0442\u0438\u0442\u0440",  # subtitles
    r"\u043a\u0430\u0447\u0435\u0441\u0442\u0432\u043e",  # quality
    r"\u0444\u043e\u0440\u043c\u0430\u0442",  # format
)
KEYWORDS = re.compile(
    r"(?i)\b(" + "|".join(RUSSIAN) + r"|video|audio|translation|dub|voice|subtitle|subs\b|quality|format)"
)
CHARSET = re.compile(rb"(?i)<meta[^>]+charset=[\"']?([\w-]+)")
BLOCKS = "p, div, br, li, tr, td, th, h1, h2, h3, h4, h5, h6, dt, dd, pre, hr"
ROBOT_CHECK = re.compile(
    r"(?i)just a moment|checking your browser|ddos-guard|cf-challenge|g-recaptcha|h-captcha|cf-turnstile"
)


def decode(page: Page) -> str:
    """Decode by the declared charset; old trackers often declare none and use windows-1251."""
    declared = re.search(r"charset=[\"']?([\w-]+)", page.content_type, re.IGNORECASE)
    meta = CHARSET.search(page.content[:4096])
    names = [declared[1] if declared else None, meta[1].decode() if meta else None, "utf-8", "cp1251"]
    for name in names:
        try:
            if name:
                return page.content.decode(name)
        except (LookupError, UnicodeDecodeError):
            continue
    return page.content.decode("cp1251", "replace")


def page_text(html: str) -> str:
    tree = LexborHTMLParser(html)
    for node in tree.css("script, style, noscript, head, nav, form"):
        node.decompose()
    for node in tree.css(BLOCKS):
        node.insert_before("\n")
    text = tree.body.text() if tree.body else ""
    lines = (re.sub(r"\s+", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def describe(page: Page, full_text: bool) -> str:
    """Lines about video, sound, translation and subtitles, word for word."""
    html = decode(page)
    if page.status in (401, 403) or ROBOT_CHECK.search(html):
        if ROBOT_CHECK.search(html):
            raise ServiceError(
                "Tracker",
                "the page is protected from robots",
                "Repeating will not help. Rely on the title, the files and separate_tracks if there are any, and give the person the link page",
            )
        raise ServiceError("Tracker", "the page asks for a login", "Rely on the title and the files")
    if page.status >= 400:
        raise ServiceError("Tracker", f"the page answered with code {page.status}", "Rely on the title and the files")
    text = page_text(html)
    if full_text:
        found = cut(text, FULL_TEXT)
    else:
        lines = text.split("\n")
        picked = []
        for index, line in enumerate(lines):
            if KEYWORDS.search(line):
                # "Translation:" on its own line keeps its value on the next one.
                if line.endswith(":") and index + 1 < len(lines):
                    line = f"{line} {lines[index + 1]}"
                if line not in picked:
                    picked.append(line)
        found = cut("\n".join(picked), EXCERPT)
    if not found or (not full_text and re.search(r"(?i)type=[\"']?password", html) and len(text) < 500):
        if re.search(r"(?i)type=[\"']?password", html):
            raise ServiceError("Tracker", "the page asks for a login", "Rely on the title and the files")
        raise ServiceError("Tracker", "the page has no description lines", "Ask for full_text=true if data is missing")
    return found
