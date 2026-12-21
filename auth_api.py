#!/usr/bin/env python3
"""auth_api.py - email accounts for the terminal.
Signup/login/logout with pbkdf2-hashed passwords (stdlib only) and
token sessions. Users stored in MongoDB 'users' collection when available,
else a local users.json file. NEVER stores plaintext passwords."""
import base64, hashlib, hmac, json, os, re, secrets, time, urllib.parse, urllib.request

_DB = None          # set by afri_server (Mongo db) if available
_USE_MONGO = False
_JSON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "users.json")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# ---- WHO IS ALLOWED TO CREATE AN ACCOUNT -------------------------------------
# A signup form is the cheapest place to manufacture addresses: a script can post
# test@example.com or a dotted variant of a real Gmail address and the database
# fills with accounts nobody can sign into. The classifier lives in
# cleanup_fakes.py so the same definition is used to purge the old rows and to
# refuse new ones - one rule, not two that drift.
try:
    from cleanup_fakes import classify as _classify_fake, gmail_key as _gmail_key
except Exception:                                     # pragma: no cover
    def _classify_fake(email, name=""):
        return False, ""
    def _gmail_key(local, dom):
        return None


# FREE CONSUMER MAILBOXES vs A COMPANY DOMAIN.
# The anti-bot rules below are written for the addresses a script types, and a
# script types them at a free provider. A company domain is a different kind of
# address: somebody had to own the domain and run a mail server on it before the
# mailbox could exist, which is most of the proof the fake guard is reaching for.
# This list is only used to tell the two apart, never to refuse anything: an
# address at a provider that is not listed is treated as a company address.
_FREE_MAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.co.in",
    "yahoo.fr", "yahoo.de", "yahoo.ca", "yahoo.com.au", "ymail.com", "rocketmail.com",
    "outlook.com", "outlook.co.uk", "hotmail.com", "hotmail.co.uk", "hotmail.fr",
    "live.com", "live.co.uk", "msn.com", "passport.com",
    "icloud.com", "me.com", "mac.com",
    "aol.com", "aim.com",
    "proton.me", "protonmail.com", "protonmail.ch", "pm.me",
    "zoho.com", "zohomail.com", "yandex.com", "yandex.ru", "ya.ru",
    "gmx.com", "gmx.de", "gmx.net", "web.de", "t-online.de", "freenet.de",
    "mail.ru", "inbox.ru", "list.ru", "bk.ru",
    "tutanota.com", "tuta.io", "fastmail.com", "hushmail.com",
    "rediffmail.com", "qq.com", "foxmail.com", "163.com", "126.com",
    "sina.com", "naver.com", "daum.net", "hanmail.net",
    "orange.fr", "wanadoo.fr", "free.fr", "laposte.net", "sfr.fr",
    "libero.it", "virgilio.it", "alice.it", "tiscali.it",
    "terra.com.br", "uol.com.br", "bol.com.br",
}


def _is_company_domain(dom):
    """True when dom is not one of the free consumer mail providers above."""
    dom = (dom or "").lower().strip().strip(".")
    if not dom or "." not in dom:
        return False
    return dom not in _FREE_MAIL_DOMAINS


def _mailbox_key(email):
    """The one mailbox an address reaches, so variants cannot become accounts.

    Two rules, and only two, because each has to be true of the receiving server:
      * "+tag" subaddressing (RFC 5233) is delivered to the address before the
        plus, at every provider that implements it, and no provider treats it as
        a separate mailbox. So the tag is dropped everywhere - including on a
        company domain, which is what stopped alice+1@acme.com, alice+2@acme.com
        and so on from each becoming an account.
      * Dots are ignored by Google alone. On a company domain a.smith@ and
        asmith@ are genuinely two different people, so dots are kept there. That
        distinction is the whole reason this is not one rule.
    """
    addr = (email or "").lower().strip()
    if "@" not in addr:
        return addr
    local, _, dom = addr.rpartition("@")
    # A TRAILING DOT IS THE SAME HOST. "gmail.com." is the fully qualified form
    # of "gmail.com": DNS and every mail server resolve the two to one place and
    # deliver to one inbox. It is a different STRING though, so it used to make
    # a different key, and the one-mailbox-one-account rule this function exists
    # to enforce could be walked straight past by typing one extra dot. The
    # Gmail branch below was skipped along with it, so alice.b@gmail.com. kept
    # its dots and every dotted spelling became an account of its own. _EMAIL_RE
    # accepts the form (its last group allows dots), so it arrived here from the
    # signup form, and the verification mail reached the real inbox, so the
    # account could be confirmed. _is_company_domain already normalised this
    # way; the two disagreeing was the whole defect.
    dom = dom.strip().strip(".")
    base = local.split("+", 1)[0]
    if dom in ("gmail.com", "googlemail.com"):
        return "gmail:" + base.replace(".", "")
    return dom + ":" + (base or local)


# AN ADDRESS AT A COMPANY IS NOT A FIXTURE.
# cleanup_fakes.classify refuses a list of test-shaped local parts on ANY domain,
# and that list holds entries a real company mailbox genuinely uses: a single
# initial (a@, t@) is how a small firm addresses its first employee, and abc@ or
# xyz@ turn up as department boxes. Refusing those cost the product real
# corporate signups. The rule is relaxed for a company domain, and ONLY for the
# genuinely ambiguous local parts - a short alphanumeric one, or 'demo'/'sample'.
# Everything that is a fixture whatever the domain (test, bot, fake, dummy,
# noreply, null ...) is still refused, and every domain rule - example.com, the
# disposable-inbox services - is untouched.
_COMPANY_OK_LOCALS = {"demo", "sample"}


def _signup_refusal(email, name=""):
    """(refuse, why) for a signup. Honours the shared classifier, with the
    company-domain relaxation described above. Never raises."""
    try:
        fake, why = _classify_fake(email, name or "")
    except Exception:
        return False, ""
    if not fake:
        return False, ""
    addr = (email or "").lower().strip()
    local, _, dom = addr.rpartition("@")
    if not _is_company_domain(dom):
        return True, why
    # Only a local-part refusal is softened; a bad domain, a fixture name or a
    # malformed address still stands.
    if not (str(why).startswith("local part ") or why == "test-shaped local part"):
        return True, why
    base = local.split("+", 1)[0]
    if base in _COMPANY_OK_LOCALS:
        return False, ""
    if len(base) <= 3 and base.isalnum():
        return False, ""
    return True, why


_PROVIDER_LABELS = {"google": "Google", "microsoft": "Microsoft"}


def _provider_label(provider):
    """The provider's name as a person spells it, for a message they will read."""
    p = str(provider or "").lower().strip()
    return _PROVIDER_LABELS.get(p, p.title() or "your provider")


def _mail_configured():
    return bool(os.environ.get("MAIL_PASS", "").strip())


def _new_code():
    """A six-digit confirmation code from the system CSPRNG.

    This used to come from random.randint, which is a Mersenne Twister seeded
    from the clock: the codes it produces are predictable from each other, so a
    caller who sees one code can narrow the next. secrets is the right source
    for anything that stands in for proof of identity."""
    return "%06d" % secrets.randbelow(1000000)


# HOW LONG A CODE LIVES, AND HOW OFTEN IT MAY BE GUESSED.
# Six digits is a million-wide space, which a script walks in minutes if nothing
# stops it. So a code dies after VERIFY_TTL_SECONDS, a wrong guess is counted,
# and VERIFY_MAX_TRIES wrong guesses void the code entirely - the address then
# needs a fresh one, which only the real mailbox receives. A resend is refused
# inside VERIFY_RESEND_SECONDS so the send path cannot be used to mail-bomb an
# address either.
VERIFY_TTL_SECONDS = int(os.environ.get("VERIFY_TTL_SECONDS", "86400") or 86400)
VERIFY_MAX_TRIES = 8
VERIFY_RESEND_SECONDS = 60


def _code_hash(code, salt):
    return hashlib.sha256((salt + ":" + str(code)).encode()).hexdigest()


def _attach_verify_code(record):
    """Put a fresh code on an account record and return the plaintext to mail.

    The code is stored as a salted hash, never in the clear. A confirmation code
    is a credential for the length of its life: anything with read access to the
    user table could previously verify any pending account by reading the column
    it was waiting on."""
    code = _new_code()
    salt = secrets.token_hex(8)
    now = time.time()
    record["verified"] = False
    record["verify_salt"] = salt
    record["verify_hash"] = _code_hash(code, salt)
    record["verify_sent"] = now
    record["verify_expires"] = now + VERIFY_TTL_SECONDS
    record["verify_tries"] = 0
    # Never keep the plaintext alongside the hash, and clear any plaintext an
    # older record is still carrying.
    record["verify_code"] = None
    return code


def _verify_pending(u):
    """True when this account still has to prove it owns its mailbox.

    Reads both shapes: the hashed code written from now on, and the plaintext
    `verify_code` on an account created before this change, so nobody who signed
    up yesterday is either locked out or waved through."""
    if not isinstance(u, dict):
        return False
    if u.get("verified"):
        return False
    return bool(u.get("verify_hash") or u.get("verify_code"))


_SESSIONS = {}  # in-process cache only: token -> {email, exp}
_SESSIONS_JSON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sessions.json")


