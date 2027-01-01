"""
Job Monitor — watches freelance boards for new orders and pings Telegram.

Sources:
  * LaborX  (https://laborx.com/jobs)          — crypto freelance board, SSR HTML
  * Reddit  (r/forhire, r/slavelabour, ...)    — JSON API, [Hiring] posts
  * Remotive / RemoteOK / WeWorkRemotely       — remote dev jobs (API + RSS)
  * Jobicy / Himalayas                        — remote jobs, public APIs
  * Hacker News "Ask HN: Who is hiring?"      — monthly thread, Algolia API

New listings that match KEYWORDS are sent to your Telegram via the Bot API
(plain HTTP, no bot framework needed). Already-seen job ids are stored in
seen.json, so you only get notified once per job.

Setup:
    cp .env.example .env     # put your bot token + chat id (from @userinfobot)
    python job_monitor.py            # one check
    python job_monitor.py --loop 300 # re-check every 5 minutes
    python job_monitor.py --all      # notify about every new job, no keywords

Get the values:
    TELEGRAM_BOT_TOKEN — create a bot with @BotFather
    TELEGRAM_CHAT_ID   — write to your bot once, then open
                         https://api.telegram.org/bot<TOKEN>/getUpdates
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
STATE_PATH = Path(os.getenv("STATE_PATH", "seen.json"))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}

LABORX_URL = "https://laborx.com/jobs"
SUBREDDITS = ["forhire", "slavelabour", "Jobs4Crypto", "BinanceExchange"]

# Regex patterns (case-insensitive), matched against title + snippet.
# Word boundaries keep out junk like "partners" for "pars" or
# "automotive" for "automat". Empty list = notify about all.
KEYWORDS = [
    r"scrap",
    r"pars(?:e|er|es|ing)\b",
    r"\bbots?\b", r"chatbots?", r"telegram", r"discord",
    r"python", r"c\s*#|csharp", r"\.net\b", r"javascript|node\.?js",
    r"automat(?:e|es|ed|ing|ion)\b",
    r"data extraction", r"spider", r"selenium", r"playwright", r"crawl",
    r"\bsql\b", r"mysql|postgres|sqlite|mongodb", r"database",
    r"api integration", r"back[- ]?end", r"puppeteer", r"n8n",
    r"workflow automation", r"data entry", r"webhook",
    r"freelance", r"contract",
]
KEYWORD_RES = [re.compile(p, re.I) for p in KEYWORDS]

# Gig platforms (per-order work) stay keyword-only. Vacancy boards above
# flooded the chat with full-time corporate roles (VP, sales manager...)
# that merely mention python/database/automation, so a board listing only
# counts when it reads like an order: a contract/freelance marker present
# and no full-time corporate title.
GIG_SOURCES = {"LaborX", "Gibwork", "HN Hiring", "Reddit", "V2EX 外包",
               "TG LaborX", "TG Web3hiring", "TG Codenjobs", "Superteam Earn",
               "Stacker News", "FL.ru", "FreelanceRU"}
CONTRACT_RES = [re.compile(p, re.I) for p in
                (r"contract", r"freelance", r"part[- ]?time", r"\bgig\b",
                 r"one[- ]?time", r"bounty", r"\bfix(?:ed)?[- ]price\b", r"\$")]
FULLTIME_RES = [re.compile(p, re.I) for p in
                (r"full[- ]?time", r"\bsenior\b", r"\bprincipal\b", r"\blead\b",
                 r"\bhead\b", r"\bchief\b", r"\bdirector\b", r"\bvp\b",
                 r"\bmanager\b", r"\barchitect\b", r"\brecruiter\b",
                 r"\bintern\b", r"\bvacancy\b", r"\bhiring manager\b")]


def board_ok(j: "Job") -> bool:
    """Vacancy-board listing passes only as a real order, not a vacancy."""
    text = f"{j.title} {j.snippet}".lower()
    if any(p.search(text) for p in FULLTIME_RES):
        return False
    return any(p.search(text) for p in CONTRACT_RES)

SOURCE_ICONS = {
    "LaborX": "💼", "Gibwork": "⛓️", "HN Hiring": "🟠", "Remotive": "🏠",
    "WWR": "🌍", "RemoteOK": "🚀", "Jobicy": "🧭", "Himalayas": "🏔️",
    "TG LaborX": "📣", "TG Web3hiring": "📣", "TG Codenjobs": "📣",
    "Python.org": "🐍", "Superteam Earn": "🎯", "Stacker News": "⚡", "V2EX 外包": "🇨🇳",
    "FL.ru": "🇷🇺", "FreelanceRU": "🇷🇺",
}

TELEGRAM_CHANNELS = ["laborx", "web3hiring", "codenjobs"]

log = logging.getLogger("monitor")


@dataclass
class Job:
    source: str
    key: str          # stable unique id
    title: str
    url: str
    date: str
    budget: str
    snippet: str

    def matches(self, patterns: list[re.Pattern]) -> bool:
        haystack = f"{self.title} {self.snippet}".lower()
        return not patterns or any(p.search(haystack) for p in patterns)

    def message(self) -> str:
        """Telegram-ready HTML: clear 'new order' card per source."""
        def esc(s: str) -> str:
            return html.escape(s, quote=False)

        icon = SOURCE_ICONS.get(self.source, "🔔")
        lines = [f"{icon} <b>НОВЫЙ ЗАКАЗ</b> · {esc(self.source)}", ""]
        lines.append(f"<b>{esc(self.title)}</b>")
        meta = []
        if self.budget:
            meta.append(f"💰 {esc(self.budget)}")
        if self.date:
            meta.append(f"🕒 {esc(self.date)}")
        if meta:
            lines.append("   ".join(meta))
        if self.snippet:
            clean = BeautifulSoup(self.snippet, "html.parser") \
                .get_text(" ", strip=True)
            clean = re.sub(r"\s+", " ", clean).strip()[:280]
            if clean:
                lines += ["", esc(clean)]
        lines += ["", f"🔗 {self.url}"]
        return "\n".join(lines)


# ------------------------------------------------------------------- sources
def fetch_superteam() -> list[Job]:
    """Superteam Earn public bounty API: Solana ecosystem gigs paid in
    USDC, free to enter, Global eligibility. Content-creating bounties
    (X threads, articles, videos) are skipped — they need a social-media
    presence the user does not have."""
    resp = requests.get(
        "https://earn.superteam.fun/api/listings/?filter=bounties&take=40",
        headers=HEADERS, timeout=30)
    resp.raise_for_status()
    content_re = re.compile(
        r"x thread|\bthread\b|article|video|animat|meme|writing|content"
        r"|\binternships?\b",
        re.I)
    jobs = []
    for it in resp.json():
        if it.get("status") != "OPEN":
            continue
        title = it.get("title") or ""
        slug = it.get("slug") or ""
        if not slug or content_re.search(title):
            continue
        deadline = (it.get("deadline") or "")[:10]
        subs = (it.get("_count") or {}).get("Submission", 0)
        sponsor = (it.get("sponsor") or {}).get("name", "")
        jobs.append(Job(
            source="Superteam Earn",
            key=f"superteam:{it.get('id')}",
            title=title,
            url=f"https://earn.superteam.fun/{slug}",
            date=deadline,
            budget=f"${it.get('rewardAmount', '?')} {it.get('token', '')}".strip(),
            snippet=(f"Sponsor {sponsor}. {subs} submissions. "
                     f"Deadline {deadline}."),
        ))
    return jobs


def fetch_stackernews() -> list[Job]:
    """Stacker News bounties (paid in sats). The API is unreachable from
    the user's IP, so this source only feeds the GitHub Actions runs and
    degrades to silence locally. Only bounties posted in the last 6 hours
    are returned, so the first server-side run does not replay history."""
    try:
        query = {"query": '{ items(sort: "recent", limit: 30) '
                          '{ items { id title bounty createdAt url } } }'}
        r = requests.post("https://api.stacker.news/api/graphql",
                          json=query, headers=HEADERS, timeout=25)
        r.raise_for_status()
    except Exception as e:
        log.warning("stacker news unreachable: %s", str(e)[:80])
        return []
    from datetime import datetime, timedelta, timezone
    horizon = datetime.now(timezone.utc) - timedelta(hours=6)
    jobs = []
    for p in r.json().get("data", {}).get("items", {}).get("items", []):
        bounty = p.get("bounty") or 0
        if not bounty:
            continue
        created_raw = p.get("createdAt")
        try:
            created = (datetime.fromtimestamp(int(created_raw), tz=timezone.utc)
                       if str(created_raw).isdigit()
                       else datetime.fromisoformat(str(created_raw).replace("Z", "+00:00")))
        except (ValueError, TypeError):
            continue
        if created < horizon:
            continue
        jobs.append(Job(
            source="Stacker News",
            key=f"sn:{p.get('id')}",
            title=p.get("title") or "",
            url=p.get("url") or f"https://stacker.news/items/{p.get('id')}",
            date=created.strftime("%d.%m %H:%M"),
            budget=f"{bounty} sats",
            snippet="Bitcoin/Lightning community bounty. Free to enter.",
        ))
    return jobs


def fetch_v2ex() -> list[Job]:
    """V2EX /go/outsourcing: China's live outsourcing board (SSR, no login).
    Only [需求找人] (client-side) posts; freelancer ads ([个人接单]) skipped."""
    try:
        resp = requests.get("https://www.v2ex.com/go/outsourcing",
                            headers={**HEADERS, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
                            timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.warning("v2ex unreachable: %s", str(e)[:80])
        return []
    soup = BeautifulSoup(resp.text, "html.parser")
    key = re.compile(r"爬虫|采集|机器人|自动化|脚本|数据|telegram|电报|bot|"
                     r"python|javas|node|网站|小程序|api|接口|监控", re.I)
    jobs = []
    for a in soup.select("a[href*='/t/']"):
        title = a.get_text(" ", strip=True)
        href = a.get("href", "")
        if len(title) < 12 or "/go/outsourcing/t/" not in href:
            continue
        if not title.startswith("[需求找人]") and "外包" not in title[:6]:
            continue
        if not key.search(title):
            continue
        tid = re.search(r"/t/(\d+)", href)
        jobs.append(Job(
            source="V2EX 外包",
            key=f"v2ex:{tid.group(1) if tid else href[-12:]}",
            title=title[:120],
            url="https://www.v2ex.com" + href.split("#")[0],
            date="",
            budget="",
            snippet="China outsourcing board. Budgets often stated inside.",
        ))
    return jobs[:8]


def fetch_laborx() -> list[Job]:
    """Parse the server-rendered listing at laborx.com/jobs.

    The marketplace was shut down around 2027-01-01 (fde-marketplace
    returns 404, the root shows a "LaborX AI" waitlist). Keep the parser
    in case jobs come back after the relaunch.
    """
    resp = requests.get(LABORX_URL, headers=HEADERS, timeout=30,
                        allow_redirects=True)
    if resp.status_code == 404 or "Join the waitlist" in resp.text[:20000]:
        log.warning("laborx: marketplace is gone, skipping source")
        return []
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    job_link = re.compile(r"^/jobs/.+-\d+$")
    date_re = re.compile(r"(\d+ (?:hours?|days?|minutes?) ago"
                         r"|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w* \d{1,2}, \d{4})", re.I)

    jobs: list[Job] = []
    seen_keys: set[str] = set()
    for a in soup.select("a[href]"):
        href = a.get("href", "")
        if not job_link.match(href):
            continue
        key = href.rsplit("-", 1)[-1]          # the numeric id is stable
        if key in seen_keys:
            continue
        seen_keys.add(key)

        card = a.find_parent("article") or a.find_parent("li") or a.parent
        card_text = card.get_text(" | ", strip=True) if card else ""
        parts = [p.strip() for p in card_text.split(" | ") if p.strip()]

        title = a.get_text(strip=True)
        m = date_re.search(card_text)
        date = m.group(1) if m else ""

        # Budget is the last numeric-looking part before "See details".
        budget = ""
        for i, part in enumerate(parts):
            if part.lower() == "see details" and i > 0:
                cand = parts[i - 1].replace(",", "")
                if re.fullmatch(r"[\d.]+", cand):
                    budget = parts[i - 1]
                break

        snippet = next(
            (p for p in parts if len(p) > 80 and p != title), ""
        )
        jobs.append(Job(
            source="LaborX",
            key=f"laborx:{key}",
            title=title,
            url="https://laborx.com" + href,
            date=date,
            budget=budget,
            snippet=snippet,
        ))
    log.info("laborx: %s jobs parsed", len(jobs))
    return jobs


def fetch_reddit() -> list[Job]:
    """Fetch new posts from several subreddits via the public JSON API."""
    jobs: list[Job] = []
    for sub in SUBREDDITS:
        url = f"https://www.reddit.com/r/{sub}/new.json?limit=25"
        try:
            resp = requests.get(
                url,
                headers={"User-Agent": f"job-monitor/1.0 (personal use)"},
                timeout=30,
            )
            if resp.status_code != 200:
                log.warning("reddit r/%s -> HTTP %s", sub, resp.status_code)
                continue
            for child in resp.json().get("data", {}).get("children", []):
                post = child["data"]
                title = post.get("title", "")
                is_hiring = "[hiring]" in title.lower()
                is_task = post.get("link_flair_text", "").lower() == "task"
                if not (is_hiring or is_task):
                    continue  # skip [for hire] self-promo posts
                jobs.append(Job(
                    source=f"r/{sub}",
                    key=f"reddit:{post.get('id')}",
                    title=title,
                    url="https://www.reddit.com" + post.get("permalink", ""),
                    date=time.strftime(
                        "%Y-%m-%d %H:%M",
                        time.gmtime(post.get("created_utc", 0)),
                    ),
                    budget="",
                    snippet=(post.get("selftext", "") or "")[:400],
                ))
        except (requests.RequestException, ValueError) as exc:
            log.warning("reddit r/%s failed: %s", sub, exc)
    log.info("reddit: %s hiring posts parsed", len(jobs))
    return jobs


# ------------------------------------------------------------------- notify
def send_telegram(text: str) -> bool:
    """Send one HTML-formatted message; False when not configured/failure."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        return resp.ok
    except requests.RequestException as exc:
        log.warning("telegram send failed: %s", exc)
        return False


