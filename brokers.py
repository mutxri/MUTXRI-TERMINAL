"""brokers.py - CONNECT YOUR BROKER: the directory, the adapters, the requests.

WHAT A READER SEES
  The BROKER tab in TRADE lists every licensed broker on the NSE, NGX, JSE and
  EGX (brokers_directory.json, built by build_broker_directory.py from each
  exchange's own register) plus global brokers. Each firm is in one of two
  states, and only one of them is decided by code:

    live     an adapter for this broker is installed AND configured on this
             server. CONNECT opens the broker's own sign-in in a window over the
             terminal; the reader never leaves the terminal and MUTXRI never sees
             the broker password. Orders then route from the TRADE ticket.
    pending  no integration yet. The reader can REQUEST it; the count of
             distinct readers who asked is shown, and it is what a partnership
             conversation with that broker opens with.

  Nothing is ever shown as live because it is listed. A broker becomes live only
  when a signed agreement gives this server API credentials for it.

ADDING A BROKER
  Subclass Adapter, implement the five calls against that broker's API, and add
  it to ADAPTERS keyed by the directory id ("NSE-B17", "GLOBAL-IBKR"). Its
  configured() must return False until its credentials are in the environment,
  so a half-installed adapter stays 'pending' rather than offering a CONNECT
  that fails.

TOKENS
  A broker's access token is a key to someone's money. It is never sent to the
  browser and never written in clear: link records hold it encrypted with
  BROKER_VAULT_KEY (Fernet). With no vault key the server refuses to store a
  link at all, so no adapter can go live on a server that cannot protect it.
"""
import io, json, os, secrets, threading, time

_HERE = os.path.dirname(os.path.abspath(__file__))
DIRECTORY_PATH = os.path.join(_HERE, "brokers_directory.json")
_REQ_JSON = os.path.join(_HERE, "broker_requests.json")

_db = None
_use_mongo = False
_lock = threading.Lock()
_dir_cache = {"mtime": 0, "doc": None}
_pending_states = {}   # state -> {email, broker_id, exp}


def init(db, ok):
    global _db, _use_mongo
    _db = db
    _use_mongo = bool(ok and db is not None)


# ---------------------------------------------------------------- directory
def directory():
    try:
        mt = os.path.getmtime(DIRECTORY_PATH)
    except OSError:
        return {"built": None, "exchanges": {}}
    with _lock:
        if _dir_cache["doc"] is None or mt != _dir_cache["mtime"]:
            with io.open(DIRECTORY_PATH, encoding="utf-8") as f:
                _dir_cache["doc"] = json.load(f)
            _dir_cache["mtime"] = mt
        return _dir_cache["doc"]


def find(broker_id):
    for ex, v in (directory().get("exchanges") or {}).items():
        for b in v.get("brokers") or []:
            if b.get("id") == broker_id:
                return ex, b
    return None, None


# ---------------------------------------------------------------- adapters
class Adapter(object):
    """One broker's API. Every method takes the decrypted link record."""
    name = ""

    def configured(self):
        return False

    def auth_url(self, state, callback_url):
        raise NotImplementedError

    def exchange_code(self, code, callback_url):
        """-> dict to store (access/refresh tokens, account ids, expiry)."""
        raise NotImplementedError

    def account(self, link):
        """-> {cash, currency, positions:[{sym, qty, avg, mark}]}"""
        raise NotImplementedError

    def orders(self, link):
        raise NotImplementedError

    def place(self, link, order):
        """order: {ex, sym, side, qty, type, limit, stop, tif} -> {ok, id, status}"""
        raise NotImplementedError

    def cancel(self, link, order_id):
        raise NotImplementedError


# directory id -> Adapter instance. Empty until a broker signs and issues API
# credentials; see ADDING A BROKER above.
ADAPTERS = {}


def _vault():
    key = os.environ.get("BROKER_VAULT_KEY", "").strip()
    if not key:
        return None
    try:
        from cryptography.fernet import Fernet
        return Fernet(key.encode())
    except Exception:
        return None


def is_live(broker_id):
    a = ADAPTERS.get(broker_id)
    return bool(a and a.configured() and _vault() is not None)


# ---------------------------------------------------------------- requests
def _req_all():
    if _use_mongo:
        out = {}
        for r in _db["broker_requests"].find({}, {"_id": 0, "broker_id": 1, "email": 1}):
            out.setdefault(r["broker_id"], set()).add(r["email"])
        return out
    try:
        with io.open(_REQ_JSON, encoding="utf-8") as f:
            raw = json.load(f)
        return {k: set(v) for k, v in raw.items()}
    except Exception:
        return {}


def _req_add(broker_id, email):
    if _use_mongo:
        _db["broker_requests"].update_one({"broker_id": broker_id, "email": email},
                                          {"$setOnInsert": {"ts": time.time()}}, upsert=True)
        return
    with _lock:
        cur = _req_all()
        cur.setdefault(broker_id, set()).add(email)
        with io.open(_REQ_JSON, "w", encoding="utf-8") as f:
            json.dump({k: sorted(v) for k, v in cur.items()}, f)


