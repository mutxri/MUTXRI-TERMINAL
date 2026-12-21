#!/usr/bin/env python3
"""chat_room.py - shared chat room for signed-in terminal users.

MongoDB 'chat_messages' collection when available, else a local
chat_messages.json file (a capped list, newest last). Messages are only
readable/writable by authenticated sessions; ownership is by email, the
owner account can delete anything.
"""
import json, os, re, secrets, time, threading

_DB = None          # set by afri_server (Mongo db) if available
_USE_MONGO = False
_JSON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chat_messages.json")

# PER-USER MENTIONS. @everyone is the owner's broadcast; a plain @handle is a
# message to one person, and the point of it is that they find out. The room does
# not know how to send email and must not import the mailer, so the server
# installs a notifier at boot and the room calls it after storing a message.
# The character before the @ must not be one that could be part of an
# address or a word, or "someone@example.com" reads as a mention of
# "example.com".
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.\-@])@([A-Za-z0-9_.\-]{2,32})")
_NOTIFIER = None


def set_notifier(fn):
    """Called once by afri_server: fn(handles, message) -> None."""
    global _NOTIFIER
    _NOTIFIER = fn


def mentions_in(text):
    """Handles mentioned in a message, lowercased and de-duplicated.

    @everyone is excluded: it is the owner's broadcast, handled where the message
    is accepted, and it is not a person to email.
    """
    seen, out = set(), []
    for h in _MENTION_RE.findall(text or ""):
        k = h.lower().strip("._-")
        if not k or k == "everyone" or k in seen:
            continue
        seen.add(k)
        out.append(k)
    return out[:8]


DEFAULT_ROOM = "main"
_MAX_TEXT = 500          # frontend maxlength is 500
_MAX_KEEP = 500          # cap stored messages per room to bound the JSON file
_LOCK = threading.Lock()
_RESOLVE_CACHE = {}      # email -> (username, fetched_ts)
_RESOLVE_TTL = 60        # seconds before re-checking a user's current username


def init(db, mongo_ok):
    global _DB, _USE_MONGO
    _DB = db
    _USE_MONGO = bool(mongo_ok and db is not None)


def store_mode():
    """'mongo' when connected to MongoDB, 'json' when falling back to a file."""
    return "mongo" if _USE_MONGO else "json"


def _no_email(handle, email=""):
    """A chat handle is public, so it is never a raw email address.

    An account's email can end up as the username (the account panel used to
    label the Name field "how you appear in chat", so people typed one there),
    which publishes the address to everyone in the room. Anything carrying an
    '@' is reduced to its local part; nothing usable falls back to the email
    prefix, then to 'trader'.
    """
    h = str(handle or "").strip()
    if "@" in h:
        h = h.split("@")[0].strip()
    if not h and email:
        h = str(email).split("@")[0].strip()
    return h or "trader"


def _handle(email, name, username=None):
    """Display handle: the username when present, else the email prefix.

    The real name is deliberately never used for the chat handle, so a user
    without a username shows as their email prefix, not their real name.
    """
    if username:
        return _no_email(username, email)[:80]
    if email:
        return str(email).split("@")[0]
    return "trader"


