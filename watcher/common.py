"""Shared helpers: fetching with conditional GET, HTML to text, state files, Telegram."""
import hashlib
import html
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(os.environ.get("WATCH_HOME") or Path(__file__).resolve().parent.parent)  # tests point this at a temp copy
STATE = ROOT / "state"
DATA = ROOT / "docs" / "data"
UA = "Mozilla/5.0 (israel-feature-watch; +https://github.com)"


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


MAX_BYTES = 5_000_000


def allowed(url, domains):
    """Only https URLs on an official domain may be added to the watch list by the model."""
    from urllib.parse import urlparse
    u = urlparse(url or "")
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == d or host.endswith("." + d) for d in domains)


def fetch(url, etag=None, last_modified=None, timeout=40):
    """Return (status, body_text, etag, last_modified). status 304 means unchanged, body None."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.8"})
    if etag:
        req.add_header("If-None-Match", etag)
    if last_modified:
        req.add_header("If-Modified-Since", last_modified)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError("page larger than 5MB, skipped")
            charset = r.headers.get_content_charset() or "utf-8"
            return r.status, raw.decode(charset, "replace"), r.headers.get("ETag"), r.headers.get("Last-Modified")
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return 304, None, etag, last_modified
        raise


class _Text(HTMLParser):
    BLOCK = {"p", "div", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "br", "section", "article", "dt", "dd"}
    SKIP = {"script", "style", "noscript", "svg", "head"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_to_lines(text):
    """Visible text of a page as a list of normalized, non-empty lines."""
    p = _Text()
    p.feed(text)
    lines = []
    for ln in "".join(p.out).split("\n"):
        ln = re.sub(r"\s+", " ", html.unescape(ln)).strip()
        if ln:
            lines.append(ln)
    return lines


def sha(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def telegram(text):
    """Send a message to Yehuda's own bot. Prints instead when secrets are missing (local runs)."""
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("[telegram skipped]\n" + text)
        return False
    for i in range(0, len(text), 3900):
        body = json.dumps({"chat_id": chat, "text": text[i:i + 3900], "disable_web_page_preview": True}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body,
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=30).read()
    return True
