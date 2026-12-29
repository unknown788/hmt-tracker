"""HMT restock tracker: checks hmtwatches.in and hmtwatches.store, alerts on Telegram."""
import html
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("hmt")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
# Active hours in India time. Change in Heroku > Settings > Config Vars, no code edit needed.
START_HOUR = int(os.environ.get("ACTIVE_START_HOUR", "7"))
END_HOUR = int(os.environ.get("ACTIVE_END_HOUR", "24"))
IST = timezone(timedelta(hours=5, minutes=30))

LISTING_EVERY = 60  # seconds between checks of the pages that show many watches
PRODUCT_GAP = 7    # seconds between single-product pages on hmtwatches.in
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}

IN = "https://www.hmtwatches.in/"
STORE = "https://www.hmtwatches.store/collection/"
# Any watch on the hmtwatches.in home page whose link contains one of these is watched too.
HOME_KEYWORDS = ("kohinoor", "tareeq", "sangam-mgss-05-maroon")
# Checked once a minute; everything else in PRODUCTS takes turns.
PRIORITY = [
    "product-1098-hmt-kohinoor-quartz-b1-maroon",
    "product-1268-hmt-kohinoor-quartz-b1-maroon-black-strap",
    "product-1271",  # Maroon, leather strap (LBS)
    "product-1112-hmt-kohinoor-quartz-b1-pink-sunray",
    "product-1171-hmt-kohinoor-quartz-b1-dark-blue-sunray",
]
PRODUCTS = PRIORITY + [
    "product-1269-hmt-kohinoor-quartz-b1-light-blue-sunray-lbs-strap",
    "product-1270",  # Yellow, leather strap (LBS)
    "product-1039-hmt-sangam-mgss-05-maroon",
    "product-1101-hmt-kohinoor-quartz-b1-dark-blue-matte",
    "product-1103-hmt-kohinoor-quartz-b1-grey",
    "product-1104-hmt-kohinoor-quartz-b1-yellow",
    "product-1108-hmt-kohinoor-quartz-b1-light-blue-sunray",
    "product-1148-hmt-kohinoor-quartz-b1-silver",
    "product-1153-hmt-kohinoor-quartz-b1-black",
    "product-1218-hmt-kohinoor-automatic-white",
    "product-986-hmt-kohinoor-automatic-maroon",
    "product-965-hmt-kohinoor-automatic-light-blue-sunray",
]
COLLECTIONS = {
    "Kohinoor": STORE + "c757ecc9-31e2-4cf7-bcb1-9b29f5c57c41/Kohinoor",
    "Tareeq": STORE + "f63e8c1e-55a9-482e-ba85-da7279e9c969/Tareeq%20",
}

lock = threading.Lock()
in_stock = {}  # watch key -> True/False, so each restock alerts once


def active(now=None):
    hour = (now or datetime.now(IST)).hour
    if START_HOUR <= END_HOUR:
        return START_HOUR <= hour < END_HOUR
    return hour >= START_HOUR or hour < END_HOUR


def telegram(text):
    """Send a message, retrying. Never logs the token."""
    for attempt in range(3):
        try:
            r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage", timeout=15,
                              json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"})
            if r.ok:
                log.info("Telegram message sent")
                return True
            log.error("Telegram refused the message: HTTP %s %s", r.status_code, r.text[:150])
        except requests.RequestException as exc:
            log.error("Telegram failed: %s", type(exc).__name__)
        time.sleep(2 * (attempt + 1))
    return False


def most_wanted(name):
    n = name.lower()
    return "kohinoor" in n and "maroon" in n and "automatic" not in n


def nag(name, url):
    """Three more messages, 5 seconds apart, so the alert is hard to miss."""
    for _ in range(3):
        time.sleep(5)
        telegram(f'🔔 <b>{html.escape(name)}</b> is in stock! <a href="{html.escape(url)}">Buy now</a>')


def update(key, name, url, available):
    """Record a watch's stock and alert when it comes in. A failed alert is retried next check."""
    with lock:
        if not available:
            in_stock[key] = False
            return
        if in_stock.get(key):
            return
        log.info("IN STOCK: %s", name)
        in_stock[key] = telegram(f"🚨 <b>IN STOCK!</b>\n\n<b>{html.escape(name)}</b>\n\n"
                                 f'🔗 <a href="{html.escape(url)}">Buy now</a>')
        if in_stock[key] and most_wanted(name):
            threading.Thread(target=nag, args=(name, url), daemon=True).start()


