"""The text of a release page. The server only takes it out of HTML, understanding it is the work of the agent."""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable

from selectolax.lexbor import LexborHTMLParser

from .cookies import site_of
from .errors import ServiceError
from .web import Page

SHORT_TEXT = 3000
# A post is kept whole. Without a post it is the text of the whole page, with comments and menus, so there is a limit.
WHOLE_PAGE = 10000
REMEMBERED = 6 * 60 * 60
MAX_REMEMBERED = 500
# Forums and trackers call the text of a post by one of these names; the first post is the description.
POST = ".post_body, .post-body, .postbody, .post_text, .post-text, .message-body, .messageContent"
CHARSET = re.compile(rb"(?i)<meta[^>]+charset=[\"']?([\w-]+)")
BLOCKS = "p, div, br, li, tr, td, th, h1, h2, h3, h4, h5, h6, dt, dd, pre, hr"
ROBOT_CHECK = re.compile(
    r"(?i)just a moment|checking your browser|ddos-guard|cf-challenge|g-recaptcha|h-captcha|cf-turnstile"
)


# Some sites answer a guest "there is no such topic" and only offer to log in.
LOGIN = re.compile(r"(?i)type=[\"']?password|href=[\"']?[^\"' >]*login")
LOGIN_ERROR = "the page asks for a login"
LOGIN_STEP = (
    "Rely on the title and the files. The person can give the server a cookie of this site, see set_site_cookie: "
    "suggest it once in a conversation"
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


def page_text(html: str) -> tuple[str, bool]:
    """The first post, or the whole page if there is nothing like a post, and whether it is a post."""
    tree = LexborHTMLParser(html)
    for node in tree.css("script, style, noscript, head, nav"):
        node.decompose()
    for node in tree.css("form"):
        # Some sites put the whole topic into a form.
        if node.css_first(POST) is None:
            node.decompose()
    for node in tree.css(BLOCKS):
        node.insert_before("\n")
    post = tree.css_first(POST)
    for node in (post, tree.body):
        lines = (re.sub(r"\s+", " ", line).strip() for line in (node.text() if node else "").splitlines())
        if text := "\n".join(line for line in lines if line):
            break
    return text, bool(post and node is post)


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def describe(page: Page, full_text: bool = True) -> str:
    """The description of the release, word for word."""
    html = decode(page)
    text, is_post = page_text(html)
    # The post is here, so a captcha or a login somewhere else on the page does not matter.
    if is_post and page.status < 300:
        return text if full_text else cut(text, SHORT_TEXT)
    if page.status in (401, 403) or ROBOT_CHECK.search(html):
        if ROBOT_CHECK.search(html):
            raise ServiceError(
                "Tracker",
                "the page is protected from robots",
                "Repeating will not help. Rely on the title, the files and separate_tracks if there are any, and give the person the link page",
            )
        raise ServiceError("Tracker", LOGIN_ERROR, LOGIN_STEP)
    if page.status >= 300:
        raise ServiceError("Tracker", f"the page answered with code {page.status}", "Rely on the title and the files")
    if len(text) < 500 and LOGIN.search(html):
        raise ServiceError("Tracker", LOGIN_ERROR, LOGIN_STEP)
    if not text:
        raise ServiceError("Tracker", "the page has no text", "Rely on the title and the files")
    return cut(text, WHOLE_PAGE if full_text else SHORT_TEXT)


class Descriptions:
    """Texts of pages that were read, so that a page is asked for once in several hours. Failures are not kept."""

    def __init__(self, fetch: Callable[[str, float], Awaitable[Page | str]]):
        self._fetch = fetch
        self._known: dict[str, tuple[float, str]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def forget(self, site: str) -> None:
        """The pages of the site, opened by http or by https."""
        name = site.partition("://")[2]
        for address in [a for a in self._known if site_of(a).partition("://")[2] == name]:
            del self._known[address]

    async def read(self, address: str, timeout: float, full_text: bool) -> str:
        # Two commands at the same time also ask for a page once.
        async with self._locks.setdefault(address, asyncio.Lock()):
            until, text = self._known.get(address, (0.0, ""))
            if time.monotonic() >= until:
                page = await self._fetch(address, timeout)
                if isinstance(page, str):
                    raise ServiceError("Tracker", "a magnet link instead of a page", "Rely on the title")
                text = describe(page)
                self._known.pop(address, None)
                self._known[address] = (time.monotonic() + REMEMBERED, text)
                while len(self._known) > MAX_REMEMBERED:
                    oldest = next(iter(self._known))
                    del self._known[oldest]
                    self._locks.pop(oldest, None)
        return text if full_text else cut(text, SHORT_TEXT)
