#!/usr/bin/env python3
"""push_backend.py - push hardened backend files to the backend branch.

GUARD: refuses to push anything that reintroduces scrapped features
(welcome/sign-in emails, login attempt log, GitHub OAuth) - these were
deliberately removed 2026-09-03 per user instruction.
"""
import urllib.request, urllib.error, json, base64, os, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gh_cred

# A failed push must be LOUD, exactly as in push_single_commit.py: exit non-zero
# AND leave _push_failed.txt at the repo root for a human to see, so a rejected
# backend push cannot look like success from a scheduled task's exit code.
FAIL_SENTINEL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_push_failed.txt")


def _fail(msg, code=1):
    print("PUSH FAILED: " + msg, flush=True)
    try:
        with open(FAIL_SENTINEL, "w", encoding="utf-8") as fh:
            fh.write("%s  PUSH FAILED: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass
    sys.exit(code)


# The stored PAT in secrets_local.json is REJECTED by GitHub (HTTP 401 "Bad
# credentials"); only the git credential helper holds a working token. Resolve
# the LIVE credential the same way every other push path does - the helper
# first - instead of trusting the stored one, or this path dies at the final step.
try:
    gh_token = gh_cred.resolve()
except SystemExit as _ce:
    _fail(str(_ce))
REPO = "mutxri/MUTXRI-TERMINAL"
BR = "backend"

# Content that must NEVER come back on the backend branch
BANNED_TOKENS = ["signin_notify", "login_log", "notify_signin",
                 'provider == "github"', "GITHUB_CLIENT_ID"]

def raw(path, method="GET", data=None):
    url = f"https://api.github.com/repos/{REPO}/{path}"
    req = urllib.request.Request(url, method=method,
                                 data=json.dumps(data).encode() if data else None)
    req.add_header("Authorization", f"Bearer {gh_token}")
    req.add_header("Accept", "application/vnd.github+json")
    try:
        r = urllib.request.urlopen(req, timeout=60)
        return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")[:200]

files = {
    "afri_server.py": r"D:\mutxri-terminal\backend_render\afri_server.py",
    "auth_api.py": r"D:\mutxri-terminal\backend_render\auth_api.py",
    "chat_room.py": r"D:\mutxri-terminal\backend_render\chat_room.py",
    "admin.html": r"D:\mutxri-terminal\backend_render\admin.html",
    # auth_api imports this classifier at module load; if it is not deployed the
    # import fails and the fake-address guard silently becomes a no-op, which is
    # worse than not having it.
    "cleanup_fakes.py": r"D:\mutxri-terminal\backend_render\cleanup_fakes.py",
    # The paper order record: afri_server imports paper_mail inside the route and
    # paper_mail imports paper_pdf. Both must travel with the server for the same
    # reason cleanup_fakes.py does - a missing module here does not fail loudly at
    # start up, it fails on the first reader who asks for a record.
    "paper_mail.py": r"D:\mutxri-terminal\backend_render\paper_mail.py",
    "paper_pdf.py": r"D:\mutxri-terminal\backend_render\paper_pdf.py",
    # Direct messages. afri_server imports dm inside the route and dm imports
    # chat_room and auth_api, both of which are already here. Without it the
    # route answers "dm error: No module named 'dm'" to every caller.
    "dm.py": r"D:\mutxri-terminal\backend_render\dm.py",
    # The NEWS panel's live wire: afri_server imports it at start-up and serves
    # /api/news/live from it.
    "live_news.py": r"D:\mutxri-terminal\backend_render\live_news.py",
}
for rel, local in files.items():
    content = open(local, "rb").read()
    text = content.decode("utf-8", "replace")
    for tok in BANNED_TOKENS:
        if tok in text:
            _fail("%s contains banned token '%s' - refusing to push. Scrapped "
                  "features must not be reintroduced; remove it first." % (rel, tok))
    st, out = raw(f"contents/{rel}?ref=backend")
    data = {"message": "Backend update (auth/persistence)",
            "content": base64.b64encode(content).decode(),
            "branch": BR, "sha": out["sha"] if st == 200 else None}
    st2, out2 = raw("contents/" + rel, "PUT", data)
    print(f"{rel}: push {st2} ({len(content)} bytes)")
    if st2 not in (200, 201):
        _fail("push_backend.py could not push %s to the backend branch "
              "(%s): %s" % (rel, st2, str(out2)[:160]))
