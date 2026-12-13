#!/usr/bin/env python3
"""
Flipkart price tracker -> Telegram.  Designed to run only on GitHub Actions.

Usage:
  python tracker.py monitor              # price-drop alerts (scheduled every 30 min)
  python tracker.py digest               # daily report of all tracked products
  python tracker.py check [--url URL]    # on-demand summary (all tracked, or one URL)

Environment:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   required (GitHub Secrets)
  DRY_RUN=1                              print messages instead of sending
  TRACKER_DATA_FILE                      override path of tracked_products.json
"""
from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

DATA_FILE = Path(os.environ.get("TRACKER_DATA_FILE") or Path(__file__).parent / "tracked_products.json")
IST = timezone(timedelta(hours=5, minutes=30))
MAX_HISTORY = 200            # price-change entries kept per product
TIMEOUT = (10, 30)           # (connect, read) seconds
MAX_ATTEMPTS = 3
ERROR_REPEAT_EVERY = 24      # monitor runs (~12 h at 30 min) between repeated error alerts

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36",
]

# Flipkart changes class names often. JSON-LD is tried first; these are fallbacks.
# If you get "selectors changed" alerts, inspect the page and update these lists.
PRICE_SELECTORS = [
    "div.Nx9bqj.CxhGGd", "div.Nx9bqj", "div._30jeq3._16Jk6d", "div._30jeq3",
    "meta[property='product:price:amount']", "meta[itemprop='price']",
]
TITLE_SELECTORS = ["span.VU-ZEz", "span.B_NuCI", "h1"]
BLOCK_MARKERS = ("captcha", "are you a human", "unusual traffic", "access denied", "request blocked")


class FetchError(Exception):
    """kind: blocked | network | notfound | parse"""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


# ───────────────────────────── helpers ─────────────────────────────
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def esc(s) -> str:
    return html.escape(str(s), quote=True)


def fmt_inr(n) -> str:
    if n is None:
        return "—"
    neg, n = n < 0, abs(n)
    s = str(int(n)) if n == int(n) else f"{n:.2f}"
    whole, _, frac = s.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head)
        whole = f"{head},{tail}"
    return f"{'-' if neg else ''}₹{whole}{'.' + frac if frac else ''}"


