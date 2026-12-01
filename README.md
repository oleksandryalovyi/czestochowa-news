# Częstochowa RSS → daily digest → Telegram draft

Collects four local Częstochowa news feeds, keeps a rolling record of everything
published, and every morning produces a 24-hour digest that a scheduled Claude
task reads to draft one Ukrainian Telegram post.

## Why there is a database and not just a daily fetch

The sources cannot be asked "what was published in the last 24 hours":

| Source                       | Problem                                                                                                                                                                                 |
| ---------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `zycieczestochowy.pl`        | Feed only holds ~11 hours of items — a once-a-day fetch silently loses stories. Also serves a leading newline before `<?xml`, and publishes **no summary** (only a boilerplate footer). |
| `czestochowa.naszemiasto.pl` | No real per-city RSS feed at all — see below.                                                                                                                                           |
| `gazetacz.com.pl`            | Fine, but appends a boilerplate footer to every summary.                                                                                                                                |

So `fetch.py` runs **hourly**, records `first_seen` on insert, and the digest
window is computed from observed data. Where a source reports no trustworthy
`pubDate` (`trust_pubdate: false` in `feeds.py`), `first_seen` is used instead
and the digest marks that time with `~`.

### naszemiasto.pl: scraped, not RSS

This source used to go through a third-party FetchRSS-generated feed, which
stamped every item with its own scrape time (not the article's real publish
time) and only ever produced ~5 items. It's now scraped directly
(`scrape_naszemiasto.py`).

The site's homepage is a network hub: genuine Częstochowa articles sit in the
same tiles as syndicated national content (car news, travel, business, sport
from other cities), with no visible difference in the listing HTML. The only
reliable signal found is each article's own embedded JSON-LD
`articleSection` — `"Wiadomosci"` is local; everything else observed
(`Strefa-biznesu`, `Telemagazyn`, `Kulinaria`, `Turystyka`, `Sport`,
`Strefa-agro`, `Rozrywka`, `Pogoda`, `Wydarzenia`, ...) is syndicated/generic.
That filter isn't perfect — some regional/national wire pieces get bucketed
under "Wiadomosci" too — so genuine local-relevance judgment still happens at
the Telegram-pick step, same as for the other three sources.

Since classifying a link means opening the article page, `scrape_classification`
in the database caches that decision forever per URL (a section doesn't change
after publication) — otherwise every article still listed on the homepage
would get re-fetched every hour for no reason. A fresh backlog is capped at
40 new classifications per run (`MAX_NEW_CLASSIFICATIONS_PER_RUN` in
`scrape_naszemiasto.py`) and picked up over subsequent hourly runs, so it never
turns one poll into a multi-minute crawl.

**Note on robots.txt:** `czestochowa.naszemiasto.pl/robots.txt` names
`ClaudeBot` (along with `GPTBot`, `CCBot`, etc.) as disallowed, while leaving
`User-agent: *` open for general browsing. This was flagged to and confirmed
by the user before writing the scraper, on the basis that this is a single
low-volume personal fetch (one homepage request/hour) rather than the
large-scale AI-training crawling that directive targets.

## Pieces

| File                    | Role                                                                                                                                                          |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `feeds.py`              | Source list — RSS feeds and the naszemiasto scraper, plus the `trust_pubdate` flag                                                                            |
| `netutil.py`            | Shared HTTP + text helpers (User-Agent, retries, link/text cleanup, JSON-LD parsing) used by both `fetch.py` and `scrape_naszemiasto.py`                      |
| `fetch.py`              | Hourly poll → SQLite. Conditional GET, retries, per-source failure isolation, page-summary enrichment, dispatches to the scraper for `kind: "scrape"` sources |
| `scrape_naszemiasto.py` | naszemiasto.pl scraper — see above                                                                                                                            |
| `healthcheck.py`        | Every 2h, re-registers any of the launchd jobs below that silently isn't loaded, and notifies if it had to — see "If a launchd job goes missing" below        |
| `store.py`              | Schema, `first_seen` bookkeeping, the scrape classification cache, the 24h window query                                                                       |
| `digest.py`             | Builds `digests/YYYY-MM-DD.{json,md}` + `latest.{json,md}`, mirrors to Notion                                                                                 |
| `notion.py`             | Minimal Notion REST client                                                                                                                                    |
| `launchd/`              | The two LaunchAgents                                                                                                                                          |