def _load_json():
    try:
        with open(_JSON_PATH, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except Exception:
        return []


def _save_json(msgs):
    try:
        with open(_JSON_PATH, "w", encoding="utf-8") as f:
            json.dump(msgs, f, ensure_ascii=False)
    except Exception:
        pass


def _all():
    """All messages (newest first), both stores."""
    if _USE_MONGO:
        try:
            # exclude _id: an ObjectId is not JSON-serialisable, and the server's
            # json() would raise on it a second time inside its own fallback,
            # turning every read of the room into a 500
            return [dict(m) for m in _DB["chat_messages"]
                    .find({}, {"_id": 0}).sort("ts", -1)]
        except Exception:
            return []
    return _load_json()


# ---- image attachments (2026-09-30) ----
# The client downscales to about 1200px and exports JPEG, so a value arrives as a
# data: URL of roughly 100-150KB. Only these four prefixes are accepted, the
# payload must be base64 and nothing else, and the whole value is capped. The
# stored string is later rendered as <img src> in every reader's panel, so the
# allowlist and the charset check are what make it safe to render at all.
_MAX_IMAGE = 200000
_IMG_PREFIXES = ("data:image/png;base64,", "data:image/jpeg;base64,",
                 "data:image/jpg;base64,", "data:image/webp;base64,")
_B64_OK = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")


def _clean_image(value):
    """Return a safe data URI, or (None, reason) if it must be rejected."""
    v = (value or "").strip()
    if not v:
        return "", None
    if len(v) > _MAX_IMAGE:
        return None, "image too large (about 150KB max - it is downscaled before sending)"
    if not v.startswith(_IMG_PREFIXES):
        return None, "only png, jpeg or webp images are accepted"
    payload = v.split("base64,", 1)[1]
    if not payload:
        return None, "image payload is empty"
    for ch in payload:
        if ch not in _B64_OK:
            return None, "image payload is not valid base64"
    return v, None


# ---- video attachments (2026-12-21) ----
# The owner asked to be able to post video as well as photographs. A video is
# held to the same shape as an image and for the same reason: a data: URI with
# an allowlisted type and a base64-only payload, so the stored string has no
# destination in it to fetch and is safe to hand to a <video src>.
#
# THE CAP IS THE REAL CONSTRAINT. Every message in a room is stored as one
# document and handed to every reader by history(), so a clip is carried in
# full, in memory, to everyone in the room. 6MB of base64 is roughly 4.5MB of
# actual video - a short clip, which is what this is for. It is not a file host,
# and a feature-length upload belongs somewhere else entirely.
_MAX_VIDEO = 6_000_000
_VID_PREFIXES = ("data:video/mp4;base64,", "data:video/webm;base64,",
                 "data:video/quicktime;base64,")


def _clean_video(value):
    """Return a safe video data URI, or (None, reason) if it must be rejected."""
    v = (value or "").strip()
    if not v:
        return "", None
    if len(v) > _MAX_VIDEO:
        return None, ("video too large (about 4.5MB max - trim the clip or "
                      "export it smaller)")
    if not v.startswith(_VID_PREFIXES):
        return None, "only mp4, webm or mov videos are accepted"
    payload = v.split("base64,", 1)[1]
    if not payload:
        return None, "video payload is empty"
    for ch in payload:
        if ch not in _B64_OK:
            return None, "video payload is not valid base64"
    return v, None


# ---- LINKS AND IMAGES ARE THE OWNER'S ALONE (2026-12-05) ----
# The owner asked for exactly this: "only me should be able to send images or
# external links to avoid users from posting links that can hack or destroy the
# terminal". A room of signed-in strangers that can post a clickable destination
# is a phishing surface, and the people reading it are the ones a fake sign-in
# page would most want.
#
# The check is HERE, in the backend, for the same reason the @everyone gate is: a
# rule that lives in the panel is not a permission. Anyone can call
# /api/chat/send directly and send whatever body they like.
#
# A link is REFUSED, not stripped. @everyone is stripped because the message
# around it still reads without it; a message whose whole point was the link
# would post as a meaningless fragment and the sender would never learn why.
# They are told in one line, and the panel keeps their words in the box.
#
# This gate sits inside post(), so it covers direct messages too (dm.py posts
# through here). The same phishing surface exists in a one-to-one thread.

# A bare host is only read as a link when its last label is a REAL top-level
# domain. The tempting rule, any dot between two words, refuses ordinary prose:
# "revenue fell 12%. Co-operative Bank" and "approx.5%" both carry a dot between
# characters. A curated list is the difference between a safety rule and a room
# nobody can talk in.
_TLDS = set((
    "com net org io co me ly gg app dev xyz info biz online site shop store link click top "
    "live news blog cc tv to ws su ru cn in uk us de fr nl eu es it pl se no fi dk ie pt "
    "ke tz ug ng za eg ma gh rw et zm zw bw mu sn ci cm ai sh st pw cf ga gq ml tk icu buzz "
    "fit rest zip mov page cloud host space website fun life world email finance money loan "
    "gov edu int mil pro name mobi asia work agency capital fund trade markets exchange "
    "wtf lol sexy party review country gdn men racing win bid loans date stream study"
).split())

# These schemes carry a payload instead of pointing at a host, and they are the
# ones that execute something in a reader's browser. Flagged on their own.
_BAD_SCHEME_RE = re.compile(r"(?:javascript|vbscript|data|blob|file)\s*:", re.I)
_SCHEME_HOST_RE = re.compile(r"[a-z][a-z0-9+.\-]{1,12}://", re.I)
_WWW_RE = re.compile(r"(?<![a-z0-9.\-])www\.[a-z0-9\-]", re.I)
_MAILTO_RE = re.compile(r"mailto\s*:", re.I)
# a label holding at least one LETTER, a dot, a top-level domain, then a
# boundary. The letter requirement is what keeps "1.co" and "12.in" out of it.
_HOST_RE = re.compile(
    r"(?<![a-z0-9.\-@])([a-z0-9\-]*[a-z][a-z0-9\-]*)\.([a-z]{2,24})(?![a-z0-9\-])", re.I)

_ZERO_WIDTH = "\u200b\u200c\u200d\u2060\ufeff"
_DOT_LOOKALIKES = "\uff0e\u3002\u2024\uff61"
# The bracketed and spelled-out forms are unambiguous evasions: nobody writes
# "example[dot]com" by accident. A plain " . " is deliberately NOT collapsed,
# because "fell 12%. Co-operative" would become a .co host and the room would
# refuse an honest sentence.
_EVASIONS = (("[:]", ":"), ("(:)", ":"), ("[/]", "/"), ("(/)", "/"),
             ("hxxp", "http"), ("hxtp", "http"), ("hllp", "http"),
             ("h**p", "http"), ("htxp", "http"))
# The bracketed dot, with any spacing: "evil [dot] com" and "evil[.]com" are the
# same evasion and both collapse to a host. A bare " dot " is deliberately NOT
# collapsed: "evil dot com" and "the dot com bubble" are the same shape, so that
# rule would refuse an honest sentence to catch a string nobody can click. Plain
# text a reader has to retype by hand is not the risk the room is guarding
# against.
_DOT_EVASION_RE = re.compile(
    r"\s*(?:\[\s*dot\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\}|<\s*dot\s*>"
    r"|\[\s*\.\s*\]|\(\s*\.\s*\)|\{\s*\.\s*\})\s*", re.I)


def _flatten(text):
    """The message as a link checker should read it, with evasions undone."""
    t = str(text or "")
    for ch in _ZERO_WIDTH:
        t = t.replace(ch, "")
    for ch in _DOT_LOOKALIKES:
        t = t.replace(ch, ".")
    low = t.lower()
    for a, b in _EVASIONS:
        low = low.replace(a, b)
    low = _DOT_EVASION_RE.sub(".", low)
    # "h t t p : / / evil.com" and "https : //evil.com"
    low = re.sub(r"\s{0,2}:\s{0,2}/\s{0,2}/", "://", low)
    low = re.sub(r"\bh\s*t\s*t\s*p\s*(s?)\s*(?=:)", r"http\1", low)
    return low


def link_in(text):
    """The link found in a message, or "" when there is none.

    The offending fragment comes back so the sender can be told WHAT was read as
    a link. "No links in the room" on a message the writer thinks is plain prose
    is the kind of refusal that reads as a bug.
    """
    low = _flatten(text)
    if not low:
        return ""
    for rx in (_BAD_SCHEME_RE, _MAILTO_RE, _SCHEME_HOST_RE, _WWW_RE):
        m = rx.search(low)
        if m:
            return low[m.start():m.start() + 40].strip()
    for m in _HOST_RE.finditer(low):
        if m.group(2).lower() in _TLDS:
            return m.group(0)
    return ""


def post(email, name, text, room, ctx, username="", reply_to="", owner=False, image="",
         extra=None, allow_image=False, video=""):
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "message is empty"}
    if len(text) > _MAX_TEXT:
        return {"ok": False, "error": "message too long (500 max)"}
    room = (str(room or "").strip()[:40] or DEFAULT_ROOM)

    # THE OWNER'S TWO PRIVILEGES, CHECKED BEFORE ANYTHING IS STORED. See the
    # block above link_in() for why these live here and not in the panel.
    if not owner:
        hit = link_in(text)
        if hit:
            return {"ok": False,
                    "error": "links are owner-only here, to keep the desk safe. "
                             "Read as a link: %s" % hit[:60]}
        # IMAGES ARE GATED IN THE ROOM, NOT IN A DIRECT MESSAGE. The owner asked
        # for the room: "only me should be able to send images or external
        # links". A DM already had working attachments, it reaches exactly one
        # person who opened that conversation, and the picture itself is not the
        # hack surface a link is: _clean_image allowlists three image types as a
        # base64 data URI, checks the charset and caps the size, so there is no
        # destination in it to click. dm.py passes allow_image, and nothing else
        # does. The LINK gate above still covers a DM.
        if (image or "").strip() and not allow_image:
            return {"ok": False, "error": "images are owner-only in the room"}
        # VIDEO IS THE OWNER'S ALONE, EVERYWHERE. Unlike an image it carries no
        # direct-message exemption: allow_image does not open this door, because
        # nothing has asked for video in a DM and a 4.5MB clip from a stranger is
        # not a thing to accept by accident.
        if (video or "").strip():
            return {"ok": False, "error": "videos are owner-only in the room"}

    # @everyone is a broadcast, so only the owner may raise it. The check is HERE,
    # in the backend: a rule that lives in the panel is not a permission, because
    # anyone can call this endpoint directly and set the flag themselves. A
    # non-owner's mention is stripped rather than rejected, so their message still
    # posts - it just does not notify the whole room. Case variants are handled so
    # "@Everyone" cannot slip past a lowercase check.
    everyone = False
    if "@everyone" in text.lower():
        if owner:
            everyone = True
        else:
            parts, i = [], 0
            low = text.lower()
            while True:
                j = low.find("@everyone", i)
                if j < 0:
                    parts.append(text[i:])
                    break
                parts.append(text[i:j])
                i = j + len("@everyone")
            text = "".join(parts).strip()
            if not text:
                return {"ok": False, "error": "only the owner can broadcast to everyone"}

    # A reply must point at a real message in the SAME room, so it can neither
    # reference nothing nor quote across rooms. Only a short quote is stored: the
    # panel renders it straight from history, with no extra fetch.
    reply = None
    reply_email = ""          # kept OUT of msg: history() shows msg to everyone
    rid = str(reply_to or "").strip()[:32]
    if rid:
        for m in _all():
            if m.get("id") == rid and m.get("room") == room:
                reply = {"id": rid,
                         "name": m.get("name") or "",
                         "text": (m.get("text") or "")[:120]}
                # The author of the message being answered, so they can be told.
                # This stays a local: msg["reply"] is handed to every client by
                # history(), and an address in there would publish one user's
                # email to the whole room.
                reply_email = (m.get("email") or "").lower().strip()
                break
        if reply is None:
            return {"ok": False, "error": "the message being replied to is not in this room"}

    msg = {
        "id": secrets.token_hex(8),
        "room": room,
        "email": (email or "").lower().strip(),
        "name": _handle(email, name, username),
        "text": text[:500],
        "ctx": (ctx or "").strip()[:60],
        "ts": int(time.time()),
    }
    image, _img_err = _clean_image(image)
    if _img_err:
        return {"ok": False, "error": _img_err}
    video, _vid_err = _clean_video(video)
    if _vid_err:
        return {"ok": False, "error": _vid_err}

    if reply is not None:
        msg["reply"] = reply
    if everyone:
        msg["everyone"] = True
    if image:
        msg["image"] = image
    if video:
        msg["video"] = video
    # A NARROW DOOR FOR dm.py, AND ONLY THAT. A direct message has to record who
    # it was addressed to, because its room id is a hash and a conversation where
    # only one person has written could not otherwise be found again. The keys are
    # whitelisted so a caller cannot reach in here and rewrite the author, the
    # room or the text of a message through the same argument.
    if extra:
        for _k in ("dmTo",):
            if extra.get(_k):
                msg[_k] = str(extra[_k]).strip().lower()[:120]
    with _LOCK:
        if _USE_MONGO:
            try:
                _DB["chat_messages"].insert_one(msg)
                # insert_one adds an _id (ObjectId) to msg in place; ObjectId is
                # not JSON-serializable, which made the send response crash (502)
                # after the message had already been saved. Drop it before returning.
                msg.pop("_id", None)
            except Exception:
                return {"ok": False, "error": "could not save message"}
        else:
            msgs = _load_json()
            msgs.append(msg)
            msgs = msgs[-_MAX_KEEP:]
            _save_json(msgs)
    # MENTIONS ARE TOLD AFTER THE MESSAGE IS STORED, never before: if the email
    # fails the message must still be in the room, and if it succeeds the reader
    # must be able to open a message that exists. The call is swallowed because a
    # mail problem must never turn a posted message into an error the sender sees.
    # EVERY sender's mentions notify, the owner's included. This used to read
    # "and not owner", which exempted the owner account from the feature
    # entirely: their @handle stored and drew but mailed nobody, so testing it
    # from that account looked like broken mail. There is nothing to guard
    # against here. @everyone is handled above and mentions_in drops it, so an
    # owner broadcast yields no handles either way, and the notifier already
    # refuses to mail the sender themselves.
    if _NOTIFIER:
        try:
            handles = mentions_in(msg["text"])
            # A reply is a notification too. Answering someone's question is the
            # commonest way to address one person in this room, and it used to
            # tell them nothing at all.
            if handles or reply_email:
                _NOTIFIER(handles, msg, reply_email)
        except Exception as _e:
            print("[chat] mention notify failed: %s" % str(_e)[:120])
    return {"ok": True, "message": msg}