def to_price(value):
    """'₹1,29,999' / 129999 / '129999.00' -> 129999 (int when whole)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
    else:
        m = re.search(r"\d[\d,]*(?:\.\d+)?", str(value))
        if not m:
            return None
        num = float(m.group().replace(",", ""))
    if num <= 0:
        return None
    return int(num) if num == int(num) else round(num, 2)


def clean_text(s) -> str | None:
    if not s:
        return None
    return re.sub(r"\s+", " ", str(s)).strip() or None


def normalize_url(url: str) -> str:
    url = url.strip()
    p = urlparse(url)
    host = p.netloc.lower()
    if p.scheme not in ("http", "https") or not host:
        raise ValueError(f"Not a valid URL: {url!r}")
    if not (host == "flipkart.com" or host.endswith(".flipkart.com")):
        raise ValueError("Only flipkart.com URLs are supported (short links like fkrt.it are not).")
    q = parse_qs(p.query)
    keep = {k: q[k][0] for k in ("pid", "lid", "marketplace") if k in q}
    return urlunparse(("https", host, p.path, "", urlencode(keep), ""))


def product_pid(url: str) -> str | None:
    return (parse_qs(urlparse(url).query).get("pid") or [None])[0]


# ───────────────────────────── storage ─────────────────────────────
def load_data() -> dict:
    if not DATA_FILE.exists():
        return {"products": []}
    with DATA_FILE.open(encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("products", [])
    return data


def save_data(data: dict) -> None:
    tmp = DATA_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    tmp.replace(DATA_FILE)


def new_product(url: str) -> dict:
    return {
        "url": url, "title": None, "added_on": iso(now_utc()), "last_checked": None,
        "last_price": None, "lowest_price": None, "highest_price": None,
        "consecutive_failures": 0, "history": [],
    }


# ───────────────────────────── telegram ─────────────────────────────
def split_message(text: str, limit: int = 3900) -> list[str]:
    chunks, cur = [], ""
    for block in text.split("\n\n"):
        if cur and len(cur) + len(block) + 2 > limit:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n\n{block}" if cur else block
        while len(cur) > limit:  # a single oversized block
            chunks.append(cur[:limit])
            cur = cur[limit:]
    if cur:
        chunks.append(cur)
    return chunks


def send_telegram(text: str) -> None:
    """Only ever sends to TELEGRAM_CHAT_ID. The bot never reads incoming messages."""
    if os.environ.get("DRY_RUN"):
        print("---- [DRY RUN] telegram ----\n" + text + "\n----------------------------")
        return
    token, chat_id = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set (add them as GitHub Secrets).")
    for chunk in split_message(text):
        for attempt in range(1, 4):
            try:
                r = requests.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": chunk, "parse_mode": "HTML",
                          "disable_web_page_preview": True},
                    timeout=20,
                )
            except requests.RequestException as e:
                if attempt == 3:
                    raise RuntimeError(f"Telegram request failed: {type(e).__name__}") from None
                time.sleep(2 * attempt)
                continue
            if r.ok:
                break
            if r.status_code == 429 and attempt < 3:
                time.sleep(min(int(r.json().get("parameters", {}).get("retry_after", 3)), 30))
                continue
            raise RuntimeError(f"Telegram API error {r.status_code}: {r.text[:200]}")


# ───────────────────────────── scraping ─────────────────────────────
def make_headers() -> dict:
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-IN,en;q=0.9",
        "Cache-Control": "no-cache",
        "Upgrade-Insecure-Requests": "1",
        "Referer": "https://www.google.com/",
    }


def fetch_page(url: str) -> str:
    last: FetchError | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            r = requests.get(url, headers=make_headers(), timeout=TIMEOUT, allow_redirects=True)
        except requests.Timeout:
            last = FetchError("network", f"Request timed out (attempt {attempt}/{MAX_ATTEMPTS})")
        except requests.RequestException as e:
            last = FetchError("network", f"{type(e).__name__} (attempt {attempt}/{MAX_ATTEMPTS})")
        else:
            code = r.status_code
            if code == 200:
                return r.text
            if code == 404:
                raise FetchError("notfound", "HTTP 404 – product page not found (delisted?)")
            if code in (403, 429, 529):
                last = FetchError("blocked", f"HTTP {code} – Flipkart blocked/rate-limited the request")
            elif code >= 500:
                last = FetchError("network", f"HTTP {code} from Flipkart")
            else:
                last = FetchError("network", f"Unexpected HTTP {code}")
        if attempt < MAX_ATTEMPTS:
            time.sleep(2 ** attempt + random.random())
    assert last is not None
    raise last


def _iter_ld(node):
    if isinstance(node, list):
        for n in node:
            yield from _iter_ld(n)
    elif isinstance(node, dict):
        yield node
        if "@graph" in node:
            yield from _iter_ld(node["@graph"])


def _offer_price(offers):
    if isinstance(offers, list):
        for o in offers:
            p = _offer_price(o)
            if p:
                return p
    elif isinstance(offers, dict):
        for key in ("price", "lowPrice"):
            p = to_price(offers.get(key))
            if p:
                return p
        return _offer_price(offers.get("offers"))
    return None


def parse_product(page: str) -> tuple[str, float | int]:
    soup = BeautifulSoup(page, "html.parser")
    title = price = None

    # 1) JSON-LD (most stable)
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            doc = json.loads(script.string or script.get_text())
        except (ValueError, TypeError):
            continue
        for node in _iter_ld(doc):
            t = node.get("@type")
            if "Product" not in (t if isinstance(t, list) else [t]):
                continue
            title = title or clean_text(node.get("name"))
            price = price or _offer_price(node.get("offers"))

    # 2) CSS selectors / meta tags
    if price is None:
        for sel in PRICE_SELECTORS:
            el = soup.select_one(sel)
            if el:
                price = to_price(el.get("content") if el.name == "meta" else el.get_text(" "))
                if price:
                    break

    if not title:
        for sel in TITLE_SELECTORS:
            el = soup.select_one(sel)
            if el and clean_text(el.get_text(" ")):
                title = clean_text(el.get_text(" "))
                break
    if not title:
        og = soup.find("meta", property="og:title")
        raw = (og.get("content") if og else None) or (soup.title.string if soup.title else None)
        raw = clean_text(raw)
        if raw:
            title = re.split(r"\s+[-|]\s+(?:Buy|Price)\b", raw)[0]

    if price is None:
        raise FetchError("parse", "Could not find the price – Flipkart's page layout/selectors may have changed")
    return title or "Flipkart product", price


def scrape(url: str) -> tuple[str, float | int]:
    page = fetch_page(url)
    try:
        return parse_product(page)
    except FetchError as e:
        low = page.lower()
        if e.kind == "parse" and any(m in low for m in BLOCK_MARKERS):
            raise FetchError("blocked", "Flipkart returned a captcha / bot-check page") from None
        raise


# ───────────────────────────── core logic ─────────────────────────────
def apply_price(p: dict, title: str, price) -> dict:
    dirty = False
    if title and title != p.get("title"):
        p["title"], dirty = title, True
    if p.get("consecutive_failures"):
        p["consecutive_failures"], dirty = 0, True
        p.pop("last_error", None)

    prev, old_low, old_high = p.get("last_price"), p.get("lowest_price"), p.get("highest_price")
    change = "new" if prev is None else "drop" if price < prev else "rise" if price > prev else "same"

    if price != prev:
        p["last_price"] = price
        p.setdefault("history", []).append({"t": iso(now_utc()), "price": price})
        p["history"] = p["history"][-MAX_HISTORY:]
        dirty = True
    if old_low is None or price < old_low:
        p["lowest_price"], dirty = price, True
    if old_high is None or price > old_high:
        p["highest_price"], dirty = price, True
    p["last_checked"] = iso(now_utc())
    return {"p": p, "ok": True, "price": price, "prev": prev, "change": change,
            "new_low": old_low is not None and price < old_low, "old_low": old_low, "dirty": dirty}


def apply_failure(p: dict, err: FetchError) -> dict:
    p["consecutive_failures"] = p.get("consecutive_failures", 0) + 1
    p["last_error"] = f"{err.kind}: {err}"[:300]
    p["last_checked"] = iso(now_utc())
    return {"p": p, "ok": False, "kind": err.kind, "error": str(err),
            "fails": p["consecutive_failures"], "dirty": True}


def check_all(products: list[dict]) -> tuple[list[dict], bool]:
    results = []
    for i, p in enumerate(products):
        if i:
            time.sleep(random.uniform(2, 5))  # be polite
        try:
            title, price = scrape(p["url"])
            results.append(apply_price(p, title, price))
        except FetchError as e:
            results.append(apply_failure(p, e))
    return results, any(r["dirty"] for r in results)


def price_at(p: dict, hours_ago: float):
    target = now_utc() - timedelta(hours=hours_ago)
    base = None
    for h in p.get("history", []):
        if datetime.fromisoformat(h["t"]) <= target:
            base = h["price"]
    return base


# ───────────────────────────── messages ─────────────────────────────
def link(p: dict) -> str:
    title = (p.get("title") or "Flipkart product")
    title = title if len(title) <= 90 else title[:87] + "…"
    return f'<a href="{esc(p["url"])}">{esc(title)}</a>'


def drop_alert(r: dict) -> str:
    p, prev, price = r["p"], r["prev"], r["price"]
    diff = prev - price
    lines = ["📉 <b>Price drop!</b>", link(p),
             f"{fmt_inr(prev)} → <b>{fmt_inr(price)}</b>  (−{fmt_inr(diff)}, −{diff / prev * 100:.1f}%)"]
    if r["new_low"]:
        lines.append(f"🏆 New lowest since tracking began (previous low {fmt_inr(r['old_low'])})")
    else:
        lines.append(f"Lowest seen: {fmt_inr(p.get('lowest_price'))}")
    return "\n".join(lines)


HINTS = {
    "blocked": "Flipkart is blocking the request. GitHub runner IPs are sometimes rate-limited; the tracker will keep retrying.",
    "parse": "The price wasn't found. Flipkart may have changed its page; update PRICE_SELECTORS / TITLE_SELECTORS in tracker.py.",
    "notfound": "The page returned 404 – the product may be delisted. Remove it with the 'remove' action.",
    "network": "Network error / timeout talking to Flipkart.",
}


def error_alert(failed: list[dict]) -> str:
    lines = [f"⚠️ <b>Flipkart tracker: {len(failed)} product(s) failed</b>"]
    for r in failed:
        lines.append(f"• {link(r['p'])}\n  <code>{esc(r['kind'])}</code>: {esc(r['error'])} (failure #{r['fails']})")
    for kind in dict.fromkeys(r["kind"] for r in failed):
        lines.append(f"ℹ️ {esc(HINTS.get(kind, ''))}")
    return "\n\n".join(lines)


def report_line(i: int, r: dict) -> str:
    p = r["p"]
    if not r["ok"]:
        return f"{i}. {link(p)}\n   ⚠️ {esc(r['kind'])}: {esc(r['error'])}"
    price, base = r["price"], price_at(p, 24)
    if base is None:
        delta = "🆕 no 24h baseline yet"
    elif price < base:
        delta = f"🔻 −{fmt_inr(base - price)} ({(base - price) / base * 100:.1f}%) vs 24h ago"
    elif price > base:
        delta = f"🔺 +{fmt_inr(price - base)} ({(price - base) / base * 100:.1f}%) vs 24h ago"
    else:
        delta = "➖ unchanged vs 24h ago"
    return (f"{i}. {link(p)}\n   <b>{fmt_inr(price)}</b>  {delta}\n"
            f"   Low {fmt_inr(p.get('lowest_price'))} · High {fmt_inr(p.get('highest_price'))}")


def build_report(title: str, results: list[dict]) -> str:
    stamp = datetime.now(IST).strftime("%d %b %Y, %H:%M IST")
    body = "\n\n".join(report_line(i, r) for i, r in enumerate(results, 1))
    return f"{title} — {stamp}\n\n{body}"


# ───────────────────────────── commands ─────────────────────────────
def cmd_monitor(data: dict) -> None:
    products = data["products"]
    if not products:
        print("No tracked products.")
        return
    results, dirty = check_all(products)
    for r in results:
        if r["ok"] and r["change"] == "drop":
            send_telegram(drop_alert(r))
    failed = [r for r in results if not r["ok"]
              if r["fails"] == 1 or r["fails"] % ERROR_REPEAT_EVERY == 0]
    if failed:
        send_telegram(error_alert(failed))
    for r in results:
        print(("OK  " if r["ok"] else "FAIL"), r["p"].get("title") or r["p"]["url"],
              r.get("price") if r["ok"] else r["error"])
    if dirty:
        save_data(data)


def cmd_report(data: dict, title: str, url: str | None = None) -> None:
    if url:
        norm = normalize_url(url)
        found = next((p for p in data["products"] if p["url"] == norm
                      or (product_pid(norm) and product_pid(p["url"]) == product_pid(norm))), None)
        targets = [found] if found else [new_product(norm)]  # ad-hoc: checked but not saved
        persist = found is not None
    else:
        targets, persist = data["products"], True
    if not targets:
        send_telegram("ℹ️ No products are being tracked yet. Use the 'add' action to add a Flipkart URL.")
        return
    results, dirty = check_all(targets)
    send_telegram(build_report(title, results))
    if persist and dirty:
        save_data(data)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["monitor", "digest", "check"])
    ap.add_argument("--url", help="(check) a single Flipkart URL")
    args = ap.parse_args()
    data = load_data()
    if args.mode == "monitor":
        cmd_monitor(data)
    elif args.mode == "digest":
        cmd_report(data, "📊 <b>Daily price digest</b>")
    else:
        cmd_report(data, "🔎 <b>Price check</b>", args.url)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)