def canonical(slug):
    """Use our own spelling of a product link, matched by its number."""
    number = slug.split("-")[1]
    return next((p for p in PRODUCTS if p.split("-")[1] == number), slug)


# ---------------------------------------------------------------- reading pages
def parse_product(page):
    """hmtwatches.in product page -> (name, True / False / None if unclear)."""
    soup = BeautifulSoup(page, "html.parser")
    title = soup.find("h3", class_="product-title")
    name = title.get_text(strip=True) if title else None
    cart = soup.find("a", class_="update_cart_product") is not None
    notify = soup.find("a", id="notifyMe") is not None
    return name, (cart if cart != notify and name else None)


def parse_home(page):
    """hmtwatches.in home page -> {slug: (name, True/False)} for watches we care about."""
    found = {}
    buyable = set(re.findall(r"add_cart\((\d+)", page))  # Add to Cart buttons carry the watch's id
    for item in BeautifulSoup(page, "html.parser").find_all("div", class_="bc_p_item"):
        link = item.find("a", href=re.compile(r"/product-\d+"))
        if not link:
            continue
        slug = link["href"].rstrip("/").split("/")[-1]
        img = item.find("img", alt=True)
        name = img["alt"].strip() if img else slug
        label = slug + " " + name.lower().replace(" ", "-")
        if not any(k in label for k in HOME_KEYWORDS):
            continue
        cart = slug.split("-")[1] in buyable
        sold = item.find(class_="outofstock") is not None
        if cart != sold:
            found[canonical(slug)] = (name, cart)
    return found


def first_value(obj, keys):
    """Find the first text value stored under one of these keys, at any depth."""
    if isinstance(obj, dict):
        for k in keys:
            if isinstance(obj.get(k), str) and obj[k].strip():
                return obj[k].strip()
        obj = list(obj.values())
    if isinstance(obj, list):
        for v in obj:
            hit = first_value(v, keys)
            if hit:
                return hit
    return None


def parse_collection(page):
    """hmtwatches.store collection -> (number in stock or None, names of in-stock watches)."""
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    try:
        props = json.loads(m.group(1))["props"]["pageProps"]
        count = props["initialFilterOptions"]["inventory"]["inStock"]
    except (AttributeError, KeyError, TypeError, ValueError):
        return None, []
    if isinstance(count, bool) or not isinstance(count, int):
        return None, []
    # HMT's page lists only in-stock watches by default.
    names = [first_value(p, ("name", "title", "productName")) for p in props.get("initialProducts") or []]
    return count, sorted({n for n in names if n}) if count else []


# ---------------------------------------------------------------- polite fetching
class Site:
    """Fetches from one site, and slows down when the site asks for it or has trouble."""

    def __init__(self, label):
        self.label, self.fails, self.pause_until = label, 0, 0.0
        self.bad_since, self.warned = None, False

    def problem(self, why, pause=None):
        self.fails += 1
        pause = pause or min(1800, 30 * 2 ** min(self.fails, 6))
        self.pause_until = time.time() + pause
        self.bad_since = self.bad_since or time.time()
        log.warning("%s: %s, pausing %ds", self.label, why, pause)
        if not self.warned and time.time() - self.bad_since > 1800:
            self.warned = telegram(f"⚠️ I haven't been able to check {self.label} for 30 minutes. "
                                   "I'll keep trying; please check it yourself for now.")

    def good(self):
        if self.warned:
            telegram(f"✅ {self.label} is working again.")
        self.fails, self.bad_since, self.warned = 0, None, False

    def get(self, url):
        time.sleep(max(0, self.pause_until - time.time()))
        try:
            r = requests.get(url, headers=HEADERS, timeout=45)
        except requests.RequestException as exc:
            self.problem(type(exc).__name__)
            return None
        if r.status_code in (403, 429):
            retry = r.headers.get("Retry-After", "")
            self.problem(f"HTTP {r.status_code}", max(120 * 2 ** min(self.fails, 4), int(retry) if retry.isdigit() else 0))
            return None
        if r.status_code != 200:
            # one product page being removed shouldn't pause the whole site
            if r.status_code == 404:
                log.warning("Page not found: %s", url)
            else:
                self.problem(f"HTTP {r.status_code}")
            return None
        return r.text