def fetch_jobicy() -> list[Job]:
    """Jobicy public API — remote jobs board."""
    jobs: list[Job] = []
    try:
        resp = requests.get(
            "https://jobicy.com/api/v2/remote-jobs?count=50&industry=dev",
            headers=HEADERS, timeout=30)
        if resp.status_code != 200:
            log.warning("jobicy -> HTTP %s", resp.status_code)
            return jobs
        for item in resp.json().get("jobs", []):
            jobs.append(Job(
                source="Jobicy",
                key=f"jobicy:{item.get('id')}",
                title=f"{item.get('jobTitle', '')} @ {item.get('companyName', '')}",
                url=item.get("url", ""),
                date=(item.get("pubDate") or "")[:10],
                budget="",
                snippet=(item.get("jobExcerpt") or "")[:400],
            ))
    except (requests.RequestException, ValueError) as exc:
        log.warning("jobicy failed: %s", exc)
    log.info("jobicy: %s jobs", len(jobs))
    return jobs


def fetch_himalayas() -> list[Job]:
    """Himalayas public API — remote jobs."""
    jobs: list[Job] = []
    try:
        resp = requests.get("https://himalayas.app/jobs/api?limit=50",
                            headers=HEADERS, timeout=30)
        if resp.status_code != 200:
            log.warning("himalayas -> HTTP %s", resp.status_code)
            return jobs
        for item in resp.json().get("jobs", []):
            desc = BeautifulSoup(item.get("description") or "", "html.parser")
            jobs.append(Job(
                source="Himalayas",
                key=f"himalayas:{item.get('guid') or item.get('id')}",
                title=f"{item.get('title', '')} @ {item.get('companyName', '')}",
                url=item.get("applicationLink") or item.get("guid", ""),
                date=str(item.get("pubDate") or "")[:10],
                budget="",
                snippet=desc.get_text(" ", strip=True)[:400],
            ))
    except (requests.RequestException, ValueError) as exc:
        log.warning("himalayas failed: %s", exc)
    log.info("himalayas: %s jobs", len(jobs))
    return jobs


