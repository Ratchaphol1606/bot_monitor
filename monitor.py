"""
PS5 stock monitor: alert only (no auto-buy). Python 3, no extra packages.

    python monitor.py                 # run
    python monitor.py --once          # check everything once and print the result
    python monitor.py --test-alert    # send a test ntfy + sound

Keys while running (Windows): Q quit, R refresh now, M stop sound.

It polls politely and never tries to get around bot protection. On a WAF/bot-protection
HTTP 403 (or a Cloudflare challenge page) it cools down only that retailer (default 900s,
doubling per consecutive block up to 6h, then retries automatically; "block_cooldown_seconds": 0
stops it until restart), shows BLOCKED, sends one alert, and keeps monitoring all other
retailers. HTTP 429 rate limits back off using Retry-After without halting.

States: available | out_of_stock | blocked | error
Files:  monitor_log.jsonl (one line per check), monitor_state.json (alert de-dupe,
        survives restarts)
"""
import argparse
import email.utils
import http.cookiejar
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urlparse

try:
    import msvcrt
    import winsound
except ImportError:  # not Windows
    msvcrt = winsound = None

BASE_DIR = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) PS5StockMonitor/1.0 (personal use)"
CF_MARKERS = re.compile(
    r"just a moment|cf-chl|attention required|cloudflare ray id|sorry, you have been blocked|/cdn-cgi/challenge-platform/",
    re.I,
)
C = {"g": "\033[92m", "y": "\033[93m", "r": "\033[91m", "d": "\033[90m", "b": "\033[1m", "0": "\033[0m"}

LOG_FILE = BASE_DIR / "monitor_log.jsonl"
STATE_FILE = BASE_DIR / "monitor_state.json"

DOTLIFE_GQL_URL = "https://www.dotlife.store/graphql"
DOTLIFE_QUERY = """
query StockCheck($urlKey: String!) {
  products(filter: { url_key: { eq: $urlKey } }) {
    items { name sku url_key stock_status }
  }
}
"""

# Per-retailer page markers. Override per item with "ready_regex" / "soldout_regex".
# Tune these against the real pages: run --once and read the detail column.
RETAILER_PATTERNS = {
    "banana": {
        "ready_regex": "เพิ่มลงตะกร้า|ใส่ตะกร้า|ซื้อเลย|Add to cart|Buy now",
        "soldout_regex": "สินค้าหมด|หมดชั่วคราว|Out of stock|Sold out|แจ้งเตือนเมื่อมีสินค้า",
    },
    "sony": {
        "ready_regex": "Add to Cart|Buy Now|เพิ่มลงตะกร้า",
        "soldout_regex": "Sold out|Out of stock|สินค้าหมด",
    },
    "dotlife": {
        # schema.org tags first: stores embed them in the page data even when buttons are drawn by JavaScript
        "ready_regex": "schema\\.org/InStock|Add to cart|เพิ่มลงตะกร้า|ใส่ตะกร้า|Buy now|ซื้อเลย",
        # "Out of Stock (Online) - Find a store near you" and the notify-me bar, from the live page
        "soldout_regex": "schema\\.org/OutOfStock|Out of Stock \\(Online\\)|Out of stock|Sold out|สินค้าหมด|แจ้งเตือนเมื่อสินค้าพร้อมจำหน่าย",
    },
    "generic": {
        "ready_regex": "Add to cart|เพิ่มลงตะกร้า|ใส่ตะกร้า|Buy now",
        "soldout_regex": "Sold out|Out of stock|สินค้าหมด",
    },
}


def now():
    return datetime.now().strftime("%H:%M:%S")


def retailer_of(item):
    return item.get("retailer", "generic")


def scope_key(item):
    """Identify the isolation bucket for 403 blocks so unrelated generic URLs don't halt each other."""
    r = retailer_of(item)
    if r == "generic":
        return (r, urlparse(item.get("url", "")).netloc.lower())
    return (r,)


def patterns(item):
    base = RETAILER_PATTERNS.get(retailer_of(item), RETAILER_PATTERNS["generic"])
    return item.get("ready_regex", base["ready_regex"]), item.get("soldout_regex", base["soldout_regex"])


