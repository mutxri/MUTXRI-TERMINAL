#!/usr/bin/env python3
"""push_pro_data.py - send the built Pro data to the live server's database.

pro_data/ is deliberately not part of the static site: it is the paid product,
and GitHub Pages serves everything it holds to anyone who asks. The backend
keeps it in Mongo instead and hands a file over only to a Pro session.

Which left a gap. build_valuation.py writes pro_data/ on this machine, and
nothing carried it to the server, so a rebuild changed nothing a subscriber
could see. This is that missing step.

    python push_pro_data.py                 # everything under pro_data/
    python push_pro_data.py --what valuation
    python push_pro_data.py --dry           # say what would go, send nothing

The ingest key is read from secrets_local.json and never printed. The server
takes at most 12MB in one request, so files go in batches under that.
"""
import argparse
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
PRO = os.path.join(ROOT, "pro_data")
API = os.environ.get("MUTXRI_API") or "https://mutxri-terminal.onrender.com"
LIMIT = 10 * 1024 * 1024          # under the server's 12MB, with room for the envelope
UA = "mutxri-pro-ingest/1.0"


def key():
    p = os.path.join(ROOT, "secrets_local.json")
    try:
        k = (json.load(io.open(p, encoding="utf-8")) or {}).get("pro_ingest_key")
    except Exception:
        k = None
    if not k:
        sys.exit("no pro_ingest_key in secrets_local.json")
    return k


def collect(what):
    """{'valuation/NSE_SCOM.json': {...}} for every readable file under pro_data."""
    out, bad = {}, []
    base = os.path.join(PRO, what) if what else PRO
    for dirpath, _dirs, files in os.walk(base):
        for f in sorted(files):
            if not f.endswith(".json"):
                continue
            full = os.path.join(dirpath, f)
            rel = os.path.relpath(full, PRO).replace(os.sep, "/")
            try:
                out[rel] = json.load(io.open(full, encoding="utf-8"))
            except Exception as e:
                bad.append("%s (%s)" % (rel, str(e)[:40]))
    return out, bad


def batches(files):
    """Groups whose encoded size stays under LIMIT. A single file over the
    limit is sent alone and left to the server to accept or refuse: splitting
    one document would store half a valuation, which is worse than a clear no."""
    cur, size = {}, 0
    for path, body in files.items():
        n = len(json.dumps({path: body}).encode("utf-8"))
        if cur and size + n > LIMIT:
            yield cur
            cur, size = {}, 0
        cur[path] = body
        size += n
    if cur:
        yield cur


def send(k, files):
    # The key travels in a header, not in the body: afri_server.py reads
    # X-Pro-Ingest-Key and passes only data["files"] on to pro_plans.ingest.
    # A key in the body is simply ignored, which reads as "Unauthorized".
    req = urllib.request.Request(
        API.rstrip("/") + "/api/pro/ingest",
        data=json.dumps({"files": files}).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": UA,
                 "X-Pro-Ingest-Key": k},
        method="POST")
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--what", default="", help="a subfolder of pro_data, e.g. valuation")
    ap.add_argument("--dry", action="store_true", help="report only, send nothing")
    a = ap.parse_args()

    files, bad = collect(a.what)
    if bad:
        print("unreadable, not sent:")
        for b in bad[:10]:
            print("   ", b)
    if not files:
        sys.exit("nothing to send under pro_data/%s" % (a.what or ""))

    mb = len(json.dumps(files).encode("utf-8")) / 1e6
    groups = list(batches(files))
    print("%d files, %.1fMB, %d request(s) -> %s" % (len(files), mb, len(groups), API))
    if a.dry:
        print("dry run, nothing sent")
        return

    k = key()
    stored = 0
    for i, g in enumerate(groups, 1):
        for attempt in (1, 2, 3):
            try:
                res = send(k, g)
                break
            except urllib.error.HTTPError as e:
                # the body carries the server's own reason; the key is not in it
                print("  batch %d/%d HTTP %s: %s" % (i, len(groups), e.code,
                                                     e.read()[:160].decode("utf-8", "replace")))
                sys.exit(1)
            except Exception as e:
                if attempt == 3:
                    sys.exit("  batch %d/%d failed: %s" % (i, len(groups), str(e)[:120]))
                print("  batch %d/%d retry %d after %s" % (i, len(groups), attempt, str(e)[:60]))
                time.sleep(4 * attempt)
        if not res.get("ok"):
            sys.exit("  batch %d/%d refused: %s" % (i, len(groups), res.get("error")))
        stored += res.get("stored", 0)
        if res.get("rejected"):
            print("  batch %d rejected %d path(s): %s"
                  % (i, len(res["rejected"]), ", ".join(res["rejected"][:5])))
        print("  batch %d/%d stored %d" % (i, len(groups), res.get("stored", 0)))
    print("stored %d of %d" % (stored, len(files)))


if __name__ == "__main__":
    main()