def fetch_hn_hiring() -> list[Job]:
    """Latest 'Ask HN: Who is hiring?' thread, fresh comments via Algolia."""
    jobs: list[Job] = []
    try:
        resp = requests.get(
            "https://hn.algolia.com/api/v1/search_by_date"
            "?tags=story,author_whoishiring&hitsPerPage=8",
            headers=HEADERS, timeout=30)
        if resp.status_code != 200:
            log.warning("hn stories -> HTTP %s", resp.status_code)
            return jobs
        stories = [h for h in resp.json().get("hits", [])
                   if re.match(r"^Ask HN: Who is hiring\?", h.get("title", ""))]
        if not stories:
            return jobs
        story_id = stories[0]["objectID"]
        resp2 = requests.get(
            f"https://hn.algolia.com/api/v1/search_by_date"
            f"?tags=comment,story_{story_id}&hitsPerPage=50",
            headers=HEADERS, timeout=30)
        if resp2.status_code != 200:
            log.warning("hn comments -> HTTP %s", resp2.status_code)
            return jobs
        for hit in resp2.json().get("hits", []):
            text = BeautifulSoup(hit.get("comment_text") or "",
                                 "html.parser").get_text(" ", strip=True)
            text = text.replace("\u2019", "'")   # curly -> plain apostrophe
            # "Who wants to be hired" self-promo comments leak in via
            # search: skip résumé/relocation-style posts (we want employers).
            if re.search(r"willing to relocate|r[ée]sum[ée]|resume/cv|"
                         r"wrong thread|please delete|\bdelete this\b",
                         text[:300], re.I):
                continue
            # Co-founder hunts and equity-only posts are not paid gigs; the
            # same for one-person service ads (their pitch, not a hire).
            if re.search(r"co-?founder|\bcto\b|chief technical officer|"
                         r"equity[- ]only|\| equity\b|100% equity|"
                         r"commission[- ]only",
                         text[:400], re.I):
                continue
            # Full-time postings are not freelance orders.
            if re.search(r"full[- ]time", text[:400], re.I):
                continue
            if re.search(r"one-person\b|\bmy (small )?(practice|agency|"
                         r"shop|studio)\b|practice: i\b|"
                         r"\bi (reconcile|audit|review|manage) your\b",
                         text[:300], re.I):
                continue
            # self-intros ("Hi, I'm a ... developer") are freelancers,
            # not employers; same for applicant chatter
            if re.match(r"(hi|hello)\b.{0,40}\b(i'm|i am)\b"
                        r"|^i'm an?|^i am an?",
                         text[:200], re.I | re.S):
                continue
            if re.search(r"^i?\s*(applied\b|looking forward|would love to"
                         r" connect|i (just )?applied|sent (you )?(an )?email)",
                         text[:150], re.I):
                continue
            # Applicant replies to hiring posts and freelancer ads in
            # reply threads: never a job offer.
            if re.search(r"\bi (have |had )?applied\b|seeking work\b|"
                         r"\bfor hire\b|\bfor-hire\b",
                         text[:150], re.I):
                continue
            if re.match(r"(hi|hello)\b.{0,60}\bi\b (read|saw|found|came)",
                        text[:120], re.I | re.S):
                continue
            first_line = text.split(" | ")[0][:90]
            if len(first_line.strip()) < 8:
                continue
            ascii_ratio = (sum(1 for c in first_line if c.isascii())
                           / len(first_line))
            if ascii_ratio < 0.8 or first_line.count("?") > 2:
                continue                     # unicode soup / masked spam
            jobs.append(Job(
                source="HN Hiring",
                key=f"hn:{hit.get('objectID')}",
                title=first_line,
                url=f"https://news.ycombinator.com/item?id={hit.get('objectID')}",
                date=(hit.get("created_at") or "")[:10],
                budget="",
                snippet=text[:400],
            ))
    except (requests.RequestException, ValueError) as exc:
        log.warning("hn failed: %s", exc)
    log.info("hn hiring: %s comments", len(jobs))
    return jobs