def log_check(item, state, detail, status):
    """Append one JSON line per check: what was checked, when, and what we concluded."""
    rec = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "retailer": retailer_of(item),
        "item": item["name"],
        "http": status,
        "state": state,
        "detail": detail,
    }
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(trackers):
    try:
        STATE_FILE.write_text(json.dumps({t.item["name"]: t.alerted for t in trackers}), encoding="utf-8")
    except OSError:
        pass


def is_valid_url(url):
    p = urlparse(url or "")
    return p.scheme in ("http", "https") and bool(p.netloc)


def dotlife_url_key(url):
    path = urlparse(url).path.strip("/")
    if path.endswith(".html"):
        path = path[:-5]
    return path.rsplit("/", 1)[-1]


def sony_product_handle(url):
    parts = [p for p in urlparse(url).path.split("/") if p]
    if "products" in parts:
        idx = parts.index("products")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return ""


_OPENERS = {}  # scope_key -> urllib.request.OpenerDirector


def _retailer_cfg(item, cfg=None):
    merged = {}
    if cfg:
        r_cfg = cfg.get("retailers", {}).get(retailer_of(item), {})
        if isinstance(r_cfg, dict):
            merged.update(r_cfg)
    for key in ("headers", "cookies", "cookie_file", "auth_token", "auth_env", "api_url", "stock_path", "in_stock_values", "out_of_stock_values", "block_cooldown_seconds", "store", "search_query"):
        if key in item:
            if key == "headers" and isinstance(merged.get("headers"), dict) and isinstance(item["headers"], dict):
                merged["headers"] = {**merged["headers"], **item["headers"]}
            else:
                merged[key] = item[key]
    return merged


def _get_opener(item, r_cfg):
    key = (scope_key(item), r_cfg.get("cookie_file", ""))
    if key not in _OPENERS:
        cookie_file = r_cfg.get("cookie_file")
        if cookie_file:
            cj = http.cookiejar.MozillaCookieJar(str(cookie_file))
            try:
                cj.load(ignore_discard=True, ignore_expires=True)
            except (OSError, http.cookiejar.LoadError):
                pass
        else:
            cj = http.cookiejar.CookieJar()
        _OPENERS[key] = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    return _OPENERS[key]


def _build_auth_headers(r_cfg):
    hdrs = {}
    if isinstance(r_cfg.get("headers"), dict):
        hdrs.update({str(k): str(v) for k, v in r_cfg["headers"].items()})
    token = r_cfg.get("auth_token") or (os.environ.get(r_cfg["auth_env"]) if r_cfg.get("auth_env") else None)
    if token and not any(k.lower() == "authorization" for k in hdrs):
        hdrs["Authorization"] = token if token.lower().startswith(("bearer ", "basic ", "token ")) else f"Bearer {token}"
    if r_cfg.get("cookies") and not any(k.lower() == "cookie" for k in hdrs):
        hdrs["Cookie"] = str(r_cfg["cookies"])
    return hdrs