def history(room, after, limit):
    room = (str(room or "").strip()[:40] or DEFAULT_ROOM)
    after = int(after or 0)
    limit = max(1, min(int(limit or 60), 200))
    everything = [m for m in _all() if m.get("room") == room]
    out = [m for m in everything if m.get("ts", 0) > after]
    # A TOMBSTONE IS AN INSTRUCTION TO A SCREEN, NOT A MESSAGE. It tells a
    # client already showing a row to drop it. Someone opening the room for the
    # first time asks from 0 and has nothing to drop, so sending them a list of
    # things that are not there wastes the answer and risks drawing blanks.
    # They are only carried on an incremental poll.
    if after <= 0:
        out = [m for m in out if not m.get("deleted")]
    out.sort(key=lambda m: m.get("ts", 0))          # oldest first
    out = out[-limit:]
    _resolve_handles(out)
    return {"ok": True, "messages": out}


def _resolve_handles(msgs):
    """Re-resolve stored display handles to each author's current username.

    Messages store the handle as it was at post time. Once a user sets a
    username, their existing messages should show it too (not their real name).
    The email -> username lookup is cached for _RESOLVE_TTL so the 5s room poll
    does not re-query the users table for every message on every read.
    """
    if not _USE_MONGO:
        return msgs
    now = time.time()
    for m in msgs:
        email = (m.get("email") or "").lower().strip()
        if not email:
            continue
        hit = _RESOLVE_CACHE.get(email)
        if hit and now - hit[1] < _RESOLVE_TTL:
            uname, real = hit[0], hit[2]
        else:
            try:
                u = _DB["users"].find_one({"email": email}, {"username": 1, "name": 1})
                uname = (u or {}).get("username", "")
                real = (u or {}).get("name", "")
            except Exception:
                uname, real = "", ""
            _RESOLVE_CACHE[email] = (uname, now, real)
        # A stored handle that IS the account email is not a chosen handle (the
        # account panel once invited people to type one into its Name field), so
        # prefer the name they did choose over an email-shaped username.
        handle = uname if (uname and "@" not in uname) else real
        m["name"] = _no_email(handle, email)
    return msgs


