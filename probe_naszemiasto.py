#!/usr/bin/env python3
"""One-off probe: can this machine reach czestochowa.naszemiasto.pl, or does
Cloudflare challenge it? Used from GitHub Actions to test datacenter IPs.
Touches no database."""

import sys
import time

import scrape_naszemiasto as sn
from netutil import http_get


def main():
    try:
        _, body, _, _ = http_get(sn.HOMEPAGE)
    except RuntimeError as e:
        print(f"HOMEPAGE FAILED: {e}")
        return 1
    links = sn._candidate_links(body)
    print(f"homepage OK, {len(links)} candidate links")

    ok = blocked = 0
    for url in links[:8]:
        try:
            item, section = sn._classify_and_build(url)
            ok += 1
            print(f"OK      {section:<20} {url}")
        except sn.TransientFetchError as e:
            blocked += 1
            print(f"BLOCKED {e} {url}")
        time.sleep(1)
    print(f"RESULT: {ok} articles fetched, {blocked} blocked")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
