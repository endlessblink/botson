"""What an event link shows to anyone, without logging in.

Only public pages: http(s), no cookies, no private or local addresses (checked again on
every redirect), a small size and a short time limit. The page is a stranger's text: it
only ever becomes content for the reader, which turns it into a draft a person reviews.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from .shared_events import member_cfg

logger = logging.getLogger(__name__)

_URL = re.compile(r"https?://[^\s<>\"'«»]+", re.I)


def link_cfg() -> dict:
    return member_cfg().get("link") or {}


def find_links(text: str | None) -> list[str]:
    """Web addresses written in the message, trailing punctuation dropped, in order, once each."""
    out = []
    for m in _URL.finditer(str(text or "")):
        url = m.group(0).rstrip(".,;:!?)]}")
        if url not in out:
            out.append(url)
    return out


def _public_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
                                 or ip.is_reserved or ip.is_unspecified)


async def _public_host(host: str, port: int) -> bool:
    """Every address the name points to is on the public internet."""
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return _public_ip(host)
    except ValueError:
        pass
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    addresses = {info[4][0] for info in infos}
    return bool(addresses) and all(_public_ip(a) for a in addresses)


class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.meta, self.ld = "", {}, []
        self._in_title = self._in_ld = False
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            if key and a.get("content") and key not in self.meta:
                self.meta[key] = a["content"]
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self._in_ld, self._buf = True, []

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._in_ld:
            self._in_ld = False
            self.ld.append("".join(self._buf))

    def handle_data(self, data):
        if self._in_title and not self.title:
            self.title = data
        elif self._in_ld:
            self._buf.append(data)


def _events_in(node, found: list) -> None:
    if isinstance(node, list):
        for item in node:
            _events_in(item, found)
    elif isinstance(node, dict):
        kind = node.get("@type")
        kinds = kind if isinstance(kind, list) else [kind]
        if any(isinstance(k, str) and k.endswith("Event") for k in kinds):
            found.append(node)
        for key in ("@graph", "mainEntity", "itemListElement"):
            if key in node:
                _events_in(node[key], found)


def _place(loc) -> str:
    if isinstance(loc, list):
        loc = loc[0] if loc else ""
    if isinstance(loc, str):
        return loc
    if not isinstance(loc, dict):
        return ""
    address = loc.get("address")
    if isinstance(address, dict):
        address = ", ".join(str(address.get(k) or "") for k in ("streetAddress", "addressLocality") if address.get(k))
    return ", ".join(p for p in (str(loc.get("name") or ""), str(address or "")) if p.strip())


def _clean(value) -> str:
    return " ".join(str(value or "").split())


def page_details(html: str) -> dict:
    """title / start / place / description from what any visitor sees; login walls count as nothing."""
    page = _Page()
    try:
        page.feed(html)
        page.close()
    except Exception:  # broken markup: whatever was read so far
        pass
    events: list = []
    for raw in page.ld:
        try:
            _events_in(json.loads(raw), events)
        except (ValueError, RecursionError):
            continue
    ev = events[0] if events else {}
    m = page.meta
    out = {
        "title": _clean(ev.get("name") or m.get("og:title") or m.get("twitter:title") or page.title),
        "start": _clean(ev.get("startDate") or m.get("event:start_time") or m.get("startdate")),
        "place": _clean(_place(ev.get("location"))),
        "description": str(ev.get("description") or m.get("og:description") or m.get("twitter:description")
                           or m.get("description") or "").strip(),
    }
    ignore = [str(w).casefold() for w in link_cfg().get("ignore_texts") or []]
    for key in ("title", "description"):
        if any(w and w in out[key].casefold() for w in ignore):
            out[key] = ""
    limit = int(member_cfg().get("max_description_chars", 1500))
    out["description"] = out["description"][:limit]
    return {k: v for k, v in out.items() if v}


async def fetch_public_page(url: str) -> dict:
    """The page's public event details ({} when there is nothing, or it may not be read)."""
    import httpx

    cfg = link_cfg()
    if not cfg.get("enabled", True):
        return {}
    max_bytes = int(cfg.get("max_kb", 600)) * 1024
    headers = {"User-Agent": str(cfg.get("user_agent") or "BotsonEventReader"), "Accept": "text/html",
               "Accept-Language": "he,en;q=0.8"}
    timeout = float(cfg.get("timeout_s", 8))
    for _hop in range(int(cfg.get("max_redirects", 3)) + 1):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or parts.username or parts.password:
            return {}
        try:
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            return {}
        if not await _public_host(parts.hostname or "", port):
            logger.info("[event_link] not a public address, not read")
            return {}
        try:
            # A new client every hop: nothing a page sets (cookies) is ever sent anywhere.
            async with httpx.AsyncClient(follow_redirects=False, timeout=timeout, headers=headers,
                                         trust_env=False) as client:
                async with client.stream("GET", url) as res:
                    if res.is_redirect and res.headers.get("location"):
                        url = urljoin(url, res.headers["location"])
                        continue
                    if res.status_code != 200 or "html" not in res.headers.get("content-type", "").lower():
                        logger.info("[event_link] page answered %s, not read", res.status_code)
                        return {}
                    body = b""
                    async for chunk in res.aiter_bytes():
                        body += chunk
                        if len(body) >= max_bytes:
                            body = body[:max_bytes]
                            break
                    encoding = res.encoding or "utf-8"
        except (httpx.HTTPError, OSError, ValueError) as exc:
            logger.info("[event_link] page not read: %s", type(exc).__name__)
            return {}
        details = page_details(body.decode(encoding, errors="replace"))
        logger.info("[event_link] page read: %s", {k: len(v) for k, v in details.items()})
        return details
    return {}


def page_block(url: str, details: dict) -> str:
    """What the reader is told about the page, worded in config."""
    cfg = link_cfg()
    names = cfg.get("page_fields") or {}
    lines = "\n".join(f"{names.get(k, k)}: {v}" for k, v in details.items())
    return str(cfg.get("page_block") or "").replace("{url}", url).replace("{fields}", lines)
