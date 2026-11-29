"""
Local web UI for monitor.py: paste a product link and it starts monitoring.

    python ui.py                 # http://127.0.0.1:8080 (opens your browser)
    python ui.py --port 9000 --no-browser

Python 3 standard library only. Listens on 127.0.0.1 so only this computer can reach it.
Uses monitor.py's checker, so alerts, sound, 403 cooldowns and state files behave the same.
Items are saved to monitor_config.json (other keys in that file are preserved).
"""
import argparse
import json
import re
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import monitor as m

CFG_PATH = m.BASE_DIR / "monitor_config.json"
ANSI = re.compile(r"\033\[[0-9;]*[A-Za-z]")
LOCK = threading.RLock()
LOG = []
STATE = {"cfg": None, "trackers": [], "interval": 60, "confirm": 2}

# domain fragment -> retailer key (anything else is "generic")
DOMAINS = {"sony.co.th": "sony", "dotlife.store": "dotlife", "banana.co.th": "banana", "powerbuy.co.th": "powerbuy"}


def load_cfg():
    try:
        cfg = json.loads(CFG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    cfg.setdefault("ntfy_topic", "CHANGE-ME")
    cfg.setdefault("interval_seconds", 60)
    cfg.setdefault("confirm_rounds", 2)
    cfg.setdefault("open_browser", True)
    cfg.setdefault("items", [])
    return cfg


def save_cfg():
    tmp = CFG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(STATE["cfg"], indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CFG_PATH)


def detect_retailer(url):
    host = urlparse(url).netloc.lower()
    for frag, key in DOMAINS.items():
        if host == frag or host.endswith("." + frag) or frag in host:
            return key
    return "generic"


def guess_name(url):
    """Page title if reachable and not a challenge page, otherwise the last URL path segment."""
    slug = urlparse(url).path.strip("/").rsplit("/", 1)[-1] or urlparse(url).netloc
    slug = re.sub(r"\.html?$", "", slug).replace("-", " ").replace("_", " ").strip() or url
    try:
        status, body = m.fetch(url, timeout=8)
        if status == 200 and not m.CF_MARKERS.search(body[:6000]):
            t = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
            if t:
                title = re.sub(r"\s+", " ", t.group(1)).strip()
                if title:
                    return title[:80]
    except Exception:
        pass
    return slug[:80]


def unique_name(name):
    names = {t.item["name"] for t in STATE["trackers"]}
    if name not in names:
        return name
    i = 2
    while f"{name} ({i})" in names:
        i += 1
    return f"{name} ({i})"


def find(name):
    for t in STATE["trackers"]:
        if t.item["name"] == name:
            return t
    return None


def add_item(url, name):
    url = (url or "").strip()
    if not m.is_valid_url(url):
        raise ValueError("Enter a full link starting with http:// or https://")
    with LOCK:
        if any(t.item.get("url") == url for t in STATE["trackers"]):
            raise ValueError("That link is already being monitored")
    name = (name or "").strip() or guess_name(url)  # network call outside the lock
    with LOCK:
        item = {"name": unique_name(name), "url": url, "retailer": detect_retailer(url)}
        STATE["cfg"]["items"].append(item)
        STATE["trackers"].append(m.Tracker(item, STATE["confirm"], False, cfg=STATE["cfg"]))
        save_cfg()
        LOG.append(f"{m.now()} added {item['name']} [{item['retailer']}]")
    return item


def remove_item(name):
    with LOCK:
        t = find(name)
        if not t:
            raise ValueError("Item not found")
        STATE["trackers"].remove(t)
        STATE["cfg"]["items"].remove(t.item)
        save_cfg()
        m.save_state(STATE["trackers"])
        LOG.append(f"{m.now()} removed {name}")


def toggle_item(name):
    """Pause (disable) or resume an item. Resume also clears a stopped/blocked state."""
    with LOCK:
        t = find(name)
        if not t:
            raise ValueError("Item not found")
        if t.item.get("enabled", True) is False or (t.halted and t.state == "blocked"):
            t.item["enabled"] = True
            t.halted, t.state, t.detail, t.next_at = False, "starting", "", 0.0
            t.errors = t.block_count = 0
        else:
            t.item["enabled"] = False
            t.halted, t.state, t.detail, t.next_at = True, "disabled", "paused", float("inf")
        save_cfg()


def check_now(name=None):
    with LOCK:
        for t in STATE["trackers"]:
            if (name is None or t.item["name"] == name) and t.item.get("enabled", True):
                if t.halted and t.state == "blocked":  # stopped by a block: resume on explicit request
                    t.halted = False
                t.next_at = 0.0


def snapshot():
    with LOCK:
        now = time.time()
        items = []
        for t in STATE["trackers"]:
            wait = int(t.next_at - now) if t.next_at not in (float("inf"),) and t.next_at > now else 0
            items.append({
                "name": t.item["name"], "url": t.item["url"], "retailer": m.retailer_of(t.item),
                "state": t.state, "detail": t.detail, "halted": t.halted,
                "paused": t.item.get("enabled", True) is False,
                "ago": int(now - t.last) if t.last else None,
                "next_in": wait if t.state == "blocked" and not t.halted else None,
                "streak": min(t.ready_streak, t.confirm), "confirm": t.confirm, "errors": t.errors,
            })
        return {"items": items, "log": [ANSI.sub("", x) for x in LOG[-15:]],
                "interval": STATE["interval"], "ntfy": not str(STATE["cfg"].get("ntfy_topic", "")).startswith("CHANGE-ME")}


def worker():
    while True:
        try:
            with LOCK:
                due = [t for t in STATE["trackers"] if not t.halted and time.time() >= t.next_at]
            for t in due:
                # the network check runs outside the lock; side effects are applied under it
                state, detail, status = m.classify(t.item, STATE["cfg"])
                with LOCK:
                    if t not in STATE["trackers"]:
                        continue
                    m.process_tracker(t, STATE["trackers"], STATE["cfg"], LOG, STATE["interval"], (state, detail, status))
        except Exception as e:  # never let the loop die
            LOG.append(f"{m.now()} worker error: {type(e).__name__}: {e}")
        time.sleep(1)


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Stock Monitor</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--fg:#1c2127;--mut:#6b7480;--bd:#dfe3e8;--ok:#13795b;--warn:#a15c00;--bad:#c0362c;--acc:#2456d6}
@media (prefers-color-scheme:dark){:root{--bg:#14171b;--card:#1d2127;--fg:#e8ebee;--mut:#9099a4;--bd:#2d333b;--ok:#4cc9a0;--warn:#e0a040;--bad:#f0746a;--acc:#7da2ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,sans-serif}
main{max-width:860px;margin:0 auto;padding:20px 16px 48px}
h1{font-size:20px;margin:0 0 16px}
form{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:6px}
input{padding:10px 12px;border:1px solid var(--bd);border-radius:8px;background:var(--card);color:var(--fg);font:inherit}
#url{flex:3 1 300px}#name{flex:1 1 150px}
button{padding:9px 14px;border:1px solid var(--bd);border-radius:8px;background:var(--card);color:var(--fg);font:inherit;cursor:pointer}
button.p{background:var(--acc);border-color:var(--acc);color:#fff}button:hover{filter:brightness(.96)}
#err{color:var(--bad);min-height:20px;margin:4px 0 12px;font-size:14px}
.bar{display:flex;justify-content:space-between;align-items:center;margin:8px 0;color:var(--mut);font-size:13px;gap:8px;flex-wrap:wrap}
.item{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:12px 14px;margin-bottom:10px}
.top{display:flex;justify-content:space-between;gap:10px;align-items:flex-start;flex-wrap:wrap}
.nm{font-weight:600;word-break:break-word}.nm a{color:inherit;text-decoration:none}.nm a:hover{text-decoration:underline}
.tag{font-size:12px;color:var(--mut);margin-left:6px;font-weight:400}
.st{font-weight:600;white-space:nowrap}.available{color:var(--ok)}.out_of_stock{color:var(--warn)}.blocked,.error{color:var(--bad)}.disabled,.starting{color:var(--mut)}
.meta{color:var(--mut);font-size:13px;margin-top:4px;word-break:break-word}
.acts{display:flex;gap:6px;margin-top:8px}.acts button{padding:5px 10px;font-size:13px}
pre{background:var(--card);border:1px solid var(--bd);border-radius:10px;padding:10px 12px;font-size:12.5px;white-space:pre-wrap;color:var(--mut);margin:0}
.empty{color:var(--mut);padding:24px 0;text-align:center}
</style></head><body><main>
<h1>Stock Monitor</h1>
<form id="f"><input id="url" placeholder="Paste a product link" autocomplete="off" required>
<input id="name" placeholder="Name (optional)" autocomplete="off"><button class="p">Add</button></form>
<div id="err"></div>
<div class="bar"><span id="info"></span><span><button id="chk">Check all now</button> <button id="mute">Mute sound</button></span></div>
<div id="list"></div>
<div class="bar"><span>Recent events</span></div><pre id="log"></pre>
</main><script>
const H={"Content-Type":"application/json","X-Requested-With":"monitor-ui"};
const $=id=>document.getElementById(id);
const LABEL={available:"AVAILABLE",out_of_stock:"Out of stock",blocked:"Blocked",error:"Error",disabled:"Paused",starting:"Starting"};
async function api(path,body){const r=await fetch(path,{method:"POST",headers:H,body:JSON.stringify(body||{})});const j=await r.json();if(!r.ok)throw new Error(j.error||"Request failed");return j}
function el(t,c,x){const e=document.createElement(t);if(c)e.className=c;if(x!==undefined)e.textContent=x;return e}
function btn(txt,fn){const b=el("button",null,txt);b.onclick=async()=>{try{await fn();load()}catch(e){$("err").textContent=e.message}};return b}
function card(i){
  const d=el("div","item"),top=el("div","top"),l=el("div","nm"),a=el("a",null,i.name);a.href=i.url;a.target="_blank";a.rel="noopener";
  l.append(a,el("span","tag","["+i.retailer+"]"));
  let s=LABEL[i.state]||i.state; if(i.state==="blocked"&&i.halted)s="Blocked (stopped)";
  top.append(l,el("div","st "+i.state,"● "+s));
  const meta=[];if(i.detail)meta.push(i.detail);
  meta.push(i.ago===null?"not checked yet":"checked "+i.ago+"s ago");
  meta.push("confirmed "+i.streak+"/"+i.confirm);if(i.errors)meta.push("errors "+i.errors);
  if(i.next_in)meta.push("retry in "+Math.ceil(i.next_in/60)+" min");
  const acts=el("div","acts");
  acts.append(btn("Check now",()=>api("/api/check",{name:i.name})),
    btn(i.paused?"Resume":(i.halted&&i.state==="blocked"?"Resume":"Pause"),()=>api("/api/toggle",{name:i.name})),
    btn("Remove",()=>{if(confirm("Remove "+i.name+"?"))return api("/api/remove",{name:i.name})}));
  d.append(top,el("div","meta",meta.join(" · ")),acts);return d}
async function load(){
  try{const r=await fetch("/api/state");const s=await r.json();
    $("info").textContent=s.items.length+" item(s) · every "+s.interval+"s · phone alerts "+(s.ntfy?"on":"off (set ntfy_topic in monitor_config.json)");
    const L=$("list");L.replaceChildren();
    if(!s.items.length)L.append(el("div","empty","Paste a link above to start monitoring."));
    s.items.forEach(i=>L.append(card(i)));$("log").textContent=s.log.join("\n")||"-"}catch(e){}}
$("f").onsubmit=async e=>{e.preventDefault();$("err").textContent="";const b=e.target.querySelector("button");b.disabled=true;
  try{await api("/api/add",{url:$("url").value,name:$("name").value});$("url").value=$("name").value="";load()}
  catch(x){$("err").textContent=x.message}b.disabled=false};
$("chk").onclick=()=>api("/api/check",{}).then(load);$("mute").onclick=()=>api("/api/mute",{});
load();setInterval(load,2000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "StockMonitorUI"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self):
        # blocks DNS-rebinding: only accept requests addressed to this computer
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return host in ("127.0.0.1", "localhost", "::1")

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, json.dumps({"error": "forbidden"}))
        path = urlparse(self.path).path
        if path == "/":
            return self._send(200, PAGE, "text/html")
        if path == "/api/state":
            return self._send(200, json.dumps(snapshot(), ensure_ascii=False))
        self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        # custom header + Host check stop other websites from driving this local API
        if not self._host_ok() or self.headers.get("X-Requested-With") != "monitor-ui":
            return self._send(403, json.dumps({"error": "forbidden"}))
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 20_000)
            data = json.loads(self.rfile.read(n) or b"{}")
            path = urlparse(self.path).path
            if path == "/api/add":
                res = {"ok": True, "item": add_item(data.get("url"), data.get("name"))}
            elif path == "/api/remove":
                remove_item(data.get("name")); res = {"ok": True}
            elif path == "/api/toggle":
                toggle_item(data.get("name")); res = {"ok": True}
            elif path == "/api/check":
                check_now(data.get("name")); res = {"ok": True}
            elif path == "/api/mute":
                m.beep(False); res = {"ok": True}
            else:
                return self._send(404, json.dumps({"error": "not found"}))
            self._send(200, json.dumps(res, ensure_ascii=False))
        except ValueError as e:
            self._send(400, json.dumps({"error": str(e)}))
        except Exception as e:
            self._send(500, json.dumps({"error": f"{type(e).__name__}: {e}"}))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()

    cfg = load_cfg()
    STATE["cfg"] = cfg
    STATE["interval"] = max(cfg.get("interval_seconds", 60), 20)  # same politeness floor as monitor.py
    STATE["confirm"] = cfg.get("confirm_rounds", 2)
    saved = m.load_state()
    STATE["trackers"] = [m.Tracker(i, STATE["confirm"], saved.get(i["name"], False), cfg=cfg) for i in cfg["items"]]

    threading.Thread(target=worker, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    url = f"http://127.0.0.1:{a.port}"
    print(f"Stock Monitor UI running at {url}  (Ctrl+C to stop)")
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        m.beep(False)
        srv.server_close()


if __name__ == "__main__":
    main()