def fetch_gibwork() -> list[Job]:
    """gib.work homepage — recent onchain bounties, SSR HTML."""
    jobs: list[Job] = []
    try:
        resp = requests.get("https://gib.work/", headers=HEADERS, timeout=30)
        if resp.status_code != 200:
            log.warning("gibwork -> HTTP %s", resp.status_code)
            return jobs
        soup = BeautifulSoup(resp.text, "html.parser")
        seen: set[str] = set()
        for a in soup.select('a[href^="/bounty/"]'):
            uid = a.get("href", "").rsplit("/", 1)[-1]
            if not uid or uid in seen:
                continue
            seen.add(uid)
            card = a.find_parent("div") or a
            jobs.append(Job(
                source="Gibwork",
                key=f"gib:{uid}",
                title=a.get_text(" ", strip=True)[:90] or "Bounty",
                url="https://gib.work/bounty/" + uid,
                date="",
                budget="",
                snippet=card.get_text(" ", strip=True)[:200],
            ))
    except requests.RequestException as exc:
        log.warning("gibwork failed: %s", exc)
    log.info("gibwork: %s bounties", len(jobs))
    return jobs


# --------------------------------------------------------------------- bot UI
WALLET_PATH = Path(os.getenv("WALLET_PATH", "wallet.txt"))
GIB_WALLET_PATH = Path("gib_wallet.txt")
OFFSET_PATH = Path("bot_offset.json")
APPLICATIONS_PATH = Path("applications.json")
STATS_PATH = Path("stats.json")
GIG_URL = ("https://laborx.com/gigs/i-will-build-a-web-scraper-bot-or-"
           "automation-in-python-c-or-javascript-129857")