# ---------------------------------------------------------------- links
def _links_of(email):
    if _use_mongo:
        return list(_db["broker_links"].find({"email": email}, {"_id": 0, "secret": 0}))
    return []   # links need the database and the vault; a local run has neither


# ---------------------------------------------------------------- API
def list_for(ex, email=""):
    """The BROKER tab's list for one exchange (or GLOBAL)."""
    d = directory()
    v = (d.get("exchanges") or {}).get(ex)
    if not v:
        return {"ok": False, "error": "unknown exchange", "exchanges": sorted((d.get("exchanges") or {}).keys())}
    reqs = _req_all()
    rows = []
    for b in v.get("brokers") or []:
        who = reqs.get(b["id"], set())
        rows.append({"id": b["id"], "code": b.get("code", ""), "name": b["name"],
                     "web": b.get("web", ""), "status": b.get("status", "active"),
                     "connect": "live" if is_live(b["id"]) else "pending",
                     "requests": len(who), "requested": bool(email and email in who)})
    return {"ok": True, "ex": ex, "label": v.get("label"), "regulator": v.get("regulator"),
            "kind": v.get("kind"), "source": v.get("source"), "as_of": v.get("as_of"),
            "live": sum(1 for r in rows if r["connect"] == "live"), "brokers": rows}


def request_broker(email, broker_id):
    ex, b = find(broker_id)
    if not b:
        return {"ok": False, "error": "unknown broker"}
    _req_add(broker_id, email)
    return {"ok": True, "id": broker_id, "requests": len(_req_all().get(broker_id, set()))}


def connect_start(email, broker_id, callback_url):
    ex, b = find(broker_id)
    if not b:
        return {"ok": False, "error": "unknown broker"}
    if not is_live(broker_id):
        return {"ok": False, "pending": True,
                "error": "%s is not connected to MUTXRI yet. Request it and we will tell you when it is."
                         % b["name"]}
    state = secrets.token_urlsafe(24)
    _pending_states[state] = {"email": email, "broker_id": broker_id, "exp": time.time() + 600}
    return {"ok": True, "url": ADAPTERS[broker_id].auth_url(state, callback_url)}


def connect_finish(state, code, callback_url):
    st = _pending_states.pop(state or "", None)
    if not st or st["exp"] < time.time():
        return {"ok": False, "error": "this sign-in has expired, start again from the terminal"}
    v = _vault()
    if v is None or not is_live(st["broker_id"]):
        return {"ok": False, "error": "this broker is not available"}
    rec = ADAPTERS[st["broker_id"]].exchange_code(code, callback_url)
    _db["broker_links"].update_one(
        {"email": st["email"], "broker_id": st["broker_id"]},
        {"$set": {"secret": v.encrypt(json.dumps(rec).encode()).decode(), "ts": time.time()}},
        upsert=True)
    return {"ok": True, "broker_id": st["broker_id"]}


def _link(email, broker_id):
    v = _vault()
    if not (_use_mongo and v and is_live(broker_id)):
        return None
    r = _db["broker_links"].find_one({"email": email, "broker_id": broker_id})
    if not r:
        return None
    return json.loads(v.decrypt(r["secret"].encode()).decode())


def links(email):
    out = []
    for r in _links_of(email):
        ex, b = find(r.get("broker_id"))
        if b:
            out.append({"id": b["id"], "ex": ex, "name": b["name"], "live": is_live(b["id"])})
    return {"ok": True, "links": out}


def account(email, broker_id):
    lk = _link(email, broker_id)
    if not lk:
        return {"ok": False, "error": "not connected"}
    return dict(ADAPTERS[broker_id].account(lk), ok=True)


def place(email, broker_id, order):
    lk = _link(email, broker_id)
    if not lk:
        return {"ok": False, "error": "this broker is not connected"}
    return ADAPTERS[broker_id].place(lk, order)


def disconnect(email, broker_id):
    if _use_mongo:
        _db["broker_links"].delete_one({"email": email, "broker_id": broker_id})
    return {"ok": True}


def admin_requests():
    """Who has asked for which broker, most-wanted first.

    The CALLER checks that this is the owner. This module holds no session of
    its own, so it is handed that decision rather than trusting a flag from a
    page. The addresses are included because the only use for this list is
    telling those people when their broker goes live.
    """
    d = directory()
    label = {}
    for ex, v in (d.get("exchanges") or {}).items():
        for b in (v.get("brokers") or []):
            label[b["id"]] = {"name": b.get("name", b["id"]), "ex": ex,
                              "code": b.get("code", "")}
    reqs = _req_all()
    rows = []
    for bid, who in reqs.items():
        meta = label.get(bid) or {"name": bid, "ex": "", "code": ""}
        rows.append({"id": bid, "name": meta["name"], "ex": meta["ex"],
                     "code": meta["code"],
                     "connect": "live" if is_live(bid) else "pending",
                     "requests": len(who), "accounts": sorted(who)})
    rows.sort(key=lambda r: -r["requests"])
    distinct = len(set().union(*reqs.values())) if reqs else 0
    return {"ok": True, "brokers": rows,
            "total_requests": sum(r["requests"] for r in rows),
            "distinct_people": distinct}
