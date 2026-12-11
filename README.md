# 📡 freelance-radar

24/7 freelance job radar: watches 11 sources for scraping / bots / automation
gigs and pushes matching orders to a Telegram bot. Runs for free on
**GitHub Actions** (this very repo, every 30 minutes) — no server needed.

## Sources

| # | Source | Type |
|---|--------|------|
| 1 | LaborX (`/jobs`) | crypto freelance board, SSR HTML |
| 2 | Reddit r/forhire, r/slavelabour, r/Jobs4Crypto… | JSON API |
| 3 | Remotive | public API |
| 4 | WeWorkRemotely | RSS |
| 5 | RemoteOK | public API |
| 6 | Jobicy | public API |
| 7 | Himalayas | public API |
| 8 | Hacker News «Ask HN: Who is hiring?» | Algolia API |
| 9 | Gibwork | onchain bounties, SSR |
| 10–11 | Telegram: @laborx, @web3hiring, @codenjobs | t.me/s/ previews |

## How it works

- `job_monitor.py` — fetchers for every source, keyword filter
  (regex with word boundaries — no «partners» matching «pars»),
  seen-id deduplication in `seen.json`, Telegram HTML cards.
- `.github/workflows/monitor.yml` — cron `*/30 * * * *`, installs deps,
  writes `.env` from repo secrets, runs one check, commits new state.
- First run indexes everything silently; later runs notify **only new**
  matching jobs. Employer posts only (HN self-promo/résumé spam filtered out).

## Telegram bot commands (local companion)

`/jobs` `/search <word>` `/applied` `/check` `/stats` `/gig` `/portfolio`
`/wallet` `/gib` `/help` — see `job_monitor.py`.

## Setup for your own copy

1. Create a Telegram bot via @BotFather, get `TELEGRAM_BOT_TOKEN`.
2. Write to your bot once, grab your `TELEGRAM_CHAT_ID` from getUpdates.
3. Fork the repo → Settings → Secrets and variables → Actions → add both
   secrets.
4. Enable Actions. Done — cards arrive every 30 min.

License: MIT