PORTFOLIO_URL = "https://github.com/alexreeddev/python-automation-portfolio"
GOAL_USD = 200
GOAL_DEADLINE = "2026-12-31"
TRON_ADDR_RE = re.compile(r"\bT[1-9A-HJ-NP-Za-km-z]{33}\b")
SOL_ADDR_RE = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")


def load_applications() -> list[dict]:
    if APPLICATIONS_PATH.exists():
        try:
            return json.loads(APPLICATIONS_PATH.read_text())
        except ValueError:
            return []
    return []


def add_application(title: str, url: str, budget: str, note: str = "") -> None:
    apps = load_applications()
    apps.append({"title": title, "url": url, "budget": budget,
                 "note": note, "at": time.strftime("%Y-%m-%d %H:%M")})
    APPLICATIONS_PATH.write_text(json.dumps(apps, ensure_ascii=False, indent=1))


def load_stats() -> dict:
    if STATS_PATH.exists():
        try:
            return json.loads(STATS_PATH.read_text())
        except ValueError:
            pass
    return {"notified": 0, "last_check": ""}


def save_stats(**kw) -> None:
    st = load_stats()
    st.update(kw)
    STATS_PATH.write_text(json.dumps(st))

WALLET_HELP = (
    "Кошелёк ещё не задан.\n"
    "Просто отправь мне сюда свой адрес USDT TRC-20 "
    "(строка начинается на T, 34 символа) — я запомню его."
)
WALLET_SAVED = (
    "✅ Кошелёк USDT TRC-20 сохранён:\n{addr}\n\n"
    "Это и есть «хэш», который ты кидаешь клиенту для оплаты.\n"
    "Проверить в любой момент: /wallet"
)
GIB_SAVED = (
    "✅ Кошелёк Gibwork сохранён:\n{addr}\n\n"
    "Это внутренний кошелёк платформы Gibwork (Solana) — на него "
    "капают выплаты за баунти. Показать: /gib"
)
BOT_HELP = (
    "Я присылаю новые заказы с freelance-площадок "
    "(LaborX, Remotive, WWR, RemoteOK, Jobicy, Himalayas, HN, Gibwork).\n\n"
    "Команды:\n"
    "/jobs — свежие заказы под наш стек прямо сейчас\n"
    "/search <i>слово</i> — поиск по LaborX (пример: /search parser)\n"
    "/applied — куда уже отправлены отклики\n"
    "/check — проверить все площадки немедленно\n"
    "/stats — счётчики: заказов видно, откликов, до цели\n"
    "/gig — наш гиг на LaborX\n"
    "/portfolio — портфолио на GitHub\n"
    "/wallet — USDT TRC-20 (для клиентов)\n"
    "/gib — кошелёк Gibwork (Solana)\n\n"
    "Записать адрес: пришли USDT TRC-20 (T…) как есть, "
    "или «gib + адрес» для Gibwork."
)


def fmt_job_card(j: "Job") -> str:
    """Compact one-block card for /jobs and /search output."""
    esc = lambda s: html.escape(s, quote=False)
    icon = SOURCE_ICONS.get(j.source, "🔔")
    head = f"{icon} <b>{esc(j.title[:80])}</b>"
    meta = []
    if j.budget:
        meta.append(f"💰 {esc(j.budget)}")
    if j.date:
        meta.append(f"🕒 {esc(j.date)}")
    if meta:
        head += "\n" + "   ".join(meta)
    return f"{head}\n🔗 {j.url}"


def cmd_jobs(query: str = "") -> str:
    """/jobs (our keywords) or /search <query> — live LaborX + Gibwork scan."""
    try:
        jobs = fetch_laborx() + fetch_gibwork()
    except requests.RequestException:
        return "⚠️ Не смог получить список заказов, попробуй ещё раз."
    if query:
        q = query.lower()
        hits = [j for j in jobs if q in f"{j.title} {j.snippet}".lower()]
        label = f"Результаты по «{html.escape(query)}»"
    else:
        hits = [j for j in jobs if j.matches(KEYWORD_RES)]
        label = "Свежее под наш стек"
    if not hits:
        return f"{label}: ничего не нашлось. Монитор продолжит смотреть."
    cards = [fmt_job_card(j) for j in hits[:5]]
    more = f"\n\n…и ещё {len(hits) - 5}" if len(hits) > 5 else ""
    return f"<b>{label}</b> ({len(hits)}):\n\n" + "\n\n".join(cards) + more


def cmd_applied() -> str:
    apps = load_applications()
    if not apps:
        return "Откликов пока нет (или я о них не знаю)."
    cards = []
    for a in reversed(apps[-8:]):
        budget = f" · 💰 {html.escape(str(a['budget']))}" if a.get("budget") else ""
        note = f"\n{html.escape(a['note'])}" if a.get("note") else ""
        cards.append(
            f"📤 <b>{html.escape(a['title'][:70])}</b>{budget}\n"
            f"🕒 {html.escape(a['at'])}{note}\n🔗 {a['url']}"
        )
    return f"<b>Отправлено откликов: {len(apps)}</b>\n\n" + "\n\n".join(cards)


def cmd_stats() -> str:
    st = load_stats()
    known = load_state()
    days_left = max(0, (time.mktime(time.strptime(GOAL_DEADLINE, "%Y-%m-%d"))
                        - time.time()) / 86400)
    earned = st.get("earned_usd", 0)
    return (
        f"📊 <b>Статистика</b>\n"
        f"Площадок в мониторинге: 8 живых источников\n"
        f"Заказов в базе: {len(known)}\n"
        f"Уведомлений отправлено: {st.get('notified', 0)}\n"
        f"Откликов отправлено: "
        f"{max(st.get('applied', 0), len(load_applications()))}\n"
        f"Последняя проверка: {st.get('last_check') or '—'}\n\n"
        f"🎯 Цель: ${earned}/${GOAL_USD} · осталось {int(days_left)} дн."
    )


