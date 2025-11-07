#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Watchlist-based auto.ria moderator-deletion watcher.

Strategy:
- Fetch pages starting from given search URL (page param starts at 0),
  aggregating ads until we either scanned max_pages or we stop seeing ads
  added within lookback_minutes.
- Keep only ads added within lookback window in watchlist (watchlist.json).
- On each run: load previous watchlist, prune by lookback, compare with current
  recent ads: any id that was in previous watchlist but is missing now -> verify
  on its ad page (404 or deletion text) -> send Telegram if confirmed.
Designed for Linux (cron) runs.
"""
from __future__ import annotations
import os
import re
import json
import time
import logging
import argparse
from typing import List, Dict, Optional, Tuple
from datetime import datetime, timedelta
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse, ParseResult

import requests
from bs4 import BeautifulSoup

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logger = logging.getLogger("auto_ria_watchlist")

# Defaults (tweakable)
DEFAULT_SEARCH_URL = "https://auto.ria.com/uk/search/?search_type=1&abroad=0&customs_cleared=1&order=7&page=0&limit=100"
WATCHLIST_FILE = os.getenv("WATCHLIST_FILE", "watchlist.json")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "test")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "test")
#USER_AGENT = "Mozilla/5.0 (compatible; auto-ria-watch/1.0; +https://example.com)"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/89.0.4389.82 Safari/537.36"
DELETION_PHRASES = [
    "видалено модератором", "оголошення видалено модератором", "объявление удалено модератором",
    "оголошення заблоковано", "оголошення видалено", "заблоковано",
    "объявление удалено", "this ad was removed", "оголошення не знайдено",
    "объявление не найдено", "404", "not found"
]
session = requests.Session()
session.headers.update({"User-Agent": USER_AGENT, "Accept": "*/*"})

AD_URL_RE = re.compile(r"(https?://[^\"' >]*?auto[^\s\"'<>]*?(\d+)\.html)|(/uk/auto[^\s\"'<>]*?(\d+)\.html)", re.I)
RELATIVE_TIME_RE = re.compile(r"(\d+)\s*(хв|хв\.)|(\d+)\s*(год|год\.)|(\d+)\s*(дн|дн\.)|(\d+)\s*(день|дні)|(\d+)\s*(мин|мин\.)", re.I)

def make_search_url_with_page(base_url: str, page: int) -> str:
    parsed = urlparse(base_url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    qs['page'] = [str(page)]
    new_q = urlencode(qs, doseq=True)
    new_parsed = ParseResult(scheme=parsed.scheme, netloc=parsed.netloc, path=parsed.path,
                             params=parsed.params, query=new_q, fragment=parsed.fragment)
    return urlunparse(new_parsed)

def fetch_html(url: str, timeout: int = 30) -> Tuple[int, str]:
    logger.debug("GET %s", url)
    r = session.get(url, timeout=timeout)
    return r.status_code, r.text

def parse_listing_ads(html: str) -> List[Dict]:
    """
    Parse listing page and return list of ads with optional added_time (datetime).
    Tries to extract time from <time datetime="..."> or nearby text like '5 хв. тому'.
    """
    soup = BeautifulSoup(html, "html.parser")
    ads: Dict[str, Dict] = {}

    # find anchors that contain /auto/...<id>.html
    for a in soup.find_all("a", href=True):
        href = a['href']
        m = AD_URL_RE.search(href)
        if not m:
            continue
        url = href if href.startswith("http") else "https://auto.ria.com" + href
        ad_id = m.group(2) or m.group(4)
        if not ad_id:
            continue
        ad_id = str(ad_id)
        title = a.get_text(strip=True) or a.get("title") or ""
        if not title:
            parent = a.find_parent()
            if parent:
                h = parent.find(["h3","h2","h4"])
                if h:
                    title = h.get_text(strip=True)
        # try to find a nearby time element
        added_time = None
        # look for <time datetime="...">
        time_tag = a.find("time")
        if time_tag and time_tag.has_attr("datetime"):
            try:
                added_time = datetime.fromisoformat(time_tag['datetime'].strip())
            except Exception:
                added_time = None
        # fallback: search parent/closest for relative time text like '5 хв. тому'
        if added_time is None:
            context = ""
            parent = a.find_parent()
            if parent:
                context = parent.get_text(" ", strip=True)
            # regex for patterns '5 хв', '1 год' etc.
            mrel = RELATIVE_TIME_RE.search(context)
            if mrel:
                now = datetime.utcnow()
                # simple heuristics
                if mrel.group(1) and mrel.group(2):  # minutes
                    minutes = int(mrel.group(1))
                    added_time = now - timedelta(minutes=minutes)
                elif mrel.group(3) and mrel.group(4):  # hours
                    hours = int(mrel.group(3))
                    added_time = now - timedelta(hours=hours)
                elif mrel.group(5) and mrel.group(6):  # days
                    days = int(mrel.group(5))
                    added_time = now - timedelta(days=days)
        # store
        if ad_id not in ads:
            ads[ad_id] = {"id": ad_id, "title": title or f"Ad {ad_id}", "url": url, "added_time": added_time}
    return list(ads.values())

def load_watchlist(path: str) -> List[Dict]:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        logger.exception("Failed to load watchlist; starting fresh.")
        return []

def save_watchlist(path: str, items: List[Dict]):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)

def is_removed_by_moderator(ad_url: str, html: Optional[str] = None) -> Tuple[bool, str]:
    try:
        status = None
        if html is None:
            status, html = fetch_html(ad_url)
            if status in (404, 410):
                return True, f"HTTP {status}"
        lower = (html or "").lower()
        for p in DELETION_PHRASES:
            if p.lower() in lower:
                return True, p
        # check page title too
        soup = BeautifulSoup(html or "", "html.parser")
        title = (soup.title.string or "").lower() if soup.title else ""
        if any(p.lower() in title for p in DELETION_PHRASES):
            return True, f"title: {title.strip()}"
        return False, ""
    except Exception as e:
        logger.exception("Error checking ad page %s: %s", ad_url, e)
        return False, f"error: {e}"

def send_telegram(token: str, chat_id: str, text: str):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": False}
    r = requests.post(url, json=payload, timeout=20)
    r.raise_for_status()
    return r.json()

def gather_recent_ads(base_search_url: str, lookback_minutes: int, max_pages: int, sleep: float) -> List[Dict]:
    now = datetime.utcnow()
    cutoff = now - timedelta(minutes=lookback_minutes)
    all_recent: Dict[str, Dict] = {}
    for page in range(0, max_pages):
        url = make_search_url_with_page(base_search_url, page)
        status, html = fetch_html(url)
        if status != 200:
            logger.warning("Page %d returned status %d; stopping pagination", page, status)
            break
        ads = parse_listing_ads(html)
        if not ads:
            logger.info("No ads parsed on page %d; stopping", page)
            break
        new_count = 0
        # keep only those with added_time >= cutoff; if added_time missing, include only from first page (heuristic)
        for ad in ads:
            at = ad.get("added_time")
            include = False
            if at:
                if at >= cutoff:
                    include = True
            else:
                # heuristic: include if page==0 (first page) when time not parseable
                if page == 0:
                    include = True
            if include and ad['id'] not in all_recent:
                all_recent[ad['id']] = {**ad, "seen_at": now.isoformat()}
                new_count += 1
        logger.info("Page %d: parsed %d ads (%d new recent). Total recent: %d", page, len(ads), new_count, len(all_recent))
        # stop scanning further pages if no ad on this page was recent (optimization)
        if new_count == 0:
            logger.info("No recent ads on page %d; stopping pagination", page)
            break
        time.sleep(sleep)
    return list(all_recent.values())

def run(base_search_url: str, lookback_minutes: int, max_pages: int, sleep: float, dry_run: bool):
    logger.info("Run start: lookback=%d min, max_pages=%d", lookback_minutes, max_pages)
    prev_watch = load_watchlist(WATCHLIST_FILE)
    # prune prev_watch by lookback window
    now = datetime.utcnow()
    cutoff = now - timedelta(minutes=lookback_minutes)
    pruned_prev = []
    for item in prev_watch:
        seen = None
        try:
            seen = datetime.fromisoformat(item.get("seen_at"))
        except Exception:
            seen = None
        if seen and seen >= cutoff:
            pruned_prev.append(item)
    prev_map = {i["id"]: i for i in pruned_prev}
    logger.info("Loaded watchlist: %d entries (after prune: %d)", len(prev_watch), len(pruned_prev))

    current_recent = gather_recent_ads(base_search_url, lookback_minutes, max_pages, sleep)
    assert 0, current_recent[0]
    current_map = {i["id"]: i for i in current_recent}

    # find ids in prev_map that are not in current_map -> candidates for deletion
    removed_ids = [aid for aid in prev_map.keys() if aid not in current_map]
    logger.info("Candidates removed (from prev watchlist but missing now): %d", len(removed_ids))

    for rid in removed_ids:
        ad = prev_map[rid]
        url = ad.get("url")
        title = ad.get("title", "Оголошення")
        logger.info("Verifying removed ad %s (%s)", rid, url or "<no-url>")
        confirmed, reason = (False, "")
        if url:
            confirmed, reason = is_removed_by_moderator(url)
        else:
            confirmed, reason = (True, "no-url")
        if confirmed:
            text = (f"🗑️ <b>Оголошення видалене модератором</b>\n"
                    f"<b>{escape_html(title)}</b>\n"
                    f"ID: <code>{rid}</code>\n"
                    f"{url}\n"
                    f"Підстава: {escape_html(reason)}")
            logger.info("Confirmed removal: %s reason=%s", rid, reason)
            if not dry_run:
                try:
                    send_telegram(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, text)
                except Exception:
                    logger.exception("Failed to send Telegram for %s", rid)
        else:
            logger.info("Not confirmed as moderator removal: %s reason=%s", rid, reason)

    # Save current_recent as new watchlist
    save_watchlist(WATCHLIST_FILE, current_recent)
    logger.info("Saved new watchlist (%d entries) to %s", len(current_recent), WATCHLIST_FILE)

def escape_html(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))

def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--search-url", default=DEFAULT_SEARCH_URL)
    p.add_argument("--lookback-minutes", type=int, default=15, help="How recent an ad must be to enter watchlist (minutes)")
    p.add_argument("--max-pages", type=int, default=3, help="Max pages to scan (start page=0)")
    p.add_argument("--sleep", type=float, default=1.0, help="Seconds between page requests")
    p.add_argument("--dry-run", action="store_true", help="Do not send telegram messages")
    return p.parse_args()

if __name__ == "__main__":
    args = parse_args()
    # basic env check
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        # allow dry-run without tokens
        if not args.dry_run:
            logger.error("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID env vars or run with --dry-run")
            raise SystemExit(1)
    run(base_search_url=args.search_url, lookback_minutes=args.lookback_minutes,
        max_pages=args.max_pages, sleep=args.sleep, dry_run=args.dry_run)