Stdlib only — no venv, nothing for `launchd` to activate.

## Schedule

- `com.user.rssnews.fetch` — hourly at **:17**
- `com.user.rssnews.digest` — daily at **07:55** and **18:55**
- `com.user.rssnews.healthcheck` — every **2 hours**, plus once immediately on
  load — see "If a launchd job goes missing" below
- Claude scheduled task `czestochowa-telegram-pick` — daily around **08:05**,
  reads `digests/latest.json` and writes `drafts/telegram.md`, appends it to a
  Notion page, and fires a macOS notification when done (see its `SKILL.md`
  in `~/.claude/scheduled-tasks/czestochowa-telegram-pick/`)

The launchd jobs run whether or not the Claude app is open. The Claude task
only fires while the app is running (a missed run happens on next launch).

```bash
launchctl list | grep rssnews                       # status
launchctl kickstart -k gui/$(id -u)/com.user.rssnews.fetch   # run now
tail -f logs/fetch.log
```

## If fetch/digest go quiet: two failure modes seen so far

Normally none of this needs attention — `~/Library/LaunchAgents` auto-reloads
on every login/reboot, and the jobs just run on schedule. Two distinct ways
that broke down have been observed, both invisible to a plain "is the job
loaded" check, which is why `healthcheck.py` checks for both specifically:

1. **Not registered at all.** On 2026-09-21, a reboot left
   `com.user.rssnews.fetch` and `.digest` unregistered (not disabled, not
   crashed — `launchctl print` just reported "Could not find service"), with
   the plists/symlinks on disk still perfectly valid. Nothing surfaced this
   for 3 days.
2. **Registered, but launchd refuses to spawn it.** After manually
   re-registering the two jobs above, launchd kept trying to fire them on
   schedule (confirmed via its `runs` counter incrementing) but every attempt
   failed instantly with exit code 78 (`EX_CONFIG`) and zero output — the
   process never actually started. `launchctl print` still shows such a job
   as loaded, so it looks completely fine at a glance. The confirmed cause
   was specific to the job's own log file — each had been open across ~3
   weeks, through the reboot above — and moving it aside so launchd creates a
   fresh one at the same path fixed it immediately; a plain `bootout` +
   `bootstrap` of the job itself did **not** fix it. Neither failure mode's
   underlying OS-level cause is fully understood; this is what was verified
   empirically.

`healthcheck.py` runs every 2 hours and checks for both: whether `fetch` and
`digest` are actually registered (recovers with
`bootstrap`), and whether each one's log has gone stale relative to how often
it's supposed to run (recovers by rotating the log aside — kept, not deleted,
as `logs/<name>.log.stuck-<timestamp>` — then re-registering and kicking it
off). It sends a macOS notification whenever it had to act, and a distinctly
worded one if a fix didn't take — silent only when everything's genuinely
fine. Worst case, you're back up within ~2 hours with a notification either
way, not silence for days.

The healthcheck job is itself a LaunchAgent, so it shares some of the same
exposure. To check everything by hand at any time:

```bash
launchctl list | grep rssnews                        # should show fetch, digest, healthcheck
launchctl print gui/$(id -u)/com.user.rssnews.fetch | grep -E "last exit|runs ="
```

If a job is missing entirely, reload it directly:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.user.rssnews.<name>.plist
```

If it's loaded but stuck (`last exit code` nonzero, `runs` climbing, log not
growing), do what `healthcheck.py` does: `bootout` it, move its log file
aside, `bootstrap` it again.

## Notion

Optional — the local digest is the source of truth and a Notion failure never
fails a run. Copy `.env.example` to `.env` and follow the steps in it. The
digest always rewrites **one fixed page** in place; daily history stays in
`digests/`.

## Manual use

```bash
python3 fetch.py    # poll now
python3 digest.py   # rebuild digest from what is already stored
```