def cmd_check() -> str:
    try:
        n = check_once(notify_all=False)
    except requests.RequestException as exc:
        return f"⚠️ Проверка не удалась: {exc}"
    save_stats(last_check=time.strftime("%d.%m %H:%M"))
    return (f"✅ Проверил все площадки: новых подходящих — {n}. "
            f"Если что-то было — карточки выше.")


def tg_api(method: str, params: dict | None = None) -> dict:
    """Call a Telegram Bot API method, return parsed JSON ({} on failure)."""
    if not TELEGRAM_BOT_TOKEN:
        return {}
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}",
            json=params or {}, timeout=15,
        )
        return resp.json() if resp.ok else {}
    except requests.RequestException as exc:
        log.warning("telegram %s failed: %s", method, exc)
        return {}


def handle_update(update: dict) -> None:
    """React to one bot command / message from the owner."""
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat_id = str(msg.get("chat", {}).get("id", ""))
    if not TELEGRAM_CHAT_ID or chat_id != TELEGRAM_CHAT_ID:
        return                      # ignore strangers
    text = (msg.get("text") or "").strip()
    lower = text.lower()

    if lower.startswith("/jobs"):
        send_telegram(cmd_jobs())
    elif lower.startswith("/search"):
        send_telegram(cmd_jobs(query=text[7:].strip()))
    elif lower.startswith("/applied"):
        send_telegram(cmd_applied())
    elif lower.startswith("/stats"):
        send_telegram(cmd_stats())
    elif lower.startswith("/check"):
        send_telegram(cmd_check())
    elif lower.startswith("/gig"):
        send_telegram(f"💼 Наш гиг на LaborX:\n{GIG_URL}")
    elif lower.startswith("/portfolio"):
        send_telegram(f"📦 Портфолио на GitHub:\n{PORTFOLIO_URL}")
    elif lower.startswith("/wallet"):
        addr = (WALLET_PATH.read_text().strip()
                if WALLET_PATH.exists() else "")
        send_telegram(
            f"Кошелёк USDT TRC-20:\n{addr}\n\n"
            "Кидай этот адрес клиентам для оплаты."
            if addr else WALLET_HELP
        )
    elif lower.startswith("/gib"):
        m = SOL_ADDR_RE.search(text[4:])
        if m:
            GIB_WALLET_PATH.write_text(m.group(0))
            send_telegram(GIB_SAVED.format(addr=m.group(0)))
        else:
            addr = (GIB_WALLET_PATH.read_text().strip()
                    if GIB_WALLET_PATH.exists() else "")
            send_telegram(
                f"Кошелёк Gibwork (Solana):\n{addr}\n\n"
                "Выплаты за баунти капают на него."
                if addr else
                "Кошелёк Gibwork ещё не записан. Скопируй адрес из "
                "приложения (Wallet → адрес) и пришли «/gib + адрес»."
            )
    elif lower.startswith(("/help", "/start")):
        send_telegram(BOT_HELP)
    elif lower.startswith("/"):
        send_telegram("Не знаю такую команду — /help покажет список.")
    elif lower.startswith(("gib", "гиб")):
        m = SOL_ADDR_RE.search(text[3:])
        if m:                       # "gib <address>" = save Gibwork wallet
            GIB_WALLET_PATH.write_text(m.group(0))
            send_telegram(GIB_SAVED.format(addr=m.group(0)))
    else:
        m = TRON_ADDR_RE.search(text)
        if m:                       # a bare TRON address = save wallet
            WALLET_PATH.write_text(m.group(0))
            send_telegram(WALLET_SAVED.format(addr=m.group(0)))


def poll_commands() -> None:
    """Fetch pending bot messages (non-blocking) and answer them."""
    offset = 0
    if OFFSET_PATH.exists():
        try:
            offset = int(OFFSET_PATH.read_text())
        except ValueError:
            offset = 0
    data = tg_api("getUpdates",
                  {"offset": offset, "timeout": 0, "limit": 20})
    for update in data.get("result", []):
        try:
            handle_update(update)
        except Exception as exc:            # never let one update kill the loop
            log.warning("update handler failed: %s", exc)
        offset = update["update_id"] + 1
    OFFSET_PATH.write_text(str(offset))


def fetch_pythonorg() -> list[Job]:
    """python.org official jobs board — RSS feed."""
    jobs: list[Job] = []
    try:
        resp = requests.get("https://www.python.org/jobs/feed/rss/",
                            headers=HEADERS, timeout=30)
        if resp.status_code != 200:
            log.warning("python.org -> HTTP %s", resp.status_code)
            return jobs
        soup = BeautifulSoup(resp.text, "xml")
        for item in soup.find_all("item")[:25]:
            title = item.find("title").get_text(strip=True) \
                if item.find("title") else ""
            link = item.find("link")
            desc = item.find("description")
            jobs.append(Job(
                source="Python.org",
                key=f"pyorg:{link.get_text(strip=True) if link else title}",
                title=title[:90],
                url=link.get_text(strip=True) if link else "",
                date="",
                budget="",
                snippet=(BeautifulSoup(desc.get_text(" ", strip=True),
                                       "html.parser").get_text(" ", strip=True)
                         if desc else "")[:300],
            ))
    except (requests.RequestException, ValueError) as exc:
        log.warning("python.org failed: %s", exc)
    log.info("python.org: %s jobs", len(jobs))
    return jobs


