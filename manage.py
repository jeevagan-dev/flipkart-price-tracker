#!/usr/bin/env python3
"""
Add / remove / list tracked Flipkart products (edits tracked_products.json).

  python manage.py add    <flipkart-url>
  python manage.py remove <flipkart-url | pid | list-number>
  python manage.py list
"""
from __future__ import annotations

import sys

import tracker as t


def find(products: list[dict], ident: str):
    ident = ident.strip()
    if ident.isdigit() and 1 <= int(ident) <= len(products):
        return products[int(ident) - 1]
    try:
        norm = t.normalize_url(ident)
    except ValueError:
        norm = None
    for p in products:
        if p["url"] == ident or (norm and p["url"] == norm):
            return p
        if t.product_pid(p["url"]) == ident or (norm and t.product_pid(norm) and t.product_pid(norm) == t.product_pid(p["url"])):
            return p
    return None


def list_text(products: list[dict]) -> str:
    if not products:
        return "📋 <b>Tracked products</b>\n\nNothing tracked yet."
    rows = [f"{i}. {t.link(p)} — {t.fmt_inr(p.get('last_price'))}" for i, p in enumerate(products, 1)]
    return "📋 <b>Tracked products</b>\n\n" + "\n".join(rows)


def do_list() -> int:
    t.send_telegram(list_text(t.load_data()["products"]))
    return 0


def do_add(arg: str) -> int:
    data = t.load_data()
    products = data["products"]
    url = t.normalize_url(arg)  # raises ValueError for non-Flipkart URLs
    if find(products, url):
        t.send_telegram("ℹ️ Already tracking that product.")
        return 0
    p = t.new_product(url)
    results, _ = t.check_all([p])  # seed title + first price (non-fatal if it fails)
    products.append(p)
    t.save_data(data)
    r = results[0]
    if r["ok"]:
        t.send_telegram(f"✅ <b>Now tracking</b>\n{t.link(p)}\nCurrent price: <b>{t.fmt_inr(r['price'])}</b>")
    else:
        t.send_telegram(f"✅ Added, but the first price check failed:\n{t.link(p)}\n"
                        f"<code>{t.esc(r['kind'])}</code>: {t.esc(r['error'])}\nIt will be retried on the next run.")
    return 0


def do_remove(arg: str) -> int:
    data = t.load_data()
    products = data["products"]
    p = find(products, arg)
    if not p:
        t.send_telegram(f"❌ No tracked product matches <code>{t.esc(arg)}</code>.\n\n{list_text(products)}")
        return 1
    products.remove(p)
    t.save_data(data)
    t.send_telegram(f"🗑️ <b>Stopped tracking</b>\n{t.link(p)}")
    return 0


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in ("add", "remove", "list"):
        print(__doc__)
        return 2
    action, arg = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "").strip()
    if action == "list":
        return do_list()
    if not arg:
        print(f"'{action}' needs a URL (or pid / list number for remove).", file=sys.stderr)
        return 2
    return do_add(arg) if action == "add" else do_remove(arg)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)
