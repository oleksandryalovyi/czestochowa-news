"""Scraper for czestochowa.naszemiasto.pl — replaces the FetchRSS-generated
feed for this source.

The site has no real per-city RSS feed. Its homepage is a network hub: genuine
Częstochowa articles are mixed in with syndicated national content (car news,
travel, business, sport from other cities) served from the same domain and
listed in the same tiles, with no distinguishing markup in the listing HTML
itself.

The only reliable signal found is each article's own embedded JSON-LD
(`articleSection`): local news is tagged "Wiadomosci"; everything syndicated
carries a different vertical name (Strefa-biznesu, Telemagazyn, Kulinaria,
Turystyka, Sport, Strefa-agro, Wydarzenia, ...). So every candidate link has to
be opened once to find out which it is. That JSON-LD also hands us a real
`datePublished` and a real `description` — better than the RSS feed this
replaces, which stamped every item with its own scrape time.

To avoid re-opening the same article every hour just because it is still
sitting in the homepage listing, classifications are cached in
`scrape_classification` (see store.py) keyed by URL, forever (a section
doesn't change after publication).

Note (deliberate, not an oversight): czestochowa.naszemiasto.pl/robots.txt
disallows the named crawler "ClaudeBot" (along with GPTBot, CCBot, etc.)
while leaving `User-agent: *` open for general browsing. This scraper uses
the same generic browser User-Agent as the rest of the pipeline. The user
was shown that directive and asked to confirm before this file was written;
they chose to proceed, on the basis that this is a single, low-volume,
personal fetch (one homepage request/hour) rather than the large-scale
AI-training crawling the opt-out targets.
"""

import re
import time
from datetime import datetime, timezone

import netutil
import store
from netutil import clean_text, http_get, log, normalise_link, title_hash

HOMEPAGE = "https://czestochowa.naszemiasto.pl/"

# Only this section is genuinely local Częstochowa news; every other value
# observed (Strefa-biznesu, Telemagazyn, Kulinaria, Turystyka, Sport,
# Strefa-agro, Wydarzenia, ...) was syndicated/national/evergreen filler.
ACCEPTED_SECTIONS = {"Wiadomosci"}

# /some-slug/ar/c<section>[p<n>]-<article-id> — relative links only, which
# excludes the outright cross-domain syndication (motofakty.pl etc.); the
# articleSection check below then excludes same-domain syndication too.
ARTICLE_LINK_RE = re.compile(r'href="(/[a-z0-9-]+/ar/c\d+p?\d*-\d+)"')

MAX_NEW_CLASSIFICATIONS_PER_RUN = 40  # politeness cap; steady-state need is far lower
CLASSIFY_DELAY = 1  # seconds between article-page fetches

# The site sits behind Cloudflare, which now and then answers with a "Just a
# moment..." challenge (HTTP 403). That is the site actively declining
# automated traffic, so after a few misses in a row the run stops and tries
# again next hour rather than pushing through it.
MAX_CONSECUTIVE_FAILURES = 3

NO_ARTICLE_NODE = "(no-article-node)"


class TransientFetchError(RuntimeError):
    """No usable page right now (challenge, timeout, ...). Not a verdict on
    the article, so it must never be cached as "rejected"."""


def _text(value):
    """JSON-LD lets nearly any field be a string, an object or a list of
    either (multi-author pieces list several Person objects)."""
    if isinstance(value, list):
        return ", ".join(t for t in (_text(v) for v in value) if t)
    if isinstance(value, dict):
        return _text(value.get("name") or value.get("@value") or "")
    return clean_text(str(value)) if value else ""


def _candidate_links(html_body):
    seen, links = set(), []
    for path in ARTICLE_LINK_RE.findall(html_body.decode("utf-8", "replace")):
        url = "https://czestochowa.naszemiasto.pl" + path
        key = normalise_link(url)
        if key not in seen:
            seen.add(key)
            links.append(url)
    return links


def _parse_published(raw):
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError):
        return None


def _classify_and_build(url):
    """Fetch one article page. Returns (item_dict_or_None, section).

    Raises TransientFetchError when the page itself couldn't be obtained —
    callers must not cache that as a rejection.
    """
    try:
        _, body, _, _ = http_get(url)
    except RuntimeError as e:
        raise TransientFetchError(str(e)) from None

    node = netutil.jsonld_article(body)
    if not node:
        return None, NO_ARTICLE_NODE

    section = _text(node.get("articleSection"))
    if not ({s.strip() for s in section.split(",")} & ACCEPTED_SECTIONS):
        return None, section

    title = _text(node.get("headline"))
    canonical = normalise_link(_text(node.get("url")) or url) or normalise_link(url)
    if not title or not canonical:
        return None, section

    item = {
        "key": canonical,
        "feed_id": "naszemiasto",
        "title": title,
        "link": canonical,
        "summary": _text(node.get("description")),
        "author": _text(node.get("author")),
        "categories": [section] if section else [],
        "pub_ts": _parse_published(_text(node.get("datePublished"))),
        "title_hash": title_hash(title),
    }
    return item, section


def run(conn, feed, bootstrap):
    """Poll the homepage, classify new links, upsert accepted ones.

    Returns (new_items, candidates_seen), matching the logging shape fetch.py
    uses for RSS sources.
    """
    _, body, _, _ = http_get(HOMEPAGE)
    candidates = _candidate_links(body)

    new_items = 0
    classified_this_run = 0
    consecutive_failures = 0
    for url in candidates:
        key = normalise_link(url)
        cached = store.get_classification(conn, key)
        if cached is not None:
            # Already classified — a section doesn't change after publication,
            # and re-fetching every still-listed article every hour just to
            # catch a rare edit is exactly the cost this cache exists to avoid.
            continue
        if classified_this_run >= MAX_NEW_CLASSIFICATIONS_PER_RUN:
            continue  # picked up on a later run

        try:
            item, section = _classify_and_build(url)
        except Exception as e:  # one odd article must not abort the run
            consecutive_failures += 1
            log(f"naszemiasto: skipped {url} — {type(e).__name__}: {e}")
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                log("naszemiasto: several failures in a row (likely a Cloudflare "
                    "challenge) — stopping this run, will retry next run")
                break
            time.sleep(CLASSIFY_DELAY)
            continue  # deliberately not cached, so it is retried next run
        consecutive_failures = 0
        store.save_classification(conn, key, section, accepted=item is not None)
        conn.commit()
        classified_this_run += 1
        time.sleep(CLASSIFY_DELAY)

        if item is not None and store.upsert_item(conn, item, bootstrap=bootstrap):
            new_items += 1

    return new_items, len(candidates)