# ---------------------------------------------------------------- the two check loops
def check_home(site):
    page = site.get(IN)
    if page is None:
        return {}
    found = parse_home(page)
    if not found:
        log.warning("Home page: none of our watches are listed")
    else:
        site.good()
    for slug, (name, available) in found.items():
        update(slug, name, IN + slug, available)
    log.info("in home page: %d watched, %d in stock", len(found), sum(a for _, a in found.values()))
    return found


def check_product(site, slug):
    page = site.get(IN + slug)
    if page is None:
        return None
    name, available = parse_product(page)
    if available is None:
        site.problem(f"cannot read stock on {slug}", 30)
        return None
    site.good()
    update(slug, name, IN + slug, available)
    log.info("in %s: %s", name, "IN STOCK" if available else "sold out")
    return available


def check_collection(site, label, url):
    page = site.get(url)
    if page is None:
        return None
    count, names = parse_collection(page)
    if count is None:
        site.problem(f"cannot read stock in {label}", 60)
        return None
    site.good()
    if count and not names:
        names = [f"HMT {label}: {count} watch(es)"]
    prefix = f"store/{label}/"
    with lock:
        gone = [k for k in in_stock if k.startswith(prefix) and k[len(prefix):] not in names]
        for k in gone:
            in_stock[k] = False
    for n in names:
        update(prefix + n, n, url, True)
    log.info("store %s: %d in stock", label, count)
    return count


def run_in_site():
    site, i, next_home, on_home, urgent = Site("hmtwatches.in"), 0, 0.0, {}, []
    while True:
        if not active():
            time.sleep(30)
            continue
        if time.time() >= next_home:
            next_home = time.time() + LISTING_EVERY
            on_home = check_home(site)
            urgent = [s for s in PRIORITY if s not in on_home]
        elif urgent:
            check_product(site, urgent.pop(0))
        else:
            # rotate through the watches the home page didn't already cover
            todo = [s for s in PRODUCTS if s not in on_home and s not in PRIORITY]
            if todo:
                check_product(site, todo[i % len(todo)])
                i += 1
        time.sleep(PRODUCT_GAP)


def run_store():
    site = Site("hmtwatches.store")
    while True:
        if active():
            for label, url in COLLECTIONS.items():
                check_collection(site, label, url)
                time.sleep(3)
            time.sleep(LISTING_EVERY - 3 * len(COLLECTIONS))
        else:
            time.sleep(30)


def guard(loop):
    while True:
        try:
            loop()
        except Exception as exc:  # keep running whatever happens
            log.error("%s crashed: %s: %s", loop.__name__, type(exc).__name__, exc)
            time.sleep(60)


def self_test():
    """python main.py --test : check everything once and send one Telegram message."""
    a, b = Site("hmtwatches.in"), Site("hmtwatches.store")
    ok = [check_home(a) != {}]
    time.sleep(PRODUCT_GAP)
    for slug in PRODUCTS:
        ok.append(check_product(a, slug) is not None)
        time.sleep(PRODUCT_GAP)
    for label, url in COLLECTIONS.items():
        ok.append(check_collection(b, label, url) is not None)
    sent = telegram(f"🧪 HMT tracker test: {sum(ok)} of {len(ok)} pages read correctly.")
    log.info("TEST pages %d/%d, telegram %s", sum(ok), len(ok), "OK" if sent else "FAILED")


def main():
    if not TOKEN or not CHAT_ID:
        sys.exit("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set")
    if "--test" in sys.argv:
        return self_test()
    for loop in (run_in_site, run_store):
        threading.Thread(target=guard, args=(loop,), daemon=True).start()
    greeted = None
    while True:  # one "I'm running" message a day
        today = datetime.now(IST).date()
        if active() and greeted != today:
            telegram(f"👋 HMT tracker is running. Watching {len(PRODUCTS)} watches on hmtwatches.in and the "
                     f"{' and '.join(COLLECTIONS)} collections on hmtwatches.store until {END_HOUR % 24:02d}:00.")
            greeted = today
        time.sleep(30)


if __name__ == "__main__":
    main()