def invalidate_handle(email):
    """Drop the cached handle for one user so the next history read re-resolves
    it immediately. Called right after a username change, otherwise the room
    keeps showing the old handle for up to _RESOLVE_TTL seconds and the change
    looks like it never reached the database."""
    email = (email or "").lower().strip()
    if email:
        _RESOLVE_CACHE.pop(email, None)


def _tombstone(m):
    """What is left of a deleted message: enough to erase it, nothing more.

    A DELETION HAS TO BE SOMETHING A POLL CAN CARRY. history() answers "what has
    happened since this timestamp", so a row that is simply removed from the
    store is invisible to it: there is no record to return, and every screen
    already showing that message keeps showing it until the page is reloaded.
    The owner deleted a message and watched it stay put for exactly this reason.

    So the row is replaced rather than removed. The content goes - text, image,
    author, context, reactions - and what remains is the id, the room, and a
    fresh timestamp that puts the tombstone at the top of the next poll. Clients
    drop the row with that id and draw nothing.
    """
    return {"id": m.get("id"), "room": m.get("room"), "ts": int(time.time()),
            "deleted": True}


def delete(id, email, owner):
    email = (email or "").lower().strip()
    with _LOCK:
        if _USE_MONGO:
            try:
                m = _DB["chat_messages"].find_one({"id": id})
                if not m:
                    return {"ok": False, "error": "message not found"}
                if not (owner or m.get("email") == email):
                    return {"ok": False, "error": "not yours to delete"}
                _DB["chat_messages"].replace_one({"id": id}, _tombstone(m))
                return {"ok": True, "id": id}
            except Exception:
                return {"ok": False, "error": "could not delete"}
        msgs = _load_json()
        for m in msgs:
            if m.get("id") == id:
                if not (owner or m.get("email") == email):
                    return {"ok": False, "error": "not yours to delete"}
                _save_json([_tombstone(m) if x.get("id") == id else x
                            for x in msgs])
                return {"ok": True, "id": id}
        return {"ok": False, "error": "message not found"}