TG_PROMO_RES = [re.compile(p, re.I) for p in
                (r"sell this", r"how to (offer|deliver|build|sell)",
                 r"you could (offer|build|sell)", r"copy this idea",
                 r"a real service selling", r"\bразбор\b", r"вдохновени[ея]",
                 r"idea for your (gig|service)", r"как продавать",
                 r"как упаковыва(ть|ют)", r"пример услуг[ии]")]


def fetch_telegram() -> list[Job]:
    """Public Telegram channel previews (t.me/s/<name>) — SSR HTML."""
    jobs: list[Job] = []
    for chan in TELEGRAM_CHANNELS:
        try:
            resp = requests.get(f"https://t.me/s/{chan}",
                                headers=HEADERS, timeout=30)
            if resp.status_code != 200:
                log.warning("tg @%s -> HTTP %s", chan, resp.status_code)
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            for msg in soup.select(".tgme_widget_message"):
                post_id = msg.get("data-post", "")            # chan/12345
                text_el = msg.select_one(".tgme_widget_message_text")
                if not post_id or not text_el:
                    continue
                text = text_el.get_text(" ", strip=True)
                if len(text) < 40:                            # skip noise
                    continue
                if any(p.search(text) for p in TG_PROMO_RES):
                    continue                                   # promo/idea posts
                jobs.append(Job(
                    source=f"TG {chan.capitalize()}",
                    key=f"tg:{post_id}",
                    title=text.split(". ")[0][:90],
                    url=f"https://t.me/{post_id}",
                    date="",
                    budget="",
                    snippet=text[:400],
                ))
        except requests.RequestException as exc:
            log.warning("tg @%s failed: %s", chan, exc)
        log.info("tg @%s: %s posts", chan,
                 sum(1 for j in jobs if j.key.startswith(f"tg:{chan}/")))
    return jobs


# --------------------------------------------------------------------- state
def fetch_remotive() -> list[Job]:
    """Remotive public JSON API — remote jobs board."""
    jobs: list[Job] = []
    try:
        resp = requests.get("https://remotive.com/api/remote-jobs?limit=50",
                            headers=HEADERS, timeout=30)
        if resp.status_code != 200:
            log.warning("remotive -> HTTP %s", resp.status_code)
            return jobs
        for item in resp.json().get("jobs", []):
            jobs.append(Job(
                source="Remotive",
                key=f"remotive:{item.get('id')}",
                title=item.get("title", ""),
                url=item.get("url", ""),
                date=(item.get("publication_date") or "")[:10],
                budget="",
                snippet=(item.get("description") or "")[:400],
            ))
    except (requests.RequestException, ValueError) as exc:
        log.warning("remotive failed: %s", exc)
    log.info("remotive: %s jobs", len(jobs))
    return jobs


def fetch_weworkremotely() -> list[Job]:
    """WeWorkRemotely programming jobs RSS feed."""
    jobs: list[Job] = []
    try:
        resp = requests.get(
            "https://weworkremotely.com/categories/remote-programming-jobs.rss",
            headers=HEADERS, timeout=30)
        if resp.status_code != 200:
            log.warning("weworkremotely -> HTTP %s", resp.status_code)
            return jobs
        soup = BeautifulSoup(resp.text, "xml")
        for item in soup.find_all("item")[:40]:
            title = (item.find("title").get_text(strip=True)
                     if item.find("title") else "")
            #Titles look like "Full Stack Developer12 Sep 2024" — strip date tail
            title = re.sub(r"\d{1,2}\s+\w{3}\s+\d{4}$", "", title).strip()
            link = item.find("link")
            jobs.append(Job(
                source="WWR",
                key=f"wwr:{(link.get_text(strip=True) if link else title)[:120]}",
                title=title,
                url=link.get_text(strip=True) if link else "",
                date="",
                budget="",
                snippet=((item.description.get_text(strip=True)
                          if item.description else "") or "")[:400],
            ))
    except (requests.RequestException, ValueError) as exc:
        log.warning("weworkremotely failed: %s", exc)
    log.info("weworkremotely: %s jobs", len(jobs))
    return jobs


def fetch_remoteok() -> list[Job]:
    """RemoteOK public JSON API."""
    jobs: list[Job] = []
    try:
        resp = requests.get("https://remoteok.com/api",
                            headers={"User-Agent": UA}, timeout=30)
        if resp.status_code != 200:
            log.warning("remoteok -> HTTP %s", resp.status_code)
            return jobs
        for item in resp.json()[1:40]:  # first element is legal notice
            if not isinstance(item, dict):
                continue
            jobs.append(Job(
                source="RemoteOK",
                key=f"remoteok:{item.get('slug') or item.get('id')}",
                title=item.get("position", ""),
                url=item.get("url", ""),
                date=(item.get("date") or "")[:10],
                budget=f"${item.get('salary_min')}-{item.get('salary_max')}"
                       if item.get("salary_min") else "",
                snippet=" /".join(item.get("tags") or [])[:200],
            ))
    except (requests.RequestException, ValueError) as exc:
        log.warning("remoteok failed: %s", exc)
    log.info("remoteok: %s jobs", len(jobs))
    return jobs


def load_state() -> set[str]:
    if STATE_PATH.exists():
        return set(json.loads(STATE_PATH.read_text()))
    return set()