# Sessions have to outlive the process. They used to live only in the dict
# above, so every Render restart or idle spin-down silently invalidated every
# token: people came back with a valid mt_token in localStorage, /api/auth/me
# answered "session expired", and they were bounced to the login form.
def _sessions_load():
    try:
        with open(_SESSIONS_JSON, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _sessions_save(d):
    try:
        with open(_SESSIONS_JSON, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:
        pass


def _session_put(token, rec):
    _SESSIONS[token] = rec
    try:
        if _USE_MONGO:
            doc = {"email": rec["email"], "exp": rec["exp"],
                   "seen": rec.get("seen", 0)}
            # ONLY WRITE THE OPEN SET WHEN THIS RECORD ACTUALLY CARRIES ONE.
            # This used to replace_one the whole document, which meant any save
            # from a record without an open set wrote one back as empty. On a
            # single process that never showed; Render runs several workers, and
            # the check-in that refreshes `seen` once a minute is served by
            # whichever worker takes the request. If that worker's cached record
            # predated the open set, the replace wiped it, so the live panel
            # count emptied itself roughly every minute no matter how many
            # panels were on screen (owner, 2026-12-16: seven open, none shown).
            # A targeted $set leaves fields this caller knows nothing about
            # exactly as they are.
            if "open" in rec:
                doc["open"] = rec.get("open") or []
                doc["open_ts"] = rec.get("open_ts", 0)
            _DB["sessions"].update_one({"_id": token}, {"$set": doc}, upsert=True)
        else:
            d = _sessions_load()
            # Same rule as the database branch above: a save that carries no
            # open set must not erase the one already on file.
            prev = d.get(token) or {}
            merged = dict(rec)
            if "open" not in rec and "open" in prev:
                merged["open"] = prev["open"]
                merged["open_ts"] = prev.get("open_ts", 0)
            d[token] = merged
            _sessions_save(d)
    except Exception as e:
        # NOT A HARMLESS FALLBACK. The old comment here read "the in-process cache
        # still serves this instance", which is only a comfort on one instance -
        # and the note above says plainly that Render runs several workers. A
        # session that fails to reach the store lives in ONE worker's memory, so
        # the very next request, served by any other worker, finds nothing and is
        # told the sign-in is not accepted. Silently. That is indistinguishable
        # from a refused session from the outside, and it is why this was so hard
        # to see. It stays non-fatal, because a working instance is better than
        # none, but it is never silent again.
        print("[auth] SESSION WRITE FAILED - this session will not survive a "
              "restart and will not be seen by other workers: %s"
              % str(e)[:200], flush=True)
        _SESSION_WRITE_OK[0] = False
        return False
    _SESSION_WRITE_OK[0] = True
    return True


# Whether the last attempt to persist a session reached the store. Read by the
# health endpoint, so "sessions are not being saved" is visible from outside
# instead of only in a log nobody is watching.
_SESSION_WRITE_OK = [True]


def sessions_persisting():
    return bool(_SESSION_WRITE_OK[0])


# "THE STORE SAID NO" AND "THE STORE DID NOT ANSWER" ARE NOT THE SAME ANSWER.
# _session_get used to return None for both, and _live() answers None by DELETING
# the session. So one transient database error - a reconnect, a cold start, a
# worker whose client was briefly unavailable - permanently destroyed a valid
# session, the owner's included. From the outside that looks like signing in,
# working for a while, then being told the sign-in is not accepted, with nothing
# to show that anything went wrong at the database at all. A session is now only
# deleted when the store positively reports that it is not there.
_STORE_DOWN = object()


def _session_get(token):
    if not token:
        return None
    s = _SESSIONS.get(token)
    if s:
        return s
    try:
        if _USE_MONGO:
            r = _DB["sessions"].find_one({"_id": token})
            if r:
                rec = {"email": r.get("email"), "exp": r.get("exp", 0), "seen": r.get("seen", 0),
                       "open": r.get("open") or [], "open_ts": r.get("open_ts", 0)}
                _SESSIONS[token] = rec
                return rec
        else:
            r = _sessions_load().get(token)
            if r:
                _SESSIONS[token] = r
                return r
    except Exception as e:
        print("[auth] session store unreachable, keeping the session: %s"
              % str(e)[:160], flush=True)
        return _STORE_DOWN
    return None


def _session_del(token):
    _SESSIONS.pop(token or "", None)
    try:
        if _USE_MONGO:
            _DB["sessions"].delete_one({"_id": token})
        else:
            d = _sessions_load(); d.pop(token, None); _sessions_save(d)
    except Exception:
        pass
# owner account: full lifetime access (token never expires)
_OWNER = (os.environ.get("OWNER_EMAIL", "") or "jimmymuturi99@gmail.com").lower().strip()

def _is_owner(email):
    return bool(_OWNER) and (email or "").lower().strip() == _OWNER

# Everyone but the owner is signed out once they leave the site. Every open page
# checks in (POST /api/auth/me) about once a minute; a session that has gone
# SESSION_IDLE_SECONDS without a check-in is over, so the next visit asks them to
# log in again. Reloads, moving between pages and a tab left in the background
# all sit inside the window. The owner keeps a lifetime session, never idled out.
IDLE_SECONDS = int(os.environ.get("SESSION_IDLE_SECONDS", "600") or 600)
_TOUCH_EVERY = 60   # write a check-in to the store at most once a minute


def _issue_token(email):
    token = secrets.token_hex(32)
    now = time.time()
    exp = now + (3650 * 86400 if _is_owner(email) else 30 * 86400)  # owner: ~10y
    ok = _session_put(token, {"email": email, "exp": exp, "seen": now})
    # A TOKEN THAT WAS NEVER SAVED IS WORSE THAN NO TOKEN. Handing one back lets
    # the reader believe they are signed in, while any request served by another
    # worker - or by this one after the next restart - refuses them. Saying so at
    # the door is the honest failure, and it names the real fault instead of
    # making a database problem look like a rejected password.
    if ok is False:
        return None
    return token


def _live(token):
    """The session behind token while it is still valid, recording the check-in.

    Returns None, and deletes the session, once it has expired or - for anyone
    but the owner - once it has gone IDLE_SECONDS without a check-in. Sessions
    issued before idle expiry existed carry no 'seen', so deploying this does not
    sign everyone out at once: their next check-in starts the window."""
    s = _session_get(token)
    now = time.time()
    # The store could not be reached. This session is not known to be bad, so it is
    # neither honoured nor destroyed. The sentinel is passed up rather than turned
    # into a plain None, because the caller has to be able to tell a refusal from
    # an outage: the page now DELETES the stored token when it is told the session
    # is not accepted, so answering "not accepted" during a database hiccup would
    # sign every reader out at once.
    if s is _STORE_DOWN:
        return _STORE_DOWN
    if not s or s.get("exp", 0) < now:
        _session_del(token)
        return None
    owner = _is_owner(s.get("email"))
    seen = s.get("seen") or 0
    if not owner:
        if seen and now - seen > IDLE_SECONDS:
            _session_del(token)
            return None
    # The check-in is recorded for the owner too. It is what "online now" counts,
    # and before this the owner's session never recorded one, so the owner was
    # the one account that could never appear in their own dashboard. The owner
    # is still never idled out above; only the timestamp is kept.
    if now - seen >= _TOUCH_EVERY:
        s["seen"] = now
        _session_put(token, s)
    return s



_USERS_INDEX_READY = False


def _ensure_users_index():
    """One account document per email, when Mongo is the store.

    Nothing enforced that. Two documents could share an email (a record carried
    over from the old users.json file sitting beside one created straight in
    Mongo, or two racing signups), and find_one then returns whichever the
    server reaches first - so a username written to one document reads back as
    the original from the other. A unique index makes the account the address
    names single and every read deterministic. Best effort: a pre-existing
    duplicate must not stop the service from starting, so a failure is logged,
    never raised, and a record is never deleted to force the index.
    """
    global _USERS_INDEX_READY
    if _USERS_INDEX_READY or not _USE_MONGO:
        return
    try:
        _DB["users"].create_index("email", unique=True, name="uniq_email")
        _USERS_INDEX_READY = True
    except Exception as e:
        print("[auth] users.email unique index NOT created (duplicate rows?): "
              "%s" % str(e)[:140], flush=True)


def _migrate_json_into_mongo():
    """Carry any users.json accounts into Mongo once, without clobbering.

    A record already in Mongo wins; a JSON-only account (one created while the
    store was the local file) is inserted so it is not orphaned when the file
    is discarded. Nothing is ever overwritten or deleted, so a username already
    stored cannot be lost to a stale file.
    """
    if not _USE_MONGO:
        return
    try:
        data = _load_json()
    except Exception:
        return
    if not isinstance(data, dict) or not data:
        return
    moved = 0
    for email, rec in data.items():
        if not isinstance(rec, dict):
            continue
        try:
            rec = dict(rec)
            rec.pop("_id", None)
            rec["email"] = (rec.get("email") or email or "").lower().strip()
            if not rec["email"]:
                continue
            if _DB["users"].find_one({"email": rec["email"]}, {"_id": 1}) is None:
                _DB["users"].insert_one(rec)
                moved += 1
        except Exception:
            continue
    if moved:
        print("[auth] carried %d user record(s) from users.json into Mongo"
              % moved, flush=True)


def _init(db, mongo_ok):
    global _DB, _USE_MONGO
    _DB = db
    _USE_MONGO = bool(mongo_ok and db is not None)
    if _USE_MONGO:
        _ensure_users_index()
        _migrate_json_into_mongo()

def _load_json():
    try:
        with open(_JSON_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def _save_json(data):
    with open(_JSON_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)

def _find_user(email):
    email = email.lower().strip()
    if _USE_MONGO:
        # Newest document wins, deterministically. With a unique index there is
        # exactly one; before it exists this stops a stale duplicate from being
        # served one request and the live record the next.
        u = _DB["users"].find_one({"email": email}, sort=[("created", -1), ("_id", -1)])
        return dict(u) if u else None
    return _load_json().get(email)

def _all_users():
    """Every account, whichever store is live. Used by the duplicate-mailbox check
    and by the fake purge, so neither can quietly see an empty list."""
    try:
        if _USE_MONGO:
            return [dict(u) for u in _DB["users"].find({})]
        return [dict(v) for v in (_load_json() or {}).values() if isinstance(v, dict)]
    except Exception:
        return []


def _find_user_by_mailbox(email):
    """The account that owns the MAILBOX this address reaches, if any.

    _find_user matches the stored string exactly. An OAuth provider can hand
    back a form of the address that differs from the one typed at signup (a
    "+tag", or dots in a Gmail address), and matching only the string would then
    create a second account for a person who already has one. Falls back to
    None, and never raises."""
    key = _mailbox_key(email)
    if not key or "@" not in (email or ""):
        return None
    try:
        for u in _all_users():
            if _mailbox_key(u.get("email")) == key:
                return dict(u)
    except Exception:
        pass
    return None


def _update_user(email, patch):
    """Apply a partial change to one account, on either store."""
    email = (email or "").lower().strip()
    if _USE_MONGO:
        _DB["users"].update_one({"email": email}, {"$set": dict(patch)})
        return True
    data = _load_json()
    rec = data.get(email)
    if not rec:
        return False
    rec.update(patch)
    data[email] = rec
    _save_json(data)
    return True


def _save_user(record):
    if _USE_MONGO:
        rec = dict(record)
        rec.pop("_id", None)   # Mongo keeps the existing _id; a stray one is a mismatch
        # Same sort as _find_user, so the write lands on the exact document the
        # read returns even in the pre-index window.
        _DB["users"].find_one_and_replace(
            {"email": rec["email"]}, rec, sort=[("created", -1), ("_id", -1)], upsert=True)
    else:
        data = _load_json()
        data[record["email"]] = record
        _save_json(data)


# ---------------------------------------------------------------------------
# Sign-in record.
# The account list only proves an account EXISTS. The owner asked for the email
# of everyone who actually signs in, so every signup, password sign-in and
# Google sign-in writes one row to the `signins` collection (a local file when
# Mongo is not connected, same fallback the users table uses). Recording never
# blocks a sign-in: any failure here is swallowed.
# ---------------------------------------------------------------------------
_SIGNINS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "signins.json")
SIGNIN_KEEP = 5000


def _record_signin(email, name="", provider="password", kind="signin", ip="", user_agent=""):
    email = (email or "").lower().strip()
    if not email:
        return
    row = {
        "email": email,
        "name": (name or "")[:80],
        "provider": (provider or "password")[:20],
        "kind": (kind or "signin")[:12],     # signup | signin | oauth
        "ts": time.time(),
        "ip": (ip or "")[:64],
        "ua": (user_agent or "")[:180],
    }
    try:
        if _USE_MONGO:
            _DB["signins"].insert_one(dict(row))
            _DB["users"].update_one({"email": email},
                                    {"$set": {"last_signin": row["ts"],
                                              "last_provider": row["provider"],
                                              "signins": (_find_user(email) or {}).get("signins", 0) + 1}})
        else:
            data = []
            if os.path.exists(_SIGNINS_PATH):
                with open(_SIGNINS_PATH, encoding="utf-8") as f:
                    data = json.load(f)
            data.append(row)
            with open(_SIGNINS_PATH, "w", encoding="utf-8") as f:
                json.dump(data[-SIGNIN_KEEP:], f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def recent_signins(limit=300):
    """Every recorded sign-in, newest first. Never raises."""
    # The ceiling is what the store keeps. It used to be 2000 while the file
    # holds SIGNIN_KEEP, so a caller asking for everything got a little over a
    # third of it back and had no way to tell.
    try:
        limit = max(1, min(int(limit or 300), SIGNIN_KEEP))
    except Exception:
        limit = 300
    try:
        if _USE_MONGO:
            rows = list(_DB["signins"].find({}, {"_id": 0}).sort("ts", -1).limit(limit))
            return rows
        with open(_SIGNINS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return list(reversed(data[-limit:]))
    except Exception:
        return []


_PANELS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel_events.json")
PANEL_KEEP = 20000


def record_panel(token, panel, ex="", sym=""):
    """One panel open, against the account that opened it.

    Stores the account, not the security: what a named person is looking at,
    kept per holder, is the order-flow problem in another costume. The ticker
    is deliberately NOT written here; the rollup below reports panels only.
    """
    s = _session_get(token or "")
    if not s or (s.get("exp") or 0) < time.time():
        return {"ok": False}
    panel = re.sub(r"[^a-z0-9_]+", "", (panel or "").lower())[:40]
    if not panel:
        return {"ok": False}
    row = {"email": (s.get("email") or "").lower(), "panel": panel,
           "ex": re.sub(r"[^A-Z]+", "", (ex or "").upper())[:6], "ts": time.time()}
    try:
        if _USE_MONGO:
            _DB["panel_events"].insert_one(dict(row))
        else:
            data = []
            if os.path.exists(_PANELS_PATH):
                with open(_PANELS_PATH, encoding="utf-8") as f:
                    data = json.load(f)
            data.append(row)
            with open(_PANELS_PATH, "w", encoding="utf-8") as f:
                json.dump(data[-PANEL_KEEP:], f, ensure_ascii=False)
    except Exception:
        pass
    return {"ok": True}


def admin_panels(key="", token="", days=30):
    """Owner-only: which panels get used, and by how many distinct accounts."""
    if not _admin_ok(key, token):
        return {"ok": False, "error": "Unauthorized"}
    try:
        days = max(1, min(int(days or 30), 365))
    except Exception:
        days = 30
    since = time.time() - days * 86400
    rows = []
    try:
        if _USE_MONGO:
            rows = list(_DB["panel_events"].find({"ts": {"$gte": since}},
                                                 {"_id": 0, "panel": 1, "email": 1, "ex": 1}))
        else:
            with open(_PANELS_PATH, encoding="utf-8") as f:
                rows = [r for r in json.load(f) if (r.get("ts") or 0) >= since]
    except Exception:
        rows = []
    opens, people, by_ex = {}, {}, {}
    for r in rows:
        p = r.get("panel") or ""
        if not p:
            continue
        opens[p] = opens.get(p, 0) + 1
        people.setdefault(p, set()).add((r.get("email") or "").lower())
        e = r.get("ex") or ""
        if e:
            by_ex[e] = by_ex.get(e, 0) + 1
    out = [{"panel": p, "opens": opens[p], "accounts": len(people[p])}
           for p in opens]
    out.sort(key=lambda r: (-r["accounts"], -r["opens"]))
    return {"ok": True, "days": days, "events": len(rows),
            "panels": out, "by_exchange": dict(sorted(by_ex.items(),
                                                      key=lambda kv: -kv[1]))}


def _live_sessions():
    """Every unexpired session, as {email, seen, exp}. Never raises.

    Reads the store rather than the in-process cache: the cache only holds what
    this worker has served, so on more than one worker it would undercount.
    """
    now = time.time()
    rows = []
    try:
        if _USE_MONGO:
            for r in _DB["sessions"].find({}, {"_id": 0, "email": 1, "exp": 1, "seen": 1,
                                             "open": 1, "open_ts": 1}):
                if (r.get("exp") or 0) > now:
                    rows.append({"email": (r.get("email") or "").lower(),
                                 "seen": r.get("seen") or 0, "exp": r.get("exp") or 0,
                                 "open": r.get("open") or [],
                                 "open_ts": r.get("open_ts") or 0})
        else:
            for _t, r in (_sessions_load() or {}).items():
                if (r.get("exp") or 0) > now:
                    rows.append({"email": (r.get("email") or "").lower(),
                                 "seen": r.get("seen") or 0, "exp": r.get("exp") or 0,
                                 "open": r.get("open") or [],
                                 "open_ts": r.get("open_ts") or 0})
    except Exception:
        pass
    return rows


def admin_people(key="", token="", days=30, limit=300):
    """Owner-only: each account, when it was last seen, and what it opens.

    This is the research view. It answers "which parts of the terminal does a
    real reader actually use", which is the question behind what to teach, and
    the aggregate table cannot answer it: twenty opens of FINANCIALS is one
    person living in it or twenty people glancing once, and those call for
    opposite tutorials.

    It reports PANELS against an account, and still never a security. Which
    company a named person is researching is the order-flow problem whatever
    the intention, so that column does not exist to be leaked, subpoenaed or
    regretted. Panel names are not sensitive in that way.
    """
    if not _admin_ok(key, token):
        return {"ok": False, "error": "Unauthorized"}
    try:
        days = max(1, min(int(days or 30), 365))
    except Exception:
        days = 30
    try:
        limit = max(1, min(int(limit or 300), 2000))
    except Exception:
        limit = 300
    now = time.time()
    since = now - days * 86400

    # live sessions first, so "online" is the same signal the pulse card uses
    # WHAT EACH ACCOUNT HAS ON SCREEN RIGHT NOW, alongside what they have ever
    # opened. The per-person row could only ever show a 30 day running total,
    # so asking it "what has this person got up" gave an answer to a different
    # question and read as wrong (owner, 2026-12-17: "this numbers are not
    # accurate according to the number of panels opened"). A total of opens and
    # a set of open windows are both useful and are not the same number, so the
    # row now carries both and says which is which.
    #
    # Only sessions inside the idle window count, the same test "online" uses,
    # so a browser that vanished without closing anything stops contributing.
    seen_now, online, live_open = {}, set(), {}
    for s in _live_sessions():
        e = s.get("email") or ""
        if not e:
            continue
        if s.get("seen", 0) > seen_now.get(e, 0):
            seen_now[e] = s.get("seen", 0)
        if s.get("seen") and (now - s["seen"]) <= IDLE_SECONDS:
            online.add(e)
            # one account can have the terminal open twice; the union is what
            # "they have this up" means, so the same panel in two windows is
            # still one panel on their screen
            bucket = live_open.setdefault(e, set())
            for p in (s.get("open") or []):
                bucket.add(p)

    ev = []
    try:
        if _USE_MONGO:
            ev = list(_DB["panel_events"].find(
                {"ts": {"$gte": since}}, {"_id": 0, "email": 1, "panel": 1, "ts": 1}))
        else:
            with open(_PANELS_PATH, encoding="utf-8") as f:
                ev = [r for r in json.load(f) if (r.get("ts") or 0) >= since]
    except Exception:
        ev = []

    per = {}
    for r in ev:
        e = (r.get("email") or "").lower()
        p = r.get("panel") or ""
        if not e or not p:
            continue
        d = per.setdefault(e, {"panels": {}, "opens": 0, "last": 0})
        d["panels"][p] = d["panels"].get(p, 0) + 1
        d["opens"] += 1
        if (r.get("ts") or 0) > d["last"]:
            d["last"] = r.get("ts") or 0

    # sign-ins give a last-seen for people who have not opened a panel since
    try:
        if _USE_MONGO:
            sig = list(_DB["signins"].find({"ts": {"$gte": since}},
                                           {"_id": 0, "email": 1, "ts": 1}))
        else:
            sig = [r for r in recent_signins(SIGNIN_KEEP)
                   if (r.get("ts") or 0) >= since]
    except Exception:
        sig = []
    sign_last, sign_count = {}, {}
    for r in sig:
        e = (r.get("email") or "").lower()
        if not e:
            continue
        sign_count[e] = sign_count.get(e, 0) + 1
        if (r.get("ts") or 0) > sign_last.get(e, 0):
            sign_last[e] = r.get("ts") or 0

    rows = []
    for e in set(list(per.keys()) + list(sign_last.keys()) + list(seen_now.keys())):
        d = per.get(e) or {"panels": {}, "opens": 0, "last": 0}
        last = max(d["last"], sign_last.get(e, 0), seen_now.get(e, 0))
        top = sorted(d["panels"].items(), key=lambda kv: -kv[1])
        rows.append({
            "email": e,
            "online": e in online,
            "last_seen": last,
            "signins": sign_count.get(e, 0),
            "opens": d["opens"],
            "panels": [{"panel": p, "opens": c} for p, c in top[:8]],
            "distinct_panels": len(d["panels"]),
            # what is on their screen at this moment, as against the running
            # total above. Sorted so the row is stable between refreshes and
            # does not reshuffle under the reader.
            "open_now": sorted(live_open.get(e) or []),
        })
    # MOST SIGN-INS FIRST. The cap below cuts the list, so the order decides
    # who survives it: sorting by recency kept whoever happened to look most
    # recently, which is not the same as who uses the terminal most.
    rows.sort(key=lambda r: (-(r["signins"] or 0), -(r["opens"] or 0),
                             -(r["last_seen"] or 0)))

    total_accounts = 0
    try:
        total_accounts = len(_all_users())
    except Exception:
        pass

    return {"ok": True, "days": days, "now": now,
            "events": len(ev), "people": rows[:limit],
            "people_total": len(rows), "accounts_total": total_accounts,
            # accounts that exist but did nothing in the window. The gap between
            # this and the total is the dormant base, which is its own signal.
            "dormant": max(0, total_accounts - len(rows))}


def record_open_set(token, panels):
    """What this session has on screen right now.

    Takes the whole set, not a change: an open-and-close pair where the close
    is lost (a crashed tab, a closed laptop, a dropped request) would otherwise
    leave a panel counted as open for as long as the session lived.
    """
    s = _session_get(token or "")
    if not s or (s.get("exp") or 0) < time.time():
        return {"ok": False}
    out, seen_p = [], set()
    for p in (panels or [])[:60]:
        p = re.sub(r"[^a-z0-9_]+", "", str(p or "").lower())[:40]
        if p and p not in seen_p:
            seen_p.add(p)
            out.append(p)
    s["open"] = out
    s["open_ts"] = time.time()
    _session_put(token, s)
    return {"ok": True, "n": len(out)}


def admin_open(key="", token=""):
    """Owner-only: which panels are on screen right now, and for how many people.

    A session counts only while its check-in is inside the idle window, the same
    test "online" uses, so a browser that vanished without closing anything stops
    counting when its session goes quiet rather than propping up a figure.
    """
    if not _admin_ok(key, token):
        return {"ok": False, "error": "Unauthorized"}
    now = time.time()
    per, people, sessions = {}, {}, 0
    for r in _live_sessions():
        if not r.get("seen") or (now - r["seen"]) > IDLE_SECONDS:
            continue
        opened = r.get("open") or []
        if not opened:
            continue
        sessions += 1
        for p in opened:
            per[p] = per.get(p, 0) + 1
            people.setdefault(p, set()).add(r.get("email") or "")
    # WHO IS IN IT, not merely how many. The set of accounts was already being
    # built here and then reduced to its length, which answers "is anyone using
    # this panel" but not "which panels is each person using right now", and the
    # second is the question the dashboard exists to answer (owner, 2026-12-17:
    # "they should show what panels a user is using in realtime"). The same
    # account can have one panel open in two windows; this is a set, so it is
    # one person either way, and `windows` beside it carries the duplication.
    # Sorted so a refresh does not reshuffle the row under the reader.
    rows = [{"panel": p, "windows": per[p], "accounts": len(people[p]),
             "who": sorted(e for e in people[p] if e)} for p in per]
    rows.sort(key=lambda r: (-r["accounts"], -r["windows"], r["panel"]))
    # WHAT THE CALLER'S OWN SESSION HAS REPORTED. An empty table is ambiguous:
    # it means either nobody has a panel open, or the browser is not reporting
    # and the figure is simply blind. Those need opposite responses, and the
    # owner cannot tell them apart by looking. The caller's own session is the
    # one case the server can speak for exactly, so it says so.
    mine = {"reporting": False, "panels": 0, "age": None}
    try:
        s = _session_get(token or "") or {}
        op = s.get("open")
        if op is not None:
            mine["reporting"] = True
            mine["panels"] = len(op)
            ts = s.get("open_ts") or 0
            mine["age"] = int(now - ts) if ts else None
    except Exception:
        pass
    return {"ok": True, "now": now, "panels": rows,
            "sessions_reporting": sessions,
            "windows_open": sum(per.values()),
            "you": mine}


def admin_pulse(key="", token=""):
    """Owner-only: who is on the terminal right now, and how many use it.

    ONLINE is a session that checked in within the idle window, which is the
    same signal that keeps a session alive, so it cannot drift from reality.
    ACTIVE over a window counts distinct accounts seen in that window, from the
    sign-in log plus live sessions, so a person who stayed logged in all week
    still counts without having to sign in again.

    Counts are of distinct email addresses and are not public: this returns
    Unauthorized to everyone but the owner (or the ADMIN_KEY holder).
    """
    if not _admin_ok(key, token):
        return {"ok": False, "error": "Unauthorized"}
    now = time.time()
    sess = _live_sessions()

    online, online_emails = 0, set()
    for s in sess:
        if s["seen"] and (now - s["seen"]) <= IDLE_SECONDS:
            online += 1
            if s["email"]:
                online_emails.add(s["email"])

    windows = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
    active = {}
    # COUNT IN THE DATABASE, NOT IN A PAGE OF ROWS. Reading the newest N
    # sign-ins and filtering them here is wrong as soon as the site is busy
    # enough to write more than N rows inside the window: the oldest get cut
    # off and the 30 day figure silently falls. A distinct query over a time
    # range has no such ceiling, and is cheaper besides.
    truncated = False
    for label, span in windows.items():
        seen_in = set(online_emails)
        got = None
        if _USE_MONGO:
            try:
                got = _DB["signins"].distinct("email", {"ts": {"$gte": now - span}})
            except Exception:
                got = None
        if got is None:
            rows = recent_signins(SIGNIN_KEEP)
            if len(rows) >= SIGNIN_KEEP:
                truncated = True
            got = [r.get("email") for r in rows
                   if (now - (r.get("ts") or 0)) <= span]
        for e in got:
            if e:
                seen_in.add((e or "").lower())
        for s in sess:
            if s["email"] and s["seen"] and (now - s["seen"]) <= span:
                seen_in.add(s["email"])
        active[label] = len(seen_in)

    total = 0
    new_7d = 0
    try:
        for u in (_all_users() or []):
            total += 1
            c = u.get("created") or 0
            if c and (now - float(c)) <= 7 * 86400:
                new_7d += 1
    except Exception:
        pass

    by_day = {}
    day_rows = []
    if _USE_MONGO:
        try:
            day_rows = list(_DB["signins"].find(
                {"ts": {"$gte": now - 30 * 86400}}, {"_id": 0, "ts": 1, "email": 1}))
        except Exception:
            day_rows = []
    if not day_rows:
        day_rows = recent_signins(SIGNIN_KEEP)
    for r in day_rows:
        if (now - (r.get("ts") or 0)) > 30 * 86400:
            continue
        try:
            d = time.strftime("%Y-%m-%d", time.gmtime(int(r.get("ts") or 0)))
        except Exception:
            continue
        by_day.setdefault(d, set()).add((r.get("email") or "").lower())

    return {"ok": True, "now": now,
            "online": online, "online_accounts": len(online_emails),
            "idle_seconds": IDLE_SECONDS,
            "active": active, "sessions_open": len(sess),
            "accounts_total": total, "accounts_new_7d": new_7d,
            # True only on the json fallback, once the kept rows no longer cover
            # the window. The dashboard says so rather than showing a low number
            # as though it were the answer.
            "truncated": truncated,
            "signins_by_day": {k: len(v) for k, v in sorted(by_day.items())}}


def _hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 120000)
    return salt + ":" + dk.hex()

def _check_password(password, stored):
    try:
        salt, hexdigest = stored.split(":", 1)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 120000)
        return hmac.compare_digest(dk.hex(), hexdigest)
    except Exception:
        return False

def _cb_url(host, provider):
    base = os.environ.get("OAUTH_BASE", "").strip().rstrip("/")
    if base:
        # fixed callback domain (e.g. https://mutxriterminal.com) so Google's
        # registered redirect can live on the authorized domain regardless of
        # which host the browser hit (Render proxy keeps its own Host).
        return "%s/api/auth/oauth/%s/callback" % (base, provider)
    host = (host or "").strip()
    return "https://%s/api/auth/oauth/%s/callback" % (host, provider)

# WHERE A FINISHED SIGN-IN IS ALLOWED TO LAND.
# The redirect used to be one hardcoded address, so a reader who started on
# app.mutxriterminal.com was handed back to mutxriterminal.com/terminal/. The
# one-time code was then spent on THAT origin and the session stored there, and
# because browser storage is per origin the app subdomain never saw it: it asked
# the same person to sign in again on every visit.
#
# The origin the handshake began on is carried through it and used on the way
# back. It is matched against this map and never taken as given: an origin that
# comes back from a provider, or one a caller simply asserts, is attacker
# controlled, and echoing it into a redirect is how an open redirect is built.
# An unknown origin, or none, falls back to the address long used here.
#
# The path differs per origin because the terminal sits in a different place on
# each: the apex serves it under /terminal/, the subdomain serves it at the root.
_RETURN_ORIGINS = {
    "https://mutxriterminal.com": "/terminal/",
    "https://www.mutxriterminal.com": "/terminal/",
    "https://app.mutxriterminal.com": "/",
}
_DEFAULT_RETURN = "https://mutxriterminal.com/terminal/"


def _return_base(origin):
    o = (origin or "").strip().rstrip("/").lower()
    path = _RETURN_ORIGINS.get(o)
    return (o + path) if path else _DEFAULT_RETURN


_OAUTH_STATE = {}   # state -> {provider, exp, nonce, verifier, ret}
_OAUTH_CODES = {}   # one-time code -> {email, name, exp}


def _prune_oauth_state():
    """Drop expired handshakes. Without this the dict grows for the life of the
    process on every abandoned sign-in."""
    now = time.time()
    for k in [k for k, v in list(_OAUTH_STATE.items()) if (v or {}).get("exp", 0) < now]:
        _OAUTH_STATE.pop(k, None)
    for k in [k for k, v in list(_OAUTH_CODES.items()) if (v or {}).get("exp", 0) < now]:
        _OAUTH_CODES.pop(k, None)


# ---------------------------------------------------------------------------
# MICROSOFT (Entra ID) SIGN IN.
#
# Why this provider and this endpoint: the v2.0 endpoint on the /common
# authority accepts BOTH a personal Microsoft account and a work or school
# account, so one registration covers a reader using outlook.com and a reader
# whose company runs its own tenant. That second case is the reason this exists.
#
# Authorization code flow with PKCE, never implicit. The implicit flow returns
# the token in the URL fragment, which means it lands in browser history, in the
# Referer of anything the page then loads, and in any proxy log on the way. PKCE
# ties the code to the one handshake that started it, so a code intercepted on
# the redirect is useless without the verifier, which never leaves this process.
#
# The ID token is checked, not read. See _jwt_claims_verified.
# ---------------------------------------------------------------------------
_MS_TENANT = (os.environ.get("MICROSOFT_TENANT", "") or "common").strip() or "common"
_MS_AUTHORITY = "https://login.microsoftonline.com/%s" % urllib.parse.quote(_MS_TENANT, safe="")
# Microsoft's own identifiers for the two multi-tenant authorities. The issuer a
# token actually carries is the SIGNING tenant's own GUID, so these are never
# compared against an issuer; they only say which authority was asked.
_MS_ANY_TENANT = ("common", "organizations", "consumers")
_MS_SCOPE = "openid profile email offline_access"
_JWKS_CACHE = {}        # jwks_uri -> {"keys": {kid: pem}, "exp": ts}
_OIDC_CACHE = {}        # authority -> {"doc": {...}, "exp": ts}


def _ms_client():
    return (os.environ.get("MICROSOFT_CLIENT_ID", "").strip(),
            os.environ.get("MICROSOFT_CLIENT_SECRET", "").strip())


def _b64u_decode(s):
    s = str(s or "")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _b64u_encode(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _pkce_pair():
    """(verifier, challenge) for S256, per RFC 7636. The verifier is 43 to 128
    characters from the unreserved set; 32 random bytes base64url-encoded is 43."""
    verifier = _b64u_encode(secrets.token_bytes(32))
    challenge = _b64u_encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _oidc_doc(authority):
    """The provider's own discovery document, cached for an hour.

    Every endpoint and the JWKS location come from here rather than from a
    constant in this file, so a provider that moves a URL does not break the
    flow and, more importantly, the issuer this code trusts is the issuer the
    provider publishes."""
    hit = _OIDC_CACHE.get(authority)
    if hit and hit.get("exp", 0) > time.time():
        return hit["doc"]
    url = authority.rstrip("/") + "/v2.0/.well-known/openid-configuration"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    doc = json.loads(urllib.request.urlopen(req, timeout=20).read().decode())
    _OIDC_CACHE[authority] = {"doc": doc, "exp": time.time() + 3600}
    return doc


def _oidc_authorize_url():
    """The authorize endpoint from discovery, with the documented v2.0 URL as a
    fallback so a discovery hiccup does not take sign-in down."""
    try:
        return _oidc_doc(_MS_AUTHORITY)["authorization_endpoint"]
    except Exception:
        return _MS_AUTHORITY + "/oauth2/v2.0/authorize"


def _jwks_key(jwks_uri, kid, allow_refetch=True):
    """The public key for kid, as a cryptography RSA public key.

    Cached for an hour and refetched once on a miss, because the provider rolls
    its signing keys and a kid this process has never seen is the normal result
    of a roll, not an attack."""
    hit = _JWKS_CACHE.get(jwks_uri)
    if not hit or hit.get("exp", 0) <= time.time() or (kid not in hit["keys"] and allow_refetch):
        req = urllib.request.Request(jwks_uri, headers={"Accept": "application/json"})
        doc = json.loads(urllib.request.urlopen(req, timeout=20).read().decode())
        keys = {}
        for k in (doc.get("keys") or []):
            if k.get("kty") != "RSA" or not k.get("kid") or not k.get("n") or not k.get("e"):
                continue
            keys[k["kid"]] = k
        hit = {"keys": keys, "exp": time.time() + 3600}
        _JWKS_CACHE[jwks_uri] = hit
    jwk = hit["keys"].get(kid)
    if not jwk:
        return None
    from cryptography.hazmat.primitives.asymmetric import rsa
    n = int.from_bytes(_b64u_decode(jwk["n"]), "big")
    e = int.from_bytes(_b64u_decode(jwk["e"]), "big")
    return rsa.RSAPublicNumbers(e, n).public_key()


def _jwt_claims_verified(id_token, audience, jwks_uri, issuer_template, nonce,
                         leeway=120):
    """Return the claims of id_token only if the token is genuinely valid.

    Everything an ID token is worth depends on this function, so each check is
    here on purpose:
      * alg must be RS256, taken from the key we fetched - never from the token.
        A token that asks for "none", or for an HMAC keyed on the public key, is
        refused outright; that confusion is the classic JWT forgery.
      * the signature must verify against the provider's published JWKS key for
        the token's kid.
      * iss must be the issuer the provider publishes. On a multi-tenant
        authority the published value contains {tenantid}, which the signing
        tenant's own tid claim fills in - so the issuer is pinned to the tenant
        that actually signed, and a token from one tenant cannot claim another's.
      * aud must be exactly our client id. Without this, a token minted for any
        other application registered with the same provider would be accepted.
      * nonce must equal the nonce this process generated for this one
        handshake, which is what stops a token replayed from elsewhere.
      * exp, nbf and iat are enforced with a small clock leeway.
    Raises ValueError with the reason on any failure, so the caller cannot
    mistake an unchecked token for a checked one.
    """
    from cryptography.hazmat.primitives import hashes, serialization  # noqa: F401
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.exceptions import InvalidSignature
    parts = str(id_token or "").split(".")
    if len(parts) != 3:
        raise ValueError("id_token is not a JWS")
    head = json.loads(_b64u_decode(parts[0]).decode())
    if head.get("alg") != "RS256":
        raise ValueError("unexpected id_token alg %r" % head.get("alg"))
    kid = head.get("kid")
    if not kid:
        raise ValueError("id_token has no kid")
    key = _jwks_key(jwks_uri, kid)
    if key is None:
        raise ValueError("signing key not published for kid")
    signing_input = (parts[0] + "." + parts[1]).encode("ascii")
    try:
        key.verify(_b64u_decode(parts[2]), signing_input,
                   padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        raise ValueError("id_token signature does not verify")
    claims = json.loads(_b64u_decode(parts[1]).decode())
    aud = claims.get("aud")
    aud_list = aud if isinstance(aud, list) else [aud]
    if not audience or audience not in [str(a) for a in aud_list]:
        raise ValueError("id_token audience is not this application")
    want_iss = str(issuer_template or "")
    if "{tenantid}" in want_iss:
        tid = str(claims.get("tid") or "")
        if not tid:
            raise ValueError("id_token has no tid for a multi-tenant issuer")
        want_iss = want_iss.replace("{tenantid}", tid)
    if str(claims.get("iss") or "") != want_iss:
        raise ValueError("id_token issuer is not the expected authority")
    if nonce and str(claims.get("nonce") or "") != str(nonce):
        raise ValueError("id_token nonce does not match this sign-in")
    now = time.time()
    exp = float(claims.get("exp") or 0)
    if not exp or now > exp + leeway:
        raise ValueError("id_token has expired")
    nbf = float(claims.get("nbf") or 0)
    if nbf and now + leeway < nbf:
        raise ValueError("id_token is not valid yet")
    iat = float(claims.get("iat") or 0)
    if iat and now + leeway < iat:
        raise ValueError("id_token was issued in the future")
    return claims


def _ms_exchange(code, cb, verifier):
    """Trade the authorization code for tokens, presenting the PKCE verifier."""
    cid, csec = _ms_client()
    doc = _oidc_doc(_MS_AUTHORITY)
    form = {"client_id": cid, "code": code, "redirect_uri": cb,
            "grant_type": "authorization_code", "code_verifier": verifier,
            "scope": _MS_SCOPE}
    # A web app registration is a confidential client and must present the
    # secret as well as the verifier. A registration made as a public client
    # (single-page application) has no secret, and PKCE alone is the proof -
    # which is why this is conditional rather than required.
    if csec:
        form["client_secret"] = csec
    req = urllib.request.Request(
        doc["token_endpoint"], data=urllib.parse.urlencode(form).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json"}, method="POST")
    return json.loads(urllib.request.urlopen(req, timeout=25).read().decode()), doc


def _ms_identity(code, cb, st):
    """(email, name, extra) for a Microsoft sign-in, or raise ValueError.

    The address comes from the verified ID token only. 'email' is the claim to
    prefer; a work or school account often carries its mailbox in
    preferred_username instead, which is the tenant's own UPN for that user and
    is as authoritative as the tenant itself. Nothing is read from an
    unauthenticated userinfo call, and nothing is read from the token until
    _jwt_claims_verified has passed."""
    cid, _csec = _ms_client()
    tok, doc = _ms_exchange(code, cb, st.get("verifier") or "")
    id_token = tok.get("id_token") or ""
    if not id_token:
        raise ValueError("Microsoft returned no id_token")
    claims = _jwt_claims_verified(
        id_token, cid, doc["jwks_uri"], doc.get("issuer") or "", st.get("nonce") or "")
    email = str(claims.get("email") or "").strip().lower()
    if not email:
        upn = str(claims.get("preferred_username") or "").strip().lower()
        if _EMAIL_RE.match(upn):
            email = upn
    if not email:
        raise ValueError("this Microsoft account exposes no email address")
    name = str(claims.get("name") or "").strip()
    extra = {"ms_oid": str(claims.get("oid") or ""), "ms_tid": str(claims.get("tid") or "")}
    return email, name, extra


def oauth_start(provider, host, origin=""):
    """Return the provider authorize URL (or an error string if unconfigured).

    `origin` is the site the reader started from, used to send them back to the
    same one. It is validated, not trusted: see _RETURN_ORIGINS."""
    provider = (provider or "").lower()
    _prune_oauth_state()
    state = secrets.token_hex(16)
    # Resolved HERE, while the browser that asked is still the one in front of
    # us. Working it out at callback time would mean reading it from whatever
    # the provider handed back, which is exactly the value not to trust.
    _OAUTH_STATE[state] = {"provider": provider, "exp": time.time() + 600,
                           "ret": _return_base(origin)}
    cb = _cb_url(host, provider)
    if provider == "microsoft":
        cid, _sec = _ms_client()
        if not cid:
            return {"ok": False, "error": "Microsoft sign-in is not configured yet."}
        nonce = secrets.token_hex(16)
        verifier, challenge = _pkce_pair()
        _OAUTH_STATE[state].update({"nonce": nonce, "verifier": verifier})
        qs = urllib.parse.urlencode({
            "client_id": cid,
            "response_type": "code",
            "redirect_uri": cb,
            "response_mode": "query",
            "scope": _MS_SCOPE,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            # Always show the account picker. Without it a shared machine
            # silently signs the previous person back in.
            "prompt": "select_account",
        })
        return {"ok": True, "url": _oidc_authorize_url() + "?" + qs}
    if provider == "google":
        cid = os.environ.get("GOOGLE_CLIENT_ID", "")
        if not cid:
            return {"ok": False, "error": "Google sign-in is not configured yet."}
        return {"ok": True, "url": "https://accounts.google.com/o/oauth2/v2/auth?client_id=%s&redirect_uri=%s&response_type=code&scope=openid%%20email%%20profile&state=%s" % (
            urllib.parse.quote(cid, safe=""), urllib.parse.quote(cb, safe=""), state)}
    return {"ok": False, "error": "Unknown provider."}

def _gg_access_token(code, cb):
    cid = os.environ.get("GOOGLE_CLIENT_ID", ""); csec = os.environ.get("GOOGLE_CLIENT_SECRET", "")
    req = urllib.request.Request("https://oauth2.googleapis.com/token",
        data=urllib.parse.urlencode({"client_id": cid, "client_secret": csec, "code": code, "redirect_uri": cb, "grant_type": "authorization_code"}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    d = json.loads(urllib.request.urlopen(req, timeout=25).read().decode())
    return d.get("access_token", "")

def _gg_profile(token):
    req = urllib.request.Request("https://www.googleapis.com/oauth2/v3/userinfo",
        headers={"Authorization": "Bearer " + token})
    u = json.loads(urllib.request.urlopen(req, timeout=25).read().decode())
    return (u.get("email") or ""), (u.get("name") or "")

def oauth_callback(provider, code, state, host, user_agent="", ip=""):
    """Exchange the provider code, find/create the account, return a one-time
    frontend code (redirect target): never put the session token in a URL."""
    st = _OAUTH_STATE.pop(state or "", None)
    # A failure returns to the origin the reader came from as well, where the
    # gate is waiting to show the error. Sending them to a host they never
    # visited would read as the sign-in quietly moving them somewhere else.
    ret = (st or {}).get("ret") or _DEFAULT_RETURN
    fail = ret + "?oauth=error"
    if not st or st.get("provider") != provider or st.get("exp", 0) < time.time() or not code:
        return fail
    cb = _cb_url(host, provider)
    extra = {}
    try:
        if provider == "google":
            tok = _gg_access_token(code, cb); email, name = _gg_profile(tok)
        elif provider == "microsoft":
            email, name, extra = _ms_identity(code, cb, st)
        else:
            return fail
    except Exception as e:
        # The reason stays in the server output; the browser only learns that the
        # handshake failed, because the detail is about our own configuration.
        print("[auth] %s sign-in failed: %s: %s"
              % (provider, type(e).__name__, str(e)[:160]), flush=True)
        return fail
    email = (email or "").lower().strip()
    if not email or not _EMAIL_RE.match(email):
        return fail
    # ONE PERSON, ONE ACCOUNT.
    # Match on the mailbox, not the literal string, so a provider that hands back
    # a +tagged or dotted form of an address somebody already signed up with
    # lands on that account instead of making a second one for the same person.
    u = _find_user(email) or _find_user_by_mailbox(email)
    is_new = not u
    if is_new:
        u = {"email": email, "name": (name or "")[:80], "pw": _hash_password(secrets.token_hex(16)),
             "created": time.time(), "oauth": provider, "oauth_providers": [provider],
             # The provider asserted this address, which is the same proof the
             # six-digit code exists to obtain, so the account starts confirmed.
             "verified": True, "verified_at": time.time(),
             "devices": []}
        u.update({k: v for k, v in (extra or {}).items() if v})
        _save_user(u)
    else:
        email = (u.get("email") or email).lower().strip()
        patch = {}
        provs = [str(p).lower() for p in (u.get("oauth_providers") or
                                          ([u["oauth"]] if u.get("oauth") else []))]
        if provider not in provs:
            provs.append(provider)
            patch["oauth_providers"] = provs
        # LINKING MUST NOT TAKE THE PASSWORD DOOR AWAY.
        # 'oauth' names the provider last used successfully, and login() refuses a
        # password when 'oauth' is set and pw_set is not. An account created with
        # email and password before this change carries no pw_set, so merely
        # linking a provider to it would have told its owner their own password
        # was not valid. An account that was NOT created by a provider has a
        # password its owner chose, and that is recorded here before 'oauth' is
        # written. An account created by a provider holds only random filler and
        # is left alone.
        if not u.get("oauth") and not u.get("pw_set") and u.get("pw"):
            patch["pw_set"] = True
        if u.get("oauth") != provider:
            patch["oauth"] = provider
        # Signing in through the provider PROVES the mailbox, so an account that
        # was still waiting on a code is confirmed here and the code is dropped.
        if _verify_pending(u):
            patch.update({"verified": True, "verified_at": time.time(),
                          "verify_code": None, "verify_hash": None,
                          "verify_salt": None, "verify_expires": None,
                          "verify_tries": 0})
        for k, v in (extra or {}).items():
            if v and not u.get(k):
                patch[k] = v
        if not (u.get("name") or "").strip() and (name or "").strip():
            patch["name"] = (name or "")[:80]
        if patch:
            _update_user(email, patch)
    _record_signin(email, u.get("name", ""), provider,
                   "signup" if is_new else "signin", ip, user_agent)

    otc = secrets.token_hex(32)
    _OAUTH_CODES[otc] = {"email": email, "name": u.get("name", ""), "exp": time.time() + 120}
    return "%s?oauth=%s&code=%s" % (ret, provider, otc)

def oauth_exchange(one_time_code):
    """Frontend trades the one-time code for a real session token (single use)."""
    rec = _OAUTH_CODES.pop(one_time_code or "", None)
    if not rec or rec.get("exp", 0) < time.time():
        return {"ok": False, "error": "Sign-in link expired. Please try again."}
    token = _issue_token(rec["email"])
    if not token:
        return {"ok": False, "retry": True,
                "error": "The session could not be saved. Try again in a moment."}
    u = _find_user(rec["email"])
    return {"ok": True, "token": token, "email": rec["email"], "name": rec.get("name", ""),
            "username": (u or {}).get("username", ""), "owner": _is_owner(rec["email"]),
            "provider": str((u or {}).get("oauth") or "").lower(), "verified": True}


def handoff_mint(token):
    """Move an EXISTING session to another of this product's own origins.

    The terminal moved to its own subdomain, and browser storage is scoped per
    origin, so a session held on mutxriterminal.com cannot be read on
    app.mutxriterminal.com. Without this, every reader already signed in was met
    by a sign-in card the first time they followed a link across, which reads as
    the site having forgotten them.

    This mints nothing new. It requires a session that is already valid and
    hands back a short-lived, single-use code standing for the SAME account,
    which the other origin trades for its own token through the existing
    oauth/exchange route. Someone without a session gets an error, so this is
    not a way in; it is a way to carry one you already hold.

    The session token itself never travels in a URL. A 60 second life, half of
    what the sign-in codes get, because this hop is immediate: the browser is
    already on its way.
    """
    s = _session_get(token)
    if not s or s.get("exp", 0) < time.time():
        return {"ok": False, "error": "No session to carry over."}
    email = (s.get("email") or "").strip().lower()
    if not email:
        return {"ok": False, "error": "No session to carry over."}
    # Codes are removed when spent, but one that is never spent would otherwise
    # sit in this dict for the life of the process.
    now = time.time()
    for k in [k for k, v in _OAUTH_CODES.items() if v.get("exp", 0) < now]:
        _OAUTH_CODES.pop(k, None)
    u = _find_user(email)
    otc = secrets.token_hex(32)
    _OAUTH_CODES[otc] = {"email": email, "name": (u or {}).get("name", ""),
                         "exp": now + 60}
    return {"ok": True, "code": otc}

# MAILER (2026-09-29): the deployed backend had NO sending code at all. afri_server.py
# does `import auth_api`, which resolves to THIS file, so signups on the live site sent
# nothing while the root copy held the only mailer. Ported verbatim from the root file.
# Needs MAIL_PASS in the environment (Render dashboard); without it the function
# returns quietly and signup still succeeds.
def send_mention_email(to_email, to_name, from_handle, room, text, is_reply=False):
    """Tell a signed-in user they were mentioned in the room.

    Sent to the address they signed in with, which is the only address the
    account has. Non-blocking: a mail failure is logged and never fails the
    message, exactly like the confirmation email, because the message is already
    in the room by the time this runs.
    """
    try:
        import smtplib, os, html as _html
        from email.mime.text import MIMEText
        from email.utils import formataddr
        server = os.environ.get("MAIL_SERVER", "smtp.gmail.com")
        user = os.environ.get("MAIL_USER", "mutxriterminal@gmail.com")
        pwd = os.environ.get("MAIL_PASS", "")
        sender = os.environ.get("MAIL_FROM", user or "mutxriterminal@gmail.com")
        if not server or not user or not pwd:
            print("[chat] MAIL_USER/MAIL_PASS not set - mention email NOT sent to %s" % to_email,
                  flush=True)
            return False
        first = _html.escape((to_name or to_email).split()[0])
        who = _html.escape(str(from_handle or "someone"))
        room_l = _html.escape(str(room or "main"))
        body = _html.escape(str(text or ""))[:1500]
        # Say which it was. Telling someone they were "mentioned" when they were
        # replied to is a small lie that makes them hunt for an @ that is not
        # there.
        verb = "replied to you" if is_reply else "mentioned you"
        html = f"""<div style="background:#000;color:#f0f0f0;font-family:monospace;padding:32px">
  <h2 style="color:#33e29a">MUTXRI TERMINAL</h2>
  <p>Hi {first},</p>
  <p><b style="color:#e0a340">{who}</b> {verb} in the {room_l} room.</p>
  <p style="border-left:3px solid #33e29a;padding-left:12px;color:#d2d2d2">{body}</p>
  <p><a href="https://mutxriterminal.com/terminal/" style="color:#33e29a">Open the room</a></p>
  <p style="color:#6a6a6a;font-size:12px">You are getting this because your account signed in with
  this address. Mentions arrive one email per message, never a digest.</p>
</div>"""
        msg = MIMEText(html, "html")
        msg["Subject"] = "%s %s in the %s room" % (
            str(from_handle or "Someone"), verb, str(room or "main"))
        msg["From"] = formataddr(("MUTXRI TERMINAL", sender))
        msg["To"] = to_email
        with smtplib.SMTP(server, int(os.environ.get("MAIL_PORT", "587")), timeout=30) as sm:
            sm.starttls()
            sm.login(user, pwd)
            sm.sendmail(sender, [to_email], msg.as_string())
        return True
    except Exception as e:
        print("[chat] mention email failed for %s: %s" % (to_email, str(e)[:140]), flush=True)
        return False


def _send_confirmation_email(email, name, code=None):
    """Send a confirmation email on signup via Zoho SMTP (env-configured).

    Zoho, not SES: the SES account is sandboxed, so it silently rejects any
    recipient that is not a verified identity - which is every real signup.
    Zoho sends to arbitrary recipients and its DKIM (selector 'zmail') aligns
    with mutxri.com, so these messages pass DMARC.

    Non-blocking: failures are logged, never fail the signup."""
    try:
        import smtplib, ssl, os, html as _html
        from email.mime.text import MIMEText
        # smtppro.zoho.com is the host for custom-domain (paid) Zoho accounts;
        # free/personal accounts use smtp.zoho.com. Override via MAIL_SERVER.
        # MAILBOX 2026-09-28: the sending account is mutxriterminal@gmail.com and it
        # sends through Gmail SMTP. These defaults were previously a Zoho account for
        # mutxri.com that no longer serves this domain, so every sign-in and
        # confirmation email failed silently while the form looked broken.
        server = os.environ.get("MAIL_SERVER", "smtp.gmail.com")
        user = os.environ.get("MAIL_USER", "mutxriterminal@gmail.com")
        pwd = os.environ.get("MAIL_PASS", "")
        sender = os.environ.get("MAIL_FROM", user or "mutxriterminal@gmail.com")
        if not server or not user or not pwd:
            print("[auth] MAIL_USER/MAIL_PASS not set - confirmation email "
                  f"NOT sent to {email}", flush=True)
            return
        first = (name or email).split()[0] if (name or "").strip() else email
        first = _html.escape(first)  # never let a user-supplied name inject HTML into the email
        code_block = ("<p style=\"color:#33e29a;font-size:22px;letter-spacing:6px\">"
                      + _html.escape(str(code)) + "</p>"
                      + "<p style=\"color:#9a9a9a\">Enter this code in the terminal to confirm the "
                        "address belongs to you. It is the only way an account on a made-up address "
                        "can be stopped, so it is required.</p>") if code else ""
        html = f"""<div style="background:#000;color:#f0f0f0;font-family:monospace;padding:32px">
  <h2 style="color:#33e29a">MUTXRI TERMINAL</h2>
  <p>Hi {first},</p>
  <p>Your MUTXRI TERMINAL account has been created. Welcome.</p>
  {code_block}
  <p style="color:#9a9a9a">You can now log in at <a href="https://mutxriterminal.com" style="color:#33e29a">mutxriterminal.com</a> and start exploring 938 securities across the NSE, NGX, JSE and EGX.</p>
  <p style="color:#6a6a6a;font-size:12px">This is a confirmation email for your account. No action needed. If you did not create this account, reply and we will remove it.</p>
</div>"""
        msg = MIMEText(html, "html")
        msg["Subject"] = ("MUTXRI TERMINAL - your code is " + str(code)) if code else "Welcome to MUTXRI TERMINAL - account confirmed"
        msg["From"] = sender
        msg["To"] = email
        ctx = ssl.create_default_context()
        with smtplib.SMTP(server, int(os.environ.get("MAIL_PORT", "587")), timeout=30) as s:
            s.starttls(context=ctx)
            s.login(user, pwd)
            s.sendmail(sender, [email], msg.as_string())
        print(f"[auth] confirmation email sent to {email}", flush=True)
    except Exception as e:
        print(f"[auth] CONFIRMATION EMAIL FAILED for {email}: "
              f"{type(e).__name__}: {str(e)[:200]}", flush=True)


def signup(email, password, name="", username="", ip="", user_agent=""):
    email = (email or "").lower().strip()
    if not _EMAIL_RE.match(email):
        return {"ok": False, "error": "A valid email is required"}
    if not password or len(password) < 8:
        return {"ok": False, "error": "Password must be at least 8 characters"}
    # REFUSE AN ADDRESS NOBODY CAN RECEIVE MAIL AT. Test/disposable domains and
    # fixture local parts are rejected outright, with the reason, instead of being
    # written to the user table and cleaned up later.
    _fake, _why = _signup_refusal(email, (name or ""))
    if _fake:
        return {"ok": False, "error": "Use an email address you can receive mail at (%s)" % _why}
    # A +tagged address is the SAME mailbox on every domain, and a dotted Gmail
    # address is the same mailbox at Google, so neither can become a second
    # account: every existing user is compared on the mailbox key, not the
    # literal string.
    _my_key = _mailbox_key(email)
    for _u in _all_users():
        if _mailbox_key(_u.get("email")) == _my_key:
            _other = (_u.get("email") or "")
            if _other.lower().strip() == email:
                return {"ok": False, "error": "An account with this email already exists"}
            return {"ok": False,
                    "error": "An account already exists for this mailbox (%s). A \"+tag\" never "
                             "makes a second mailbox, and nor do dots in a Gmail address." % _other}
    _existing = _find_user(email)
    if _existing:
        # Point Google users at the door that actually opens. Deliberately NOT
        # setting a password here: that would let anyone who knows the address
        # take over an OAuth account. They sign in with Google first.
        if _existing.get("oauth") and not _existing.get("pw_set"):
            _prov = _provider_label(_existing.get("oauth"))
            return {"ok": False, "oauth": _existing.get("oauth"),
                    "error": "This email already signs in with %s. Use \"Continue with %s\"."
                             % (_prov, _prov)}
        return {"ok": False, "error": "An account with this email already exists"}
    record = {
        "email": email,
        "name": (name or "").strip()[:80],
        "username": (username or "").strip()[:30],
        # A handle typed on the signup form is a deliberate choice, exactly like
        # one set later in the Username field, so it is recorded and protected
        # from set_name. Left blank it stays unset and stays adoptable.
        "username_explicit": bool((username or "").strip()),
        "username_history": [],
        "pw": _hash_password(password),
        # This password was CHOSEN by the person signing up, so password login is
        # allowed on this account for good. login() reads pw_set to tell a real
        # password from the unguessable filler an OAuth-created account carries,
        # and only set_password used to write it - so an account made here looked
        # password-less the moment a provider was linked to it, and the person's
        # own password stopped working. It is recorded at the point it is chosen.
        "pw_set": True,
        "created": time.time(),
    }
    # PROOF OF OWNERSHIP. A code is generated at signup and mailed to the address;
    # until it comes back the account exists but is marked unverified. A made-up
    # Gmail address never receives the code, so it can never be used. When no mail
    # credentials are configured the check cannot run, and the account is marked
    # verified so a signup still works instead of dead-ending.
    # PROOF OF OWNERSHIP IS NOW THE DOOR, NOT A NOTE ON THE FILE.
    # A code was already generated and mailed here, but signup handed back a
    # session token in the same breath, so the brand-new unverified account was
    # fully usable until the session idled out - the check only ever bit on the
    # NEXT sign-in. Nothing is issued until the code comes back.
    plain_code = None
    if _mail_configured():
        plain_code = _attach_verify_code(record)
    else:
        record["verified"] = True
    _save_user(record)
    # send the welcome email without letting a mail failure break signup
    try:
        _send_confirmation_email(email, record["name"], code=plain_code)
    except Exception:
        pass
    _record_signin(email, record["name"], "password", "signup", ip, user_agent)
    if plain_code is not None:
        return {"ok": True, "email": email, "name": record["name"],
                "username": record["username"], "owner": _is_owner(email),
                "verified": False, "verify_required": True,
                "message": "Enter the 6-digit code we sent to %s to finish creating "
                           "your account." % email}
    token = _issue_token(email)
    if not token:
        return {"ok": False, "retry": True,
                "error": "The session could not be saved. Try again in a moment."}
    return {"ok": True, "token": token, "email": email, "name": record["name"],
            "username": record["username"], "owner": _is_owner(email),
            "verified": True, "verify_required": False}

def verify_signup(email, code):
    """Confirm the address by the code mailed at signup.

    A made-up Gmail address passes every format test; the only thing it cannot do is
    receive the code. So the account is created at signup but stays unverified, and
    this is the call that flips it.
    """
    email = (email or "").lower().strip()
    code = (code or "").strip().replace(" ", "").replace("-", "")
    u = _find_user(email)
    if not u:
        return {"ok": False, "error": "No account for that address"}
    if u.get("verified"):
        return {"ok": True, "verified": True, "already": True, "email": email}
    salt = u.get("verify_salt") or ""
    want_hash = str(u.get("verify_hash") or "")
    legacy = str(u.get("verify_code") or "")      # an account created before hashing
    if not want_hash and not legacy:
        return {"ok": False, "error": "No code is outstanding for this account",
                "resend": True}
    # A code that has run out of life, or out of guesses, is dead. Only the real
    # mailbox can get another one, which is the point of the whole exercise.
    exp = u.get("verify_expires") or 0
    if exp and time.time() > exp:
        return {"ok": False, "error": "That code has expired. Ask for a new one.",
                "resend": True}
    tries = int(u.get("verify_tries") or 0)
    if tries >= VERIFY_MAX_TRIES:
        return {"ok": False, "error": "Too many wrong codes for this address. Ask for a "
                                      "new one.", "resend": True}
    ok = False
    if len(code) == 6 and code.isdigit():
        if want_hash and salt:
            ok = hmac.compare_digest(_code_hash(code, salt), want_hash)
        elif legacy:
            ok = hmac.compare_digest(code, legacy)
    if not ok:
        _update_user(email, {"verify_tries": tries + 1})
        left = VERIFY_MAX_TRIES - (tries + 1)
        return {"ok": False, "error": "That code is not right"
                                      + (" (%d attempts left)" % left if left > 0 else ""),
                "resend": left <= 0}
    _update_user(email, {"verified": True, "verified_at": time.time(),
                         "verify_code": None, "verify_hash": None, "verify_salt": None,
                         "verify_expires": None, "verify_tries": 0})
    tok = _issue_token(email)
    if not tok:
        return {"ok": False, "retry": True,
                "error": "The session could not be saved. Try again in a moment."}
    return {"ok": True, "verified": True, "email": email, "token": tok}


def resend_code(email):
    """Mail a fresh confirmation code to an account that is still unverified.

    Without this a code that expired, got used up by wrong guesses or simply
    never arrived left the account permanently stuck: it could not sign in and
    could not sign up again either, because the address was taken. The reply
    never says whether the address has an account, so this is not a way to find
    out who is registered."""
    email = (email or "").lower().strip()
    done = {"ok": True, "sent": True,
            "message": "If that address has an account waiting to be confirmed, a new "
                       "code is on its way."}
    if not _EMAIL_RE.match(email):
        return {"ok": False, "error": "A valid email is required"}
    u = _find_user(email)
    if not u or u.get("verified") or not _mail_configured():
        return done
    last = float(u.get("verify_sent") or 0)
    if last and time.time() - last < VERIFY_RESEND_SECONDS:
        return {"ok": False, "error": "A code was just sent. Give it a minute before "
                                      "asking for another."}
    patch = {}
    code = _attach_verify_code(patch)
    _update_user(email, patch)
    try:
        _send_confirmation_email(email, u.get("name", ""), code=code)
    except Exception:
        pass
    return done


def login(email, password, ip="", user_agent=""):
    email = (email or "").lower().strip()
    u = _find_user(email)
    # Accounts created through Google get a random unguessable password, so a
    # password login against one can never succeed. Saying "invalid email or
    # password" sent people round in circles (their password manager had
    # credentials, they looked right, they always failed). Say what is actually
    # wrong instead.
    if u and u.get("oauth") and not u.get("pw_set"):
        _pl = _provider_label(u.get("oauth"))
        return {"ok": False, "oauth": u.get("oauth"),
                "error": "This account was created with %s. Use \"Continue with %s\" to sign in."
                         % (_pl, _pl)}
    # AN UNVERIFIED ACCOUNT CANNOT SIGN IN while mail is configured: the address has
    # not proved it exists. The message names the next step rather than saying the
    # password is wrong.
    if u and _verify_pending(u) and _mail_configured():
        return {"ok": False, "verify_required": True, "email": u.get("email"),
                "error": "Confirm your email first. Enter the 6-digit code we sent to %s."
                         % u.get("email")}
    if not u or not _check_password(password, u.get("pw", "")):
        # A missing account skipped the KDF entirely (Python short-circuits the
        # `or`), so a wrong password for a real user took measurably longer than
        # an address with no account. Burn the same PBKDF2 work on the missing
        # path so both answers cost the same, then say what the owner asked for.
        if not u:
            _check_password(password, "0" * 32 + ":" + "0" * 64)
        return {"ok": False, "error": "User not found"}
    _record_signin(email, u.get("name", ""), "password", "signin", ip, user_agent)
    token = _issue_token(email)
    if not token:
        return {"ok": False, "retry": True,
                "error": "The session could not be saved. Try again in a moment."}
    return {"ok": True, "token": token, "email": email, "name": u.get("name", ""),
            "username": u.get("username", ""), "owner": _is_owner(email)}

def set_password(token, password):
    """Give a signed-in account a password it can actually log in with.

    This is how a Google user stops being locked out of the email/password
    form: they are already authenticated by the session token, so no email
    round-trip is needed. It also lets a password user rotate their password.
    """
    if not password or len(password) < 8:
        return {"ok": False, "error": "Password must be at least 8 characters"}
    s = _live(token)
    if not s:
        return {"ok": False, "error": "Session expired", "code": "session_expired"}
    u = _find_user(s["email"])
    if not u:
        return {"ok": False, "error": "Account not found"}
    u["pw"] = _hash_password(password)
    u["pw_set"] = True            # from here on, password login is allowed
    _save_user(u)
    return {"ok": True, "email": s["email"]}


def set_username(token, username):
    """Set the chat display handle (username) for the signed-in account.

    This is what shows in the shared chat room instead of the account's real
    name. Falls back to name (or the email prefix) until one is set.

    A successful save also RECORDS that the handle was chosen here
    (username_explicit = True). That record - not a guess about the handle's
    characters - is what tells set_name the handle is deliberate, so a handle
    like '@jimmy' is never mistaken for an un-chosen email leftover.
    """
    s = _live(token)
    if not s:
        return {"ok": False, "error": "Session expired", "code": "session_expired"}
    username = (username or "").strip()
    if not username:
        return {"ok": False, "error": "Username required"}
    if len(username) > 30:
        return {"ok": False, "error": "Username too long (30 max)"}
    if any(ord(c) < 32 for c in username):
        return {"ok": False, "error": "Invalid username"}
    u = _find_user(s["email"])
    if not u:
        return {"ok": False, "error": "Account not found"}
    old = u.get("username", "")
    if old != username:
        hist = u.get("username_history") or []
        hist.append({"username": username, "previous": old, "ts": time.time()})
        u["username_history"] = hist[-50:]   # keep every change, capped at 50
    u["username"] = username
    # Record the FACT of the choice, not a guess about its characters. set_name
    # reads this to know the handle was picked here on purpose, so a handle such
    # as '@jimmy' - which merely contains '@' - is never overwritten.
    u["username_explicit"] = True
    _save_user(u)
    return {"ok": True, "username": username, "email": s["email"]}


def set_name(token, name):
    """Set the account's real name, and keep the public chat handle honest.

    The account panel labels this field "how you appear in chat", so someone who
    types a handle here expects the room to show it - but the room only ever
    reads `username`, so the save looked like it never stuck. A save therefore
    also sets the chat handle only when the stored handle was NEVER deliberately
    chosen: it is empty, or it is nothing but this account's own email address
    (which published the address to the whole room).

    Whether a handle was deliberate is read from the recorded choice
    (`username_explicit`, written by set_username and by a signup that carried a
    handle), never inferred from the handle's characters. So a handle the user
    chose in the Username field - including one containing '@', such as
    '@jimmy' - is left exactly as it is, as this docstring has always promised.
    An account that only ever had its handle adopted records
    `username_explicit` False, so it stays adoptable: a later Name save keeps
    the adopted handle in step with the name. An account carried over from
    before this change has no recorded choice at all, so it adopts only from an
    empty handle or its own raw email - the conservative rule that cannot
    destroy any pre-existing handle.
    """
    s = _live(token)
    if not s:
        return {"ok": False, "error": "Session expired", "code": "session_expired"}
    name = (name or "").strip()
    if not name:
        return {"ok": False, "error": "Name required"}
    if len(name) > 80:
        return {"ok": False, "error": "Name too long (80 max)"}
    if any(ord(c) < 32 for c in name):
        return {"ok": False, "error": "Invalid name"}
    u = _find_user(s["email"])
    if not u:
        return {"ok": False, "error": "Account not found"}
    u["name"] = name[:80]
    cur = (u.get("username") or "").strip()
    explicit = u.get("username_explicit")          # True | False | None (absent)
    chosen = (explicit is True)                    # picked in the Username field / signup
    adopted_before = (explicit is False)           # a past Name save adopted it (recorded)
    owns_email = cur.lower() == (u.get("email") or "").lower().strip()
    # Adopt the real name as the chat handle ONLY for a handle that was never
    # deliberately chosen. The RECORD decides, never the handle's characters:
    #   * empty                         -> never chosen, adopt.
    #   * the account's own email       -> the raw-address leftover the rule
    #                                      exists to remove, and not chosen, adopt.
    #   * recorded adopted (flag False) -> still following the name, adopt the new.
    #   * anything else (flag True or absent: a plain handle, or '@jimmy') -> keep.
    # A MIGRATED account carries NO username_explicit key, so it adopts only from
    # empty or the raw account email. That rule cannot destroy a pre-existing
    # handle: it never overwrites a non-empty handle that is not the account's own
    # email - which protects a deliberate '@jimmy' and equally a pre-existing
    # handle that merely happens to equal the old name.
    adoptable = (not chosen) and (adopted_before or owns_email)
    if (not cur) or adoptable:
        new_handle = name[:30]
        if new_handle and new_handle != cur:
            hist = u.get("username_history") or []
            hist.append({"username": new_handle, "previous": cur, "ts": time.time()})
            u["username_history"] = hist[-50:]
        u["username"] = new_handle
        # Adopted, not chosen: record that, so the account STAYS adoptable and a
        # later Name save keeps the handle in step. It is never set explicit.
        u["username_explicit"] = False
    _save_user(u)
    return {"ok": True, "name": name, "username": u.get("username", ""),
            "email": s["email"]}


def logout(token):
    if token:
        _session_del(token)
    return {"ok": True}

def me(token):
    if not token:
        return {"ok": False, "error": "Not logged in"}
    s = _live(token)
    if s is _STORE_DOWN:
        # 'retry' marks this as an outage, never a refusal. Callers must not treat
        # it as a signed-out reader and must not throw the token away.
        return {"ok": False, "retry": True,
                "error": "The session store is unavailable. Try again in a moment."}
    if not s:
        return {"ok": False, "error": "Session expired"}
    u = _find_user(s["email"])
    owner = _is_owner(s["email"])
    # 'provider' lets the client confirm WHICH door the session came through. Sign-in
    # is Google-only, so a session minted by email + password has to be visible as such
    # rather than looking identical to a Google one.
    prov = ((u or {}).get("oauth") or "email")
    return {"ok": True, "email": s["email"], "name": (u or {}).get("name", ""),
            "username": (u or {}).get("username", ""), "owner": owner,
            "provider": str(prov).lower(),
            # The client can show the account as confirmed. A live session only
            # ever belongs to a confirmed account now, so this is never False
            # for a session minted after this change.
            "verified": not _verify_pending(u or {}),
            "providers": [str(p).lower() for p in ((u or {}).get("oauth_providers") or
                                                   ([prov] if (u or {}).get("oauth") else []))],
            "access": "lifetime" if owner else "standard",
            "idle_seconds": None if owner else IDLE_SECONDS}


def store_mode():
    """'mongo' when connected to MongoDB, 'json' when falling back to users.json."""
    return "mongo" if _USE_MONGO else "json"

def _admin_key_ok(key):
    """The ADMIN_KEY from the environment, compared in constant time."""
    expected = os.environ.get("ADMIN_KEY", "")
    return bool(expected) and bool(key) and hmac.compare_digest(key, expected)


def _owner_token_ok(token):
    """True when the caller holds a live session for the OWNER account.

    The owner already signs into the terminal with their own account, so they
    should not have to go digging the ADMIN_KEY out of the Render dashboard
    just to see who is using it. Reading is owner-only; nothing here exposes a
    password hash.
    """
    s = _session_get(token or "")
    return bool(s) and s.get("exp", 0) > time.time() and _is_owner(s.get("email"))


def _admin_ok(key, token):
    return _admin_key_ok(key) or _owner_token_ok(token)


def admin_purge_fakes(key="", token="", dry=False):
    """Admin: delete bot and test signups, keep the real accounts.

    Uses the same classifier as cleanup_fakes.py, so the rule that refuses a fake at
    signup is the rule that removes an old one. Reports what it removed, address by
    address, because deleting accounts is not something to do silently.
    """
    if not _admin_ok(key, token):
        return {"ok": False, "error": "Unauthorized"}
    try:
        import cleanup_fakes as CF
    except Exception as e:
        return {"ok": False, "error": "cleanup module unavailable: %s" % e}
    out = {"ok": True, "dry": bool(dry), "users": [], "signins": 0, "events": 0, "mongo": 0}
    # users
    try:
        rows = _all_users() if "_all_users" in globals() else []
    except Exception:
        rows = []
    seen = {}
    for u in rows:
        email = (u.get("email") or "")
        fake, why = CF.classify(email, u.get("name"))
        key_g = CF.gmail_key(*((email.lower().rpartition("@")[0], email.lower().rpartition("@")[2])
                               if "@" in email else ("", "")))
        if not fake and key_g:
            if key_g in seen:
                fake, why = True, "duplicate gmail mailbox of " + seen[key_g]
            else:
                seen[key_g] = email
        if fake:
            out["users"].append({"email": email, "why": why})
            if not dry:
                try:
                    if _USE_MONGO:
                        _DB["users"].delete_one({"email": email.lower()})
                    else:
                        data = _load_json()
                        if email.lower() in data:
                            data.pop(email.lower(), None)
                            _write_json(data)
                except Exception as e:
                    out.setdefault("errors", []).append("%s: %s" % (email, str(e)[:60]))
    # sign-in rows and login events
    for path, label, attr in ((_SIGNINS_PATH, "signins.json", "signins"),
                              (os.path.join(os.path.dirname(os.path.abspath(__file__)), "login_events.json"),
                               "login_events.json", "events")):
        try:
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
            rows2 = d.get("items") if isinstance(d, dict) else d
            keep = []
            for r in (rows2 or []):
                em = (r.get("email") if isinstance(r, dict) else "") or ""
                fake, _ = CF.classify(em, r.get("name") if isinstance(r, dict) else "")
                if fake:
                    out[attr] += 1
                else:
                    keep.append(r)
            if not dry and out[attr]:
                if isinstance(d, dict):
                    d["items"] = keep
                else:
                    d = keep
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(d, fh, ensure_ascii=False, indent=1)
                os.replace(tmp, path)
        except Exception as e:
            out.setdefault("errors", []).append("%s: %s" % (label, str(e)[:60]))
    # the same rule applied to the event log in Mongo
    if _USE_MONGO and not dry:
        try:
            for coll in ("login_events", "signins"):
                c = _DB[coll]
                ids = []
                for r in c.find({}, {"email": 1, "name": 1}):
                    fake, _ = CF.classify(r.get("email"), r.get("name"))
                    if fake:
                        ids.append(r["_id"])
                if ids:
                    c.delete_many({"_id": {"$in": ids}})
                    out["mongo"] += len(ids)
        except Exception as e:
            out.setdefault("errors", []).append("mongo: %s" % str(e)[:60])
    out["removed_total"] = len(out["users"]) + out["signins"] + out["events"] + out["mongo"]
    return out


def admin_list(key, delete_email=None, token=""):
    """Admin: list signed-up users (or delete one with delete_email).
    Authorised by the ADMIN_KEY env var OR a live owner session token.
    Never exposes password hashes."""
    if not _admin_ok(key, token):
        return {"ok": False, "error": "Unauthorized"}
    if delete_email:
        delete_email = delete_email.lower().strip()
        try:
            if _USE_MONGO:
                r = _DB["users"].delete_one({"email": delete_email})
                return {"ok": True, "deleted": r.deleted_count > 0}
            data = _load_json()
            gone = data.pop(delete_email, None)
            if gone:
                _save_json(data)
            return {"ok": True, "deleted": gone is not None}
        except Exception as e:
            return {"ok": False, "error": "DB error: %s" % str(e)[:80]}
    users = []
    try:
        if _USE_MONGO:
            for u in _DB["users"].find({}, {"_id": 0, "email": 1, "name": 1, "username": 1, "created": 1, "oauth": 1}):
                users.append(u)
        else:
            data = _load_json()
            for email, rec in data.items():
                users.append({"email": email, "name": rec.get("name", ""),
                              "username": rec.get("username", ""),
                              "created": rec.get("created"), "oauth": rec.get("oauth", "")})
    except Exception as e:
        return {"ok": False, "error": "DB error: %s" % str(e)[:80]}
    users.sort(key=lambda r: r.get("created") or 0, reverse=True)
    return {"ok": True, "count": len(users), "users": users}

def admin_overview(key="", token=""):
    """The owner's at-a-glance view: every account, how it was created, when
    the newest one arrived, and which store answered."""
    if not _admin_ok(key, token):
        return {"ok": False, "error": "Unauthorized"}
    base = admin_list(key, token=token)
    if not base.get("ok"):
        return base
    users = base.get("users", [])
    by_provider = {}
    for u in users:
        p = (u.get("oauth") or "email").lower() or "email"
        by_provider[p] = by_provider.get(p, 0) + 1
    newest = max([u.get("created") or 0 for u in users] or [0])
    signins = recent_signins(400)
    last_seen = {}
    for r in signins:
        e = (r.get("email") or "").lower()
        if e and e not in last_seen:
            last_seen[e] = r.get("ts")
    for u in users:
        e = (u.get("email") or "").lower()
        u["last_signin"] = last_seen.get(e) or u.get("last_signin")
    users.sort(key=lambda r: (r.get("last_signin") or r.get("created") or 0), reverse=True)
    return {"ok": True, "count": len(users), "by_provider": by_provider,
            "newest_created": newest, "store": store_mode(), "users": users,
            "signin_count": len(signins), "signins": signins}

def handle_auth(path, q):
    """Router for /api/auth/*  (signup | login | logout | me | oauth exchange)."""
    action = path.split("/")[-1]
    if "oauth" in path and action == "exchange":
        return oauth_exchange((q.get("code") or [""])[0])
    ip = (q.get("_ip") or [""])[0]
    ua = (q.get("_ua") or [""])[0]
    if action == "signup":
        return signup((q.get("email") or [""])[0], (q.get("password") or [""])[0],
                      (q.get("name") or [""])[0], (q.get("username") or [""])[0],
                      ip=ip, user_agent=ua)
    if action == "login":
        return login((q.get("email") or [""])[0], (q.get("password") or [""])[0],
                     ip=ip, user_agent=ua)
    if action == "set_password":
        return set_password((q.get("token") or [""])[0], (q.get("password") or [""])[0])
    if action == "handoff":
        return handoff_mint((q.get("token") or [""])[0])
    if action == "logout":
        return logout((q.get("token") or [""])[0])
    if action == "username":
        return set_username((q.get("token") or [""])[0], (q.get("username") or [""])[0])
    if action == "name":
        return set_name((q.get("token") or [""])[0], (q.get("name") or [""])[0])
    if action == "verify":
        return verify_signup((q.get("email") or [""])[0], (q.get("code") or [""])[0])
    if action == "resend":
        return resend_code((q.get("email") or [""])[0])
    if action == "providers":
        # Which doors the shell should draw. A button for a provider with no
        # client id configured only ever produces an error, so it is not offered.
        return {"ok": True, "email": True,
                "google": bool(os.environ.get("GOOGLE_CLIENT_ID", "").strip()),
                "microsoft": bool(_ms_client()[0])}
    if action == "purge_fakes":
        return admin_purge_fakes((q.get("key") or [""])[0], (q.get("token") or [""])[0],
                                 dry=(q.get("dry") or [""])[0].lower() in ("1", "true", "yes"))
    if action == "me":
        return me((q.get("token") or [""])[0])
    # SIGN-IN COUNTS. Every signup/login/oauth exchange has been recorded for a while,
    # but no route read it back, so "how many people are signing in" had no answer.
    # admin_overview() and the sign-in rows both already existed - they were simply
    # never reachable. Both require ADMIN_KEY or a live owner session: the counts
    # cover distinct email addresses, which is not public data.
    if action in ("admin", "overview"):
        return admin_overview((q.get("key") or [""])[0], (q.get("token") or [""])[0])
    # OWNER DASHBOARD. How many people are on the terminal right now, how many
    # use it over a week, which panels they open, and who is waiting on which
    # broker. Every one of these is a count of distinct accounts, so all four
    # go through _admin_ok: owner session or ADMIN_KEY, nothing else.
    if action == "pulse":
        return admin_pulse((q.get("key") or [""])[0], (q.get("token") or [""])[0])
    if action == "panels":
        return admin_panels((q.get("key") or [""])[0], (q.get("token") or [""])[0],
                            (q.get("days") or ["30"])[0])
    if action == "broker_requests":
        if not _admin_ok((q.get("key") or [""])[0], (q.get("token") or [""])[0]):
            return {"ok": False, "error": "Unauthorized"}
        try:
            import brokers as _bk
            return _bk.admin_requests()
        except Exception as e:
            return {"ok": False, "error": "brokers unavailable: %s" % str(e)[:60]}
    if action == "people":
        return admin_people((q.get("key") or [""])[0], (q.get("token") or [""])[0],
                            (q.get("days") or ["30"])[0], (q.get("limit") or ["300"])[0])
    if action == "panels_now":
        raw = (q.get("panels") or [""])[0]
        try:
            lst = json.loads(raw) if raw else []
        except Exception:
            lst = [x for x in str(raw).split(",") if x]
        if not isinstance(lst, list):
            lst = []
        return record_open_set((q.get("token") or [""])[0], lst)
    if action == "open_now":
        return admin_open((q.get("key") or [""])[0], (q.get("token") or [""])[0])
    if action == "panel_open":
        return record_panel((q.get("token") or [""])[0], (q.get("panel") or [""])[0],
                            (q.get("ex") or [""])[0])
    if action == "stats":
        # HOW MANY PEOPLE ARE SIGNING IN. Every signup, password login and oauth
        # exchange already writes a row through _record_signin, but no route ever read
        # those rows back, so the question had no answer. Counts come from the same
        # recent_signins() feed admin_overview uses, the sanctioned reader.
        if not _admin_ok((q.get("key") or [""])[0], (q.get("token") or [""])[0]):
            return {"ok": False, "error": "Unauthorized"}
        rows = recent_signins(1000)
        by_day = {}
        by_provider = {}
        accounts = set()
        for r in rows:
            ts = r.get("ts") or 0
            try:
                d = time.strftime("%Y-%m-%d", time.gmtime(int(ts)))
            except Exception:
                d = "unknown"
            by_day[d] = by_day.get(d, 0) + 1
            pv = (r.get("provider") or "email")
            by_provider[pv] = by_provider.get(pv, 0) + 1
            e = (r.get("email") or "").lower()
            if e:
                accounts.add(e)
        return {"ok": True, "total": len(rows), "accounts": len(accounts),
                "by_day": dict(sorted(by_day.items())), "by_provider": by_provider,
                "recent": rows[:25]}
    return {"ok": False, "error": "Unknown auth action"}
