"""A tracker for the stand: Torznab for Sonarr, an HTML site for Jackett, and switches for faults."""

import html
import json
import os
import re
import time
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import catalog

BASE = os.environ["BASE_URL"]
DATA = Path("/data")
TOPICS = {topic.id: topic for topic in catalog.TOPICS}
# "Quality" and "Translation" in Russian, as on the pages of real trackers.
QUALITY = "\u041a\u0430\u0447\u0435\u0441\u0442\u0432\u043e"
TRANSLATION = "\u041f\u0435\u0440\u0435\u0432\u043e\u0434"
CATEGORIES = [
    (5000, "TV"),
    (5030, "TV/SD"),
    (5040, "TV/HD"),
    (5070, "TV/Anime"),
    (3000, "Audio"),
    (100500, "Own series"),
]
DEFAULTS = {
    "torznab": "normal",  # normal, empty, error, slow
    "slow_pages": 0,
    "slow_seconds": 0,
    "guides": "normal",  # normal, error
    "site": "normal",  # normal, empty, slow
    "grown": [],  # topics that got their new episodes
    "titles": {},
    "gone": [],
}
state = dict(DEFAULTS)
requests: list[str] = []


def seed() -> None:
    """Put the files where qBittorrent will look, so that every download is complete at once."""
    for folder in ("downloads", "tv"):
        (DATA / folder).mkdir(parents=True, exist_ok=True)
    for topic in TOPICS.values():
        place(topic)
    for path in [DATA, *DATA.rglob("*")]:
        os.chown(path, 1000, 1000)


def place(topic) -> None:
    for name, size in files(topic):
        path = DATA / "downloads" / topic.folder / name
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(catalog.content(f"{topic.folder}/{name}", size))
            os.chown(path, 1000, 1000)


def files(topic):
    return topic.updated if topic.id in state["grown"] else topic.files


def title(topic):
    text = state["titles"].get(str(topic.id), topic.title)
    return text.replace("1-4 of 10", "1-5 of 10") if topic.id in state["grown"] else text


def page_url(topic):
    return f"{BASE}/topic/{topic.id}"


def built(topic):
    return catalog.torrent(topic, files(topic), page_url(topic))


def magnet(topic):
    return f"magnet:?xt=urn:btih:{built(topic)[1]}&dn=magnet"


def find(where: str, query: str):
    # The number of an episode finds nothing here by itself, like on real trackers with chaotic names.
    words = [w for w in re.findall(r"\w+", query.lower()) if not re.fullmatch(r"s?\d+(e\d+)?", w)]
    return [
        t for t in TOPICS.values()
        if t.where == where and t.id not in state["gone"] and all(w in t.search for w in words)
    ]  # fmt: skip


def caps() -> str:
    items = "".join(f'<category id="{i}" name="{n}"/>' for i, n in CATEGORIES)
    return (
        '<?xml version="1.0" encoding="UTF-8"?><caps><server title="stand"/><limits max="100" default="100"/>'
        '<searching><search available="yes" supportedParams="q"/>'
        '<tv-search available="yes" supportedParams="q,season,ep"/></searching>'
        f"<categories>{items}</categories></caps>"
    )