def _request(url, method="GET", payload=None, headers=None, opener=None, timeout=15, max_bytes=1_500_000):
    hdrs = {"User-Agent": UA, "Accept-Language": "th,en;q=0.8"}
    data = None
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    open_fn = opener.open if opener else urllib.request.urlopen
    try:
        with open_fn(req, timeout=timeout) as r:
            r_hdrs = {k.lower(): v for k, v in r.headers.items()}
            return r.status, r_hdrs, r.read(max_bytes).decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        e_hdrs = {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
        body = e.read(200_000).decode("utf-8", "ignore") if e.fp else ""
        return e.code, e_hdrs, body


def fetch(url, timeout=15, headers=None, opener=None):
    status, _, body = _request(url, method="GET", headers=headers, opener=opener, timeout=timeout)
    return status, body


def post_json(url, payload, headers=None, timeout=15, opener=None):
    status, _, body = _request(
        url, method="POST", payload=payload, headers=headers, opener=opener, timeout=timeout, max_bytes=500_000
    )
    return status, body


def _parse_retry_after(headers):
    raw = (headers or {}).get("retry-after", "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return max(1, min(int(raw), 3600))
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        secs = int((dt - datetime.now(timezone.utc)).total_seconds())
        return max(1, min(secs, 3600))
    except (TypeError, ValueError):
        return None


def _is_waf_block(status, body, headers):
    hdrs = headers or {}
    cf_mitigated = hdrs.get("cf-mitigated", "").lower()
    server = hdrs.get("server", "").lower()
    ctype = hdrs.get("content-type", "").lower()
    snippet = body[:6000]
    if "challenge" in cf_mitigated or CF_MARKERS.search(snippet):
        return True
    if status == 403 and server == "cloudflare" and ("html" in ctype or "<html" in snippet.lower()):
        return True
    return False


def check_http_error(status, body, headers=None):
    """Classify HTTP errors while keeping 429 rate limits and non-WAF 403s distinct from WAF blocks."""
    hdrs = headers or {}
    if status == 429:
        retry_s = _parse_retry_after(hdrs)
        suffix = f", retry after {retry_s}s" if retry_s else ""
        return "error", f"HTTP 429 (rate limited{suffix})"
    if status == 403:
        if _is_waf_block(status, body, hdrs):
            ray = hdrs.get("cf-ray")
            ray_note = f", CF-Ray {ray}" if ray else ""
            return "blocked", f"HTTP 403 (WAF/bot protection{ray_note})"
        return "error", "HTTP 403 (forbidden / auth or endpoint rejected)"
    if _is_waf_block(status, body, hdrs):
        return "blocked", f"HTTP {status} (bot protection challenge)"
    if status == 401:
        return "error", "HTTP 401 (authentication required)"
    if status == 404:
        return "error", "404 not listed yet"
    if status >= 400:
        return "error", f"HTTP {status}"
    return None


LAST_FETCH = {}  # item name -> (status, body) of the latest check, used by --debug
LAST_RETRY_AFTER = {}  # item name -> Retry-After seconds from latest 429


def _record_response(item, status, headers, body):
    LAST_FETCH[item["name"]] = (status, body)
    retry_s = _parse_retry_after(headers) if status == 429 else None
    if retry_s:
        LAST_RETRY_AFTER[item["name"]] = retry_s
    else:
        LAST_RETRY_AFTER.pop(item["name"], None)


def classify_dotlife(item, cfg=None):
    """Query Dotlife's Venia GraphQL API because the product HTML is an empty client-side SPA shell."""
    url_key = dotlife_url_key(item["url"])
    if not url_key:
        return "error", "invalid Dotlife product URL", None
    r_cfg = _retailer_cfg(item, cfg)
    opener = _get_opener(item, r_cfg)
    hdrs = _build_auth_headers(r_cfg)
    hdrs["Store"] = r_cfg.get("store", "dth")
    hdrs.setdefault("Accept", "application/json")
    try:
        status, resp_hdrs, body = _request(
            DOTLIFE_GQL_URL,
            method="POST",
            payload={"query": DOTLIFE_QUERY, "variables": {"urlKey": url_key}},
            headers=hdrs,
            opener=opener,
            max_bytes=500_000,
        )
    except Exception as e:
        return "error", str(e)[:60], None
    _record_response(item, status, resp_hdrs, body)
    err = check_http_error(status, body, resp_hdrs)
    if err:
        return err[0], err[1], status
    try:
        payload = json.loads(body)
        if payload.get("errors"):
            msg = payload["errors"][0].get("message", "GraphQL error")
            return "error", f"GraphQL: {msg[:50]}", status
        items = payload["data"]["products"]["items"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return "error", "unexpected GraphQL response", status
    if not items:
        return "error", f"product not found ({url_key})", status
    stock = items[0].get("stock_status")
    if stock == "IN_STOCK":
        return "available", f"GraphQL {stock}", status
    if stock == "OUT_OF_STOCK":
        return "out_of_stock", f"GraphQL {stock}", status
    return "error", f"unknown stock_status={stock!r}", status


def classify_sony(item, cfg=None):
    """Query Sony Store Thailand's Shopify JSON endpoints (with suggest.json fallback on 429)."""
    handle = sony_product_handle(item["url"])
    if not handle:
        return None  # non-product URL: fall back to HTML pattern check
    parsed = urlparse(item["url"])
    base = f"{parsed.scheme}://{parsed.netloc}"
    variant_id = (parse_qs(parsed.query).get("variant") or [None])[0]
    r_cfg = _retailer_cfg(item, cfg)
    opener = _get_opener(item, r_cfg)
    hdrs = _build_auth_headers(r_cfg)
    hdrs.setdefault("Accept", "application/json")

    js_url = f"{base}/products/{handle}.js"
    try:
        status, resp_hdrs, body = _request(js_url, headers=hdrs, opener=opener)
    except Exception as e:
        return "error", str(e)[:60], None
    _record_response(item, status, resp_hdrs, body)
    if status == 200:
        try:
            prod = json.loads(body)
            variants = prod.get("variants") or []
            if variant_id:
                matched = [v for v in variants if str(v.get("id")) == str(variant_id)]
                if matched:
                    avail = bool(matched[0].get("available"))
                    return ("available" if avail else "out_of_stock"), f"Shopify variant available={avail}", status
            avail = prod.get("available")
            if avail is None and variants:
                avail = any(bool(v.get("available")) for v in variants)
            if isinstance(avail, bool):
                return ("available" if avail else "out_of_stock"), f"Shopify .js available={avail}", status
        except (ValueError, TypeError, AttributeError):
            pass

    if status in (429, 403, 404):
        query = r_cfg.get("search_query") or handle.replace("-", " ")
        suggest_url = f"{base}/search/suggest.json?q={quote_plus(query)}&resources[type]=product"
        try:
            s_status, s_hdrs, s_body = _request(suggest_url, headers=hdrs, opener=opener)
        except Exception as e:
            return "error", str(e)[:60], None
        s_err = check_http_error(s_status, s_body, s_hdrs)  # was undefined -> NameError crashed the whole process
        if not s_err:
            try:
                prods = json.loads(s_body)["resources"]["results"]["products"]
            except (ValueError, KeyError, TypeError):
                prods = []
            for p in prods:
                if p.get("handle") == handle:
                    _record_response(item, s_status, s_hdrs, s_body)
                    avail = bool(p.get("available"))
                    return ("available" if avail else "out_of_stock"), f"Shopify suggest available={avail}", s_status
        elif s_err[0] == "blocked":
            _record_response(item, s_status, s_hdrs, s_body)
            return s_err[0], s_err[1], s_status

    err = check_http_error(status, body, resp_hdrs)
    if err:
        return err[0], err[1], status
    return "error", "unexpected Shopify product response", status


def _extract_json_path(data, path):
    cur = data
    for part in str(path).split("."):
        if isinstance(cur, list) and part.isdigit():
            cur = cur[int(part)]
        elif isinstance(cur, dict):
            cur = cur[part]
        else:
            raise KeyError(part)
    return cur


def classify_api(item, r_cfg):
    """Query a configured authorized JSON endpoint (e.g., partner feed or proxy API)."""
    opener = _get_opener(item, r_cfg)
    hdrs = _build_auth_headers(r_cfg)
    hdrs.setdefault("Accept", "application/json")
    try:
        status, resp_hdrs, body = _request(r_cfg["api_url"], headers=hdrs, opener=opener)
    except Exception as e:
        return "error", str(e)[:60], None
    _record_response(item, status, resp_hdrs, body)
    err = check_http_error(status, body, resp_hdrs)
    if err:
        return err[0], err[1], status
    stock_path = r_cfg.get("stock_path")
    if stock_path:
        try:
            val = _extract_json_path(json.loads(body), stock_path)
        except (ValueError, KeyError, IndexError, TypeError):
            return "error", f"API missing {stock_path}", status
        in_vals = set(r_cfg.get("in_stock_values", [True, "IN_STOCK", "in_stock", "available"]))
        out_vals = set(r_cfg.get("out_of_stock_values", [False, "OUT_OF_STOCK", "out_of_stock", "sold_out"]))
        if val in in_vals:
            return "available", f"API {stock_path}={val!r}", status
        if val in out_vals:
            return "out_of_stock", f"API {stock_path}={val!r}", status
        return "error", f"API unknown {stock_path}={val!r}", status
    ready_re, soldout_re = patterns(item)
    if re.search(soldout_re, body, re.I):
        return "out_of_stock", "API regex match", status
    if re.search(ready_re, body, re.I):
        return "available", "API regex match", status
    return "error", "API no known marker", status


def classify(item, cfg=None):
    """-> (state, detail, http_status). Never raises: one retailer's failure must not kill the monitor."""
    try:
        return _classify(item, cfg)
    except Exception as e:  # safety net for parser/logic bugs
        return "error", f"{type(e).__name__}: {str(e)[:50]}", None


def _classify(item, cfg=None):
    """-> (state, detail, http_status). state: available | out_of_stock | blocked | error"""
    r_cfg = _retailer_cfg(item, cfg)
    if r_cfg.get("api_url"):
        return classify_api(item, r_cfg)
    if retailer_of(item) == "dotlife" and not item.get("ready_regex") and not item.get("soldout_regex"):
        return classify_dotlife(item, cfg)
    if retailer_of(item) == "sony" and not item.get("ready_regex") and not item.get("soldout_regex"):
        res = classify_sony(item, cfg)
        if res is not None:
            return res
    ready_re, soldout_re = patterns(item)
    opener = _get_opener(item, r_cfg)
    hdrs = _build_auth_headers(r_cfg)
    hdrs.setdefault("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8")
    try:
        status, resp_hdrs, body = _request(item["url"], headers=hdrs, opener=opener)
    except Exception as e:
        return "error", str(e)[:60], None
    _record_response(item, status, resp_hdrs, body)
    err = check_http_error(status, body, resp_hdrs)
    if err:
        return err[0], err[1], status
    if re.search(soldout_re, body, re.I):
        return "out_of_stock", "", status
    if re.search(ready_re, body, re.I):
        return "available", "", status
    return "error", "no known marker on page (check regexes)", status


def notify(cfg, title, msg, url=None, priority="default"):
    topic = cfg.get("ntfy_topic")
    if not topic or topic.startswith("CHANGE-ME"):
        return
    h = {"Title": title, "Priority": priority, "Tags": "video_game"}
    if url:
        h["Click"] = url
    try:
        urllib.request.urlopen(
            urllib.request.Request(f"https://ntfy.sh/{topic}", data=msg.encode(), headers=h), timeout=10
        )
    except Exception as e:
        print(f"{now()} ntfy failed: {e}")


def beep(on):
    if winsound:
        if on:
            winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_LOOP)
        else:
            winsound.PlaySound(None, winsound.SND_PURGE)


class Tracker:
    def __init__(self, item, confirm, alerted=False, cfg=None):
        self.item, self.confirm = item, confirm
        self.state, self.detail = "starting", ""
        self.ready_streak = 0
        self.errors = 0
        self.alerted = alerted  # restored from monitor_state.json so restarts don't re-alert
        self.error_alerted = False
        self.block_alerted = False
        self.block_count = 0  # consecutive blocks, drives cooldown escalation
        self.halted = False
        self.last = None
        self.next_at = 0.0
        api_url = _retailer_cfg(item, cfg).get("api_url", "")
        if not item.get("enabled", True):
            self.halted, self.state, self.detail, self.next_at = True, "disabled", "disabled in config", float("inf")
        elif not is_valid_url(item.get("url", "")) and not is_valid_url(api_url):
            self.halted, self.state, self.detail, self.next_at = True, "disabled", "placeholder URL", float("inf")

    def halt(self, detail):
        """Stop checking this item for good (until the script is restarted)."""
        self.halted, self.state, self.detail = True, "blocked", detail
        self.ready_streak = 0
        self.next_at = float("inf")

    def cooldown(self, detail, seconds):
        """Pause checking this item for a cooldown period without halting the process."""
        self.halted, self.state, self.detail = False, "blocked", detail
        self.ready_streak = 0
        self.next_at = time.time() + seconds + random.uniform(0, 3)

    def update(self, cfg, base_interval):
        state, detail, status = classify(self.item, cfg)
        log_check(self.item, state, detail, status)
        self.state, self.detail, self.last = state, detail, time.time()
        fire = False

        if state == "available":
            self.ready_streak += 1  # 2/2 confirmation: consecutive "available" checks
            if self.ready_streak >= self.confirm and not self.alerted:
                self.alerted, fire = True, True
        else:
            self.ready_streak = 0
            if state == "out_of_stock":
                self.alerted = False  # re-arm for the next drop

        if state == "error":
            self.errors += 1
            if self.errors == 5 and not self.error_alerted:
                self.error_alerted = True
                notify(cfg, "Monitor problem", f"{self.item['name']}: {state} {detail}", priority="low")
        elif state != "blocked":
            self.errors, self.error_alerted, self.block_alerted, self.block_count = 0, False, False, 0

        retry_after = LAST_RETRY_AFTER.pop(self.item["name"], None)
        # backoff: x2 per consecutive failure, capped at 10 min (honoring Retry-After on 429)
        wait = min(base_interval * (2 ** min(self.errors, 4)), 600)
        if retry_after:
            wait = max(wait, retry_after)
        self.next_at = time.time() + wait + random.uniform(0, 3)
        return fire


def render(trackers, interval, log):
    out = ["\033[2J\033[H"]
    out.append(f"{C['b']}PS5 stock monitor{C['0']}  {now()}  | every {interval}s | Q quit  R refresh  M mute\n")
    for t in trackers:
        col, label = {
            "available": (C["g"], "AVAILABLE"),
            "out_of_stock": (C["y"], "out of stock"),
            "blocked": (C["r"], "BLOCKED (stopped)" if t.halted else "BLOCKED"),
            "error": (C["r"], "error"),
            "disabled": (C["d"], "disabled"),
            "starting": (C["d"], "starting"),
        }[t.state]
        ago = f"{int(time.time() - t.last)}s ago" if t.last else "-"
        out.append(f"{C['b']}{t.item['name']}{C['0']} {C['d']}[{retailer_of(t.item)}]{C['0']}  {col}● {label}{C['0']} {t.detail}")
        out.append(f"   checked {ago} | confirmed {min(t.ready_streak, t.confirm)}/{t.confirm} | errors {t.errors}\n")
    out.append(f"{C['d']}Recent events{C['0']}")
    out.extend(log[-8:])
    print("\n".join(out), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(BASE_DIR / "monitor_config.json"))
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--debug", action="store_true", help="with --once: save each page to dump_*.html/.json and show match details")
    ap.add_argument("--test-alert", action="store_true")
    a = ap.parse_args()
    cfg_path = Path(a.config)
    if not cfg_path.is_absolute() and not cfg_path.exists() and (BASE_DIR / cfg_path).exists():
        cfg_path = BASE_DIR / cfg_path
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    interval = max(cfg.get("interval_seconds", 60), 20)  # floor keeps it polite
    confirm = cfg.get("confirm_rounds", 2)

    if a.test_alert:
        notify(cfg, "Test alert", "ntfy works", cfg["items"][0]["url"], "high")
        beep(True)
        time.sleep(2)
        beep(False)
        return

    saved = load_state()
    trackers = [Tracker(i, confirm, saved.get(i["name"], False), cfg=cfg) for i in cfg["items"]]
    log = []

    def halt_retailer(blocked_tracker, log):
        """WAF/403 block: isolate only that retailer/host (stop or cooldown), alert once, keep others running."""
        r = retailer_of(blocked_tracker.item)
        scope = scope_key(blocked_tracker.item)
        why = blocked_tracker.detail
        r_cfg = _retailer_cfg(blocked_tracker.item, cfg)
        # Default: auto-retry after a cooldown that doubles on each consecutive block (15 min -> 6 h cap).
        # Set block_cooldown_seconds to 0 (globally, per retailer or per item) to stop that retailer until restart.
        base_cd = int(r_cfg.get("block_cooldown_seconds", cfg.get("block_cooldown_seconds", 900)) or 0)
        blocked_tracker.block_count += 1
        cooldown_s = min(base_cd * (2 ** min(blocked_tracker.block_count - 1, 5)), 21600) if base_cd > 0 else 0
        already_alerted = blocked_tracker.block_alerted
        for x in trackers:
            if scope_key(x.item) == scope and not x.halted:
                x.block_alerted = True
                x.block_count = blocked_tracker.block_count
                if cooldown_s > 0:
                    x.cooldown(f"cooldown {cooldown_s}s: {why}", cooldown_s)
                else:
                    x.halt(f"stopped: {why}")
        if cooldown_s > 0:
            log.append(f"{C['r']}{now()} {r}: {why} -> cooling down for {cooldown_s}s{C['0']}")
            msg = f"{why}. Cooling down {r} for {cooldown_s}s (retries automatically); other retailers continue. For a durable fix configure an authorized api_url, cookie_file or auth_token for {r}."
        else:
            log.append(f"{C['r']}{now()} {r}: {why} -> stopped checking this retailer{C['0']}")
            msg = f"{why}. Stopped checking {r}; other retailers continue. Restart later or supply authorized endpoint/session."
        if not already_alerted:
            notify(
                cfg,
                f"{r} blocked the monitor",
                msg,
                priority="default",
            )

    if a.once:
        for t in trackers:
            if t.halted or (t.state == "blocked" and t.next_at > time.time()):
                print(f"{t.item['name']}: {t.state} ({t.detail})")
                continue
            t.update(cfg, interval)
            if t.state == "blocked":
                halt_retailer(t, [])
            print(f"{t.item['name']}: {t.state} {t.detail}")
            if a.debug and t.item["name"] in LAST_FETCH:
                status, body = LAST_FETCH[t.item["name"]]
                is_json = body.lstrip().startswith("{")
                ext = ".json" if is_json else ".html"
                dump = BASE_DIR / ("dump_" + re.sub(r"\W+", "_", t.item["name"]) + ext)
                dump.write_text(body, encoding="utf-8")
                print(f"   HTTP {status}, {len(body)} chars, saved to {dump}")
                if is_json:
                    print(f"   payload: {body[:300]}")
                else:
                    ready_re, soldout_re = patterns(t.item)
                    print(f"   soldout_regex matches: {sorted(set(re.findall(soldout_re, body, re.I)))[:5]}")
                    print(f"   ready_regex matches:   {sorted(set(re.findall(ready_re, body, re.I)))[:5]}")
                    for m in list(re.finditer(r"stock|availability|ตะกร้า|หมด|cart", body, re.I))[:6]:
                        s = body[max(0, m.start() - 40): m.end() + 60].replace("\n", " ")
                        print(f"   ...{s}...")
        return

    while True:
        for t in trackers:
            if not t.halted and time.time() >= t.next_at:
                before = t.state
                fired = t.update(cfg, interval)
                save_state(trackers)
                if t.state == "blocked":
                    halt_retailer(t, log)
                elif fired:
                    msg = f"{t.item['name']} is AVAILABLE\n{t.item['url']}"
                    log.append(f"{C['g']}{now()} {t.item['name']} AVAILABLE{C['0']}")
                    notify(cfg, "PS5 AVAILABLE", msg, t.item["url"], "urgent")
                    beep(True)
                    if cfg.get("open_browser", True):
                        try:
                            webbrowser.open(t.item["url"])  # your normal browser, your logins
                        except Exception:
                            pass
                elif t.state != before:
                    log.append(f"{now()} {t.item['name']}: {before} -> {t.state} {t.detail}")
        render(trackers, interval, log)

        end = time.time() + 1
        while time.time() < end:
            if msvcrt and msvcrt.kbhit():
                k = msvcrt.getwch().lower()
                if k == "q":
                    beep(False)
                    return
                if k == "m":
                    beep(False)
                if k == "r":
                    for t in trackers:
                        if not t.halted:
                            t.next_at = 0
            time.sleep(0.1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        beep(False)
        sys.exit(0)
