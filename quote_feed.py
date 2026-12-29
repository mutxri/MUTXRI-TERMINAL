"""quote_feed.py - the licensed price feed, held in memory and handed to the terminal.

IN   POST /api/feed/quotes   header X-Feed-Key. The SHA-256 of that key is the
     FEED_KEY_SHA256 environment variable; while it is unset the route refuses
     everything, so the server cannot be fed until the operator says so.
     body {ex, at, delay, state, audience, rows:[{t,p,pc,o,h,l,v,to,ts}]}
OUT  GET /api/live/quotes?ex=NSE&since=<seq>   only the rows that moved.

A feed that stops is worse than no feed, because the last price goes on looking
current. So every push is also a heartbeat: when none has arrived for STALE
seconds the exchange answers on:false and every panel goes back to the board.
"""
import hashlib, hmac, os, threading, time

EXES = ("NSE", "NGX", "JSE", "EGX")
AUDIENCES = ("pro", "signed", "all")
STALE = 180
FIELDS = ("p", "pc", "o", "h", "l", "v", "to")
_lock = threading.Lock()
_ex = {}
_seq = int(time.time() * 1000)      # always ahead of the numbering before a restart


def _num(x):
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    return x if x == x and abs(x) != float("inf") and x >= 0 else None


def _key_ok(key):
    want = (os.environ.get("FEED_KEY_SHA256") or "").strip().lower()
    return bool(key) and len(want) == 64 and \
        hmac.compare_digest(hashlib.sha256(key.encode()).hexdigest(), want)


def ingest(key, body):
    global _seq
    if not _key_ok(key):
        return {"ok": False, "error": "Unauthorized"}
    ex = str(body.get("ex") or "").upper()
    rows = body.get("rows")
    if ex not in EXES or not isinstance(rows, list) or len(rows) > 2000:
        return {"ok": False, "error": "ex and rows are required"}
    now = time.time()
    delay = _num(body.get("delay"))
    aud = body.get("audience") if body.get("audience") in AUDIENCES else "signed"
    state = body.get("state") if body.get("state") in ("open", "closed") else "open"
    if delay is None:
        return {"ok": False, "error": "delay (minutes, 0 for real time) is required"}
    kept = old = bad = 0
    with _lock:
        s = _ex.setdefault(ex, {"rows": {}})
        _seq = max(_seq + 1, int(now * 1000))
        for r in rows:
            t = str((r or {}).get("t") or "").upper() if isinstance(r, dict) else ""
            p = _num(r.get("p")) if t else None
            ts = _num(r.get("ts")) if t else None
            if not t or len(t) > 24 or not p or not ts or ts > now + 120:
                bad += 1
                continue
            had = s["rows"].get(t)
            if had and had["ts"] > ts:
                old += 1
                continue
            new = {"t": t, "ts": ts}
            for k in FIELDS:
                v = _num(r.get(k))
                if v is not None:
                    new[k] = v
            if had and all(had.get(k) == new.get(k) for k in FIELDS):
                had["ts"] = ts
                continue
            new["n"] = _seq
            s["rows"][t] = new
            kept += 1
        s.update({"at": now, "delay": delay, "state": state, "audience": aud})
    return {"ok": True, "changed": kept, "older": old, "rejected": bad}


def read(ex, since, plan):
    """plan: 'anonymous' | 'free' | 'pro'"""
    ex = str(ex or "").upper()
    off = {"ok": True, "on": False, "ex": ex, "rows": []}
    with _lock:
        s = _ex.get(ex)
        if not s or time.time() - s.get("at", 0) > STALE:
            return off
        if (s["audience"] == "pro" and plan != "pro") or (s["audience"] == "signed" and plan == "anonymous"):
            return dict(off, locked=s["audience"])
        rows = [dict(r) for r in s["rows"].values() if r["n"] > since]
        seq = max([r["n"] for r in s["rows"].values()] or [0])
        return {"ok": True, "on": True, "ex": ex, "at": s["at"], "delay": s["delay"],
                "state": s["state"], "seq": seq, "rows": rows}


def status():
    now = time.time()
    with _lock:
        return {"keyed": len((os.environ.get("FEED_KEY_SHA256") or "").strip()) == 64,
                "live": {e: {"rows": len(s["rows"]), "age_s": round(now - s.get("at", 0)), "delay": s.get("delay")}
                         for e, s in _ex.items()}}