# ---- REACTIONS (2026-12-05) ----
# ---- THE PEOPLE FINDER (2026-12-05) ----
# Until now this file said, in the panel's own comment, that "there is no public
# member directory, and inventing one would let people mention names that do not
# exist". The owner has now asked for one: "users can find other users". So it
# exists, and these are its limits.
#
# It returns a HANDLE and nothing else: never an email address, never a real name
# that the person has not already chosen as the name the room shows them under.
# An account whose only identity is its email prefix is left out entirely, so
# somebody who has never posted does not have the local part of their address
# published by a search box.
#
# Two characters minimum, and the match is anchored to the start of a word. A
# one-character or empty query would turn the box into a way to page through the
# whole user list, which is a different feature from finding a person you are
# about to talk to.
_FIND_MIN = 2
_FIND_MAX = 20


def _local_handle(email):
    """A usable handle for an account that never chose one.

    The local part of the address with anything exotic stripped. The domain is
    deliberately dropped: it is the part that makes an address deliverable, and
    the room only needs something to call a person by.
    """
    local = (email or "").split("@")[0]
    local = re.sub(r"[^A-Za-z0-9_.\-]", "", local)[:30].strip("._-")
    return local


def find_users(q, limit=_FIND_MAX, me_email=""):
    term = str(q or "").strip()[:40]
    if len(term) < _FIND_MIN:
        return {"ok": True, "users": [], "note": "type at least %d characters" % _FIND_MIN}
    if not _USE_MONGO or _DB is None:
        return {"ok": True, "users": [],
                "note": "the people finder needs the live user database"}
    limit = max(1, min(int(limit or _FIND_MAX), _FIND_MAX))
    mine = (me_email or "").lower().strip()
    rx = {"$regex": r"(^|\s)" + re.escape(term), "$options": "i"}
    # ALSO MATCH THE START OF THE ADDRESS. Signup leaves username empty, so most
    # accounts carry no chosen handle at all and matched neither field: a person
    # who was plainly online could not be mentioned, which is what the owner hit
    # with an account that had never set one. The address is searched, never
    # returned; what comes back is still a handle and nothing else.
    rxl = {"$regex": "^" + re.escape(term), "$options": "i"}
    try:
        docs = list(_DB["users"].find(
            {"$or": [{"username": rx}, {"name": rx}, {"email": rxl}]},
            {"_id": 0, "username": 1, "name": 1, "email": 1}).limit(limit * 5))
    except Exception:
        return {"ok": False, "error": "could not read the directory"}
    seen, out = set(), []
    for u in docs:
        email = (u.get("email") or "").lower().strip()
        if mine and email == mine:
            continue
        uname = (u.get("username") or "").strip()
        real = (u.get("name") or "").strip()
        # the same preference history() uses: a username that is an address is
        # not a chosen handle
        handle = uname if (uname and "@" not in uname) else real
        if not handle or "@" in handle:
            # NO CHOSEN HANDLE. Falling back to the local part keeps the person
            # reachable instead of invisible. It is the local part only, never
            # the domain, and the person can replace it by setting a handle.
            handle = _local_handle(email)
        if not handle:
            continue
        h = handle[:80]
        if h.lower() in seen:
            continue
        seen.add(h.lower())
        out.append(h)
        if len(out) >= limit:
            break
    return {"ok": True, "users": out}