def save_state(keys: set[str]) -> None:
    STATE_PATH.write_text(json.dumps(sorted(keys)))


def fetch_flru() -> list[Job]:
    """FL.ru public project feed — the busiest RU freelance board; dev
    orders appear hourly. Feed vacancies (marked) are skipped."""
    try:
        r = requests.get("https://www.fl.ru/projects/", headers=HEADERS,
                         timeout=20)
        r.raise_for_status()
    except Exception:
        return []
    soup = BeautifulSoup(r.text, "html.parser")
    out: list[Job] = []
    for box in soup.select(".b-post")[:40]:
        a = box.select_one('a[href*="/projects/"]')
        if not a:
            continue
        title = a.get_text(" ", strip=True)
        if not title or "Вакансия" in box.get_text(" ", strip=True):
            continue
        href = a.get("href", "")
        m = re.search(r"/projects/(\d+)", href)
        if not m:
            continue
        price = box.select_one(".b-post__price")
        snippet = box.select_one(".b-post__txt")
        out.append(Job("FL.ru", f"flru:{m.group(1)}", title,
                       "https://www.fl.ru" + href, "",
                       price.get_text(" ", strip=True) if price else "",
                       snippet.get_text(" ", strip=True) if snippet else ""))
    return out


def fetch_freelance_ru() -> list[Job]:
    """freelance.ru project search: second RU board, task-cards."""
    try:
        r = requests.get("https://freelance.ru/project/search",
                         headers=HEADERS, timeout=20)
        r.raise_for_status()
    except Exception:
        return []
    soup = BeautifulSoup(r.text, "html.parser")
    out: list[Job] = []
    for card in soup.select(".task-card")[:30]:
        a = card.select_one(".task-card__title-link")
        if not a:
            continue
        title = a.get_text(" ", strip=True)
        href = a.get("href", "")
        if href.startswith("/"):
            href = "https://freelance.ru" + href
        desc = card.select_one(".task-card__desc")
        text = card.get_text(" ", strip=True)
        m = re.search(r"[\d\s.,]{3,12}(?:₽|руб\.?)", text)
        out.append(Job("FreelanceRU", "fru:" + href, title, href, "",
                       re.sub(r"\s+", " ", m.group(0)) if m else "",
                       desc.get_text(" ", strip=True) if desc else ""))
    return out


def check_once(notify_all: bool) -> int:
    fetchers = (fetch_laborx, fetch_reddit, fetch_remotive,
                fetch_weworkremotely, fetch_remoteok,
                fetch_jobicy, fetch_hn_hiring,
                fetch_gibwork, fetch_telegram, fetch_superteam, fetch_v2ex,
                fetch_stackernews, fetch_flru, fetch_freelance_ru)
    jobs = []
    for src in fetchers:
        for attempt in (1, 2, 3):
            try:
                jobs.extend(src())
                break
            except Exception as exc:
                if attempt == 3:
                    log.error("source %s failed after 3 tries: %s",
                              src.__name__, exc)
                else:
                    time.sleep(5 * attempt)
    known = load_state()

    fresh = [j for j in jobs if j.key not in known]
    # First run: index everything silently instead of spamming the backlog.
    if not known:
        save_state({j.key for j in jobs})
        print(f"First run: indexed {len(jobs)} existing jobs. "
              f"Only new ones will be notified from now on.")
        return 0

    notified = 0
    for job in fresh:
        relevant = job.matches(KEYWORD_RES) and (
            job.source in GIG_SOURCES or board_ok(job))
        if notify_all or relevant:
            print(job.message())
            print("-" * 60)
            send_telegram(job.message())
            notified += 1

    save_state(known | {j.key for j in jobs})
    st = load_stats()
    save_stats(notified=st.get("notified", 0) + notified,
               last_check=time.strftime("%d.%m %H:%M"))
    git_sync_state()
    print(f"{len(fresh)} new jobs, {notified} matched -> "
          f"{'telegram' if TELEGRAM_BOT_TOKEN else 'console'}")
    return notified


def git_sync_state() -> None:
    """Push seen.json/stats to the repo (so GitHub Actions and local
    runs share one state and never double-notify). Best-effort."""
    if not os.getenv("GIT_SYNC"):
        return
    import subprocess
    for args in (["git", "pull", "--rebase", "-q"],
                 ["git", "add", "seen.json", "stats.json"],
                 ["git", "commit", "-qm", "state update"],
                 ["git", "push", "-q"]):
        subprocess.run(args, timeout=60,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main() -> int:
    parser = argparse.ArgumentParser(description="Watch freelance boards for new jobs")
    parser.add_argument("--loop", type=int, metavar="SEC",
                        help="keep checking every SEC seconds")
    parser.add_argument("--no-check", action="store_true",
                        help="only answer bot commands; job notifications "
                             "come from GitHub Actions (24/7)")
    parser.add_argument("--all", action="store_true",
                        help="notify about every new job (ignore keywords)")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.no_check:
        log.info("command mode: notifications come from GitHub Actions, "
                 "I only answer bot commands")
        while True:
            poll_commands()
            time.sleep(5)

    if not args.loop:
        try:
            check_once(args.all)
        except requests.RequestException as exc:
            log.error("network error: %s", exc)
            return 1
        return 0

    log.info("monitoring started (interval: %ss)", args.loop)
    next_check = 0.0
    while True:
        if time.time() >= next_check:
            try:
                check_once(args.all)
            except requests.RequestException as exc:
                log.warning("check failed (%s), will retry", exc)
            next_check = time.time() + args.loop
        poll_commands()          # answer /wallet etc. within seconds
        time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