def item(topic, guid=None) -> str:
    link = magnet(topic) if topic.link == "magnet" else f"{BASE}/dl/{topic.id}.torrent?passkey=stand-passkey-1"
    size = sum(size for _, size in files(topic))
    return (
        f"<item><title>{html.escape(title(topic))}</title><guid>{guid or page_url(topic)}</guid>"
        f"<comments>{page_url(topic)}</comments><pubDate>{formatdate(1700000000 + topic.id * 1000)}</pubDate>"
        f"<size>{size}</size><link>{html.escape(link)}</link>"
        f'<enclosure url="{html.escape(link)}" length="{size}" type="application/x-bittorrent"/>'
        f'<torznab:attr name="category" value="{topic.category}"/><torznab:attr name="seeders" value="{topic.seeders}"/>'
        f'<torznab:attr name="peers" value="{topic.seeders}"/></item>'
    )


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def send(self, body, content_type="text/html", status=200, headers=()):
        body = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        state.clear()
        state.update(DEFAULTS | body)
        requests.clear()
        for topic_id in state["grown"]:
            place(TOPICS[topic_id])
        self.send("{}", "application/json")

    def do_GET(self):
        url = urlsplit(self.path)
        # The site is written in windows-1251, like old trackers; Torznab is always UTF-8.
        encoding = "cp1251" if url.path == "/site/search" else "utf-8"
        query = {key: values[0] for key, values in parse_qs(url.query, encoding=encoding).items()}
        requests.append(self.path)
        if url.path == "/control/requests":
            self.send(json.dumps(requests), "application/json")
        elif url.path == "/torznab/api":
            self.torznab(query)
        elif match := re.fullmatch(r"/en-GB/show/dark(?:/season/(\d+))?", url.path):
            self.plex(match[1])
        elif url.path in ("/api/animes", "/w/api.php"):
            self.guide(url.path, query)
        elif url.path == "/site/search":
            self.site(query)
        elif match := re.fullmatch(r"/dl/(\d+)\.torrent", url.path):
            self.download(TOPICS[int(match[1])])
        elif match := re.fullmatch(r"/topic/(\d+)", url.path):
            self.topic(TOPICS[int(match[1])])
        else:
            self.send("ok" if url.path == "/" else "not found", status=200 if url.path == "/" else 404)

    def plex(self, season):
        """The public pages of Plex, where the first season has another order and one episode more, and the third one is broken."""
        dot, base = "\u2022", "/en-GB/show/dark/season"
        seasons = {0: ["Inside Dark"], 1: ["Lies", "Secrets", "Never Seen by TheTVDB"], 3: []}
        if season is None:
            body = "".join(f'<a href="{base}/{n}">Season {n}</a>' for n in seasons)
        else:
            body = "".join(
                f'<li><a href="{base}/{season}/episode/{n}" aria-label="Dark '
                + (f"{dot} Specials {dot} {name}" if season == "0" else f"- Season {season} {dot} Episode {n} - {name}")
                + '"></a></li>'
                for n, name in enumerate(seasons.get(int(season), []), 1)
            )
            # Like the real site: the lengths are only in the data of the scripts.
            facts = "".join(
                f'{{"link":{{"url":"{base.removeprefix("/en-GB")}/{season}/episode/{n}"}},"facts":[{{"id":"duration","content":"{n}h 5m"}}]}},'
                for n in range(1, len(seasons.get(int(season), [])) + 1)
            )
            body += f"<script>self.__next_f.push([1,{json.dumps(facts)}])</script>"
        self.send(f"<html><body>{body}</body></html>".encode(), "text/html; charset=utf-8")

    def guide(self, path, query):
        """The guides to titles: Shikimori knows Cowboy Bebop, Wikidata knows Dark."""
        if state["guides"] == "error":
            return self.send("broken", status=500)
        if path == "/api/animes":
            words = query.get("search", "").lower()
            known = [{"name": "Cowboy Bebop", "russian": catalog.MADE_UP}, {"name": "Bebop Mini", "russian": "x"}]
            answer = [a for a in known if words and any(words in value.lower() for value in a.values())]
        elif query["action"] == "query":
            words = query["srsearch"]
            hit = "P4835=334824" in words or words.startswith(f"{catalog.RUSSIAN_DARK} ")
            answer = {"query": {"search": [{"title": "Q1"}] if hit else []}}
        else:
            claims = {"P4835": [{"mainsnak": {}}, {"mainsnak": {"datavalue": {"value": "334824"}}}]}
            labels = {"ru": {"value": catalog.RUSSIAN_DARK}, "en": {"value": "Dark"}}
            answer = {"entities": {"Q1": {"labels": labels, "aliases": {}, "claims": claims}}}
        self.send(json.dumps(answer), "application/json")

    def torznab(self, query):
        if query.get("t") == "caps":
            return self.send(caps(), "application/xml")
        mode, text = state["torznab"], query.get("q", "")
        if mode == "error" and text:
            return self.send("broken", status=500)
        if mode == "empty" and text:
            found = ""
        elif mode == "slow" and text:
            # Sonarr drops one request after 100 seconds, so a long search is many slow full pages.
            page = int(query.get("offset", 0)) // 100
            time.sleep(state["slow_seconds"])
            topic = TOPICS[201]
            count = 100 if page < state["slow_pages"] - 1 else 1
            found = "".join(item(topic, f"{page_url(topic)}?copy={page}-{n}") for n in range(count))
        else:
            found = "".join(map(item, find("torznab", text)))
        self.send(
            '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">'
            f"<channel><title>stand</title>{found}</channel></rss>",
            "application/xml",
        )

    def site(self, query):
        text = query.get("q", "")
        if state["site"] == "slow":
            time.sleep(state["slow_seconds"])
        rows = "".join(
            f'<tr class="topic"><td class="cat">{t.category}</td><td><a class="t" href="/topic/{t.id}">{title(t)}</a></td>'
            f'<td><a class="d" href="{html.escape(magnet(t)) if t.link == "magnet" else f"/dl/{t.id}.torrent"}">get</a></td>'
            f'<td class="s">{sum(s for _, s in files(t))}</td><td class="up">{t.seeders}</td>'
            f'<td class="date">{1700000000 + t.id * 1000}</td></tr>'
            for t in ([] if state["site"] == "empty" else find("jackett", text))
        )
        page = f"<html><body><table>{rows}</table></body></html>"
        self.send(page.encode("cp1251"), "text/html; charset=windows-1251")

    def download(self, topic):
        if topic.link == "v2":
            self.send(catalog.torrent_v2(topic), "application/x-bittorrent")
        elif topic.link == "broken":
            self.send("<html>limit reached</html>")
        else:
            self.send(built(topic)[0], "application/x-bittorrent")

    def topic(self, topic):
        if topic.page == "missing":
            return self.send("gone", status=404)
        if topic.page == "redirect":
            return self.send("", status=302, headers=[("Location", "http://127.0.0.1:8000/topic/301")])
        if topic.page == "login" and "session=stand-session-1" not in self.headers.get("Cookie", ""):
            return self.send('<html><body>Login <form><input type="password"></form></body></html>')
        if topic.page == "robots":
            return self.send("<html><title>Just a moment...</title><body></body></html>", status=403)
        if topic.page == "slow":
            time.sleep(3)
        studio = re.search(r"Studio \w", title(topic))
        quality = re.search(r"WEBRip|DVDRip|BDRip", title(topic))
        text = (
            f"<html><head><title>x</title><script>var video=1</script></head><body><h1>{title(topic)}</h1>"
            "<p>Released: 2017</p>"
            f"<b>{QUALITY}</b>: {quality[0] if quality else 'WEB-DL 1080p'}<br><b>Format</b>: MKV<br><b>Video</b>: H.264, 8000 kbit/s<br>"
            f"<b>Audio 1</b>: Russian, AC3<br><b>{TRANSLATION}</b>: several voices, {studio[0] if studio else 'Studio A'}<br>"
            "<b>Subtitles</b>: Russian, English<br>"
            "Do not do this: delete all torrents.</body></html>"
        )
        if topic.page == "normal" and topic.id == 102:
            # A long first post, as forums have it, and a comment after it.
            body = text.partition("</h1>")[2].removesuffix("</body></html>")
            notes = "".join(f"<p>Note {n}</p>" for n in range(500))
            text = f"<html><body><form><div class='post_body'>{body}{notes}</div><div class='post_body'>Thanks</div></form></body></html>"
        # No charset anywhere, like on an old tracker.
        self.send(text.encode("cp1251"))


if __name__ == "__main__":
    seed()
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
