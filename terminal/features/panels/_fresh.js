/* _fresh.js - read static_data at the version being served, never a stale copy.
 *
 * WHY THIS EXISTS. The shell stamps its own reads, but a panel is a document of its
 * own and does its own fetching, so the shell's wrapper never reached it. On
 * 2026-11-24 two FOCUS windows were opened with the identical URL
 * (ex=NSE&sym=QMRT) and answered differently: one painted QMRT 7.98 +3.10%, the
 * other said "NOT IN THE SNAPSHOT - Not carried by the NSE market snapshot",
 * because its market_NSE.json came out of the browser cache from before the
 * security was on the board. A panel that disagrees with the board beside it is
 * worse than a panel that is empty, because nothing on screen says which one is
 * old.
 *
 * WHAT IT STAMPS WITH, AND WHY THAT CHANGED (2026-12-05).
 *
 * It used to stamp every read with Date.now() and send it no-store. That did
 * stop the stale read, and it also made the terminal slow to load, because the
 * stamp was taken PER DOCUMENT: every panel iframe minted its own, so six panels
 * opening on one load pulled six separate copies of market_NSE.json over the
 * network, and no-store meant the browser could not even revalidate, let alone
 * answer from cache. Measured on the live site, one terminal load made about
 * five hundred requests, with market_NSE.json fetched four times under four
 * different ?fr= values and _fresh.js, mx_chart_tools.js, nse_heatmap_charts.js
 * and nse_ir_adapter.js each fetched four or more times. It also quietly
 * defeated the build-stamped cache buster that assemble_deploy.py injects into
 * every page's <head>: that one appends ?v=<build>, which is stable for a build
 * and therefore cacheable, but this wrapper runs outside it and got there first,
 * so the inner wrapper saw a query string already present and left it alone.
 *
 * The stamp is now THE BUILD, read off this script's own src (assemble stamps
 * every same-site <script src> with ?v=<build>), falling back to the page's own
 * ?v= and only then to Date.now().
 *
 * That is faster AND more correct, not a trade between them:
 *
 *   - Every panel, and every re-read inside a panel, now asks for the IDENTICAL
 *     url, so the second and later reads come from the browser cache. The first
 *     one is the only network trip.
 *   - A build id is a stronger guarantee than a timestamp. Date.now() only
 *     promised a fresh DOWNLOAD; it never promised the bytes were the deployed
 *     version. ?v=<build> changes the url the moment a new build ships, and
 *     assemble_deploy.py mints a new build stamp on EVERY assemble, which is
 *     every data refresh. So nothing stale can survive a publish.
 *   - The 2026-11-24 defect stays fixed, which was the point. Two FOCUS panels
 *     open at the same moment now read market_NSE.json at the same build, so
 *     they cannot disagree. Under the old scheme they read it at two different
 *     instants, which is a weaker promise than it looks.
 *   - no-store is gone with it. The url carries the version, so the url is the
 *     cache key and caching is the correct behaviour rather than a hazard.
 *
 * Both request paths are covered, fetch and XMLHttpRequest, because panels use
 * both. A panel may still set an explicit query string of its own; a URL that
 * already carries one is left exactly as it is.
 */
(function () {
  if (typeof window === "undefined") return;
  if (window.__mtFreshReads) return;
  window.__mtFreshReads = true;

  // The build being served. assemble_deploy.py stamps every same-site
  // <script src> without a query as ?v=<build>, so this script's own url
  // carries it; in the local build, where nothing is stamped, both lookups miss
  // and the old per-load behaviour is kept so a developer still never reads a
  // stale file.
  var STAMP = (function () {
    var m;
    try {
      var s = document.currentScript;
      if (!s) {
        var a = document.getElementsByTagName("script");
        for (var i = a.length - 1; i >= 0; i--) {
          if (a[i].src && a[i].src.indexOf("_fresh.js") > -1) { s = a[i]; break; }
        }
      }
      if (s && s.src) {
        m = /[?&]v=([^&#]+)/.exec(s.src);
        if (m) return m[1];
      }
    } catch (e) {}
    try {
      m = /[?&]v=([^&#]+)/.exec(window.location.search);
      if (m) return m[1];
    } catch (e) {}
    return String(Date.now());
  })();
  window.__mtBuildStamp = STAMP;

  function isData(u) {
    return typeof u === "string" && u.indexOf("static_data/") > -1;
  }
  function stamped(u) {
    if (!isData(u)) return u;
    if (u.indexOf("?") > -1) return u;      // the panel set its own query string
    if (u.indexOf("#") > -1) return u;      // a fragment is not ours to disturb
    return u + "?v=" + STAMP;
  }

  // --- fetch ---
  if (window.fetch && !window.fetch.__mtWrapped) {
    var _fetch = window.fetch.bind(window);

    // ONE NETWORK TRIP PER FILE IN FLIGHT. Panels fetch the same file from more
    // than one place at once: mx_focus.html calls get(market_<EX>.json) from
    // three sites and two of them fire together, so the panel pulled the board
    // twice on every open, concurrently, under the same stamp. The http cache
    // cannot help there, because neither request has returned yet when the
    // other starts. So an identical plain GET that is already in flight is
    // joined rather than repeated.
    //
    // A Response body can be read once, so what is shared is the PROMISE and
    // each caller is handed a clone. The entry is dropped as soon as the
    // request settles, which keeps this a de-duplicator and not a cache: a
    // later read still goes out, and is then answered by the http cache under
    // the build-stamped url. Only plain GETs are joined - anything carrying an
    // init with a method, a body, headers or a signal is passed straight
    // through, because those are not interchangeable with each other.
    var inflight = {};
    var plainGet = function (init) {
      if (!init) return true;
      for (var k in init) if (Object.prototype.hasOwnProperty.call(init, k)) {
        if (k === "method" && String(init[k]).toUpperCase() !== "GET") return false;
        if (k !== "method") return false;
      }
      return true;
    };

    var wrapped = function (input, init) {
      try {
        if (typeof input === "string") {
          var u = stamped(input);
          // No cache override. The url carries the build, so a cached answer is
          // an answer at the right version by construction.
          if (u !== input) {
            if (!plainGet(init)) return _fetch(u, init);
            var p = inflight[u];
            if (!p) {
              p = _fetch(u, init);
              inflight[u] = p;
              var drop = function () { delete inflight[u]; };
              p.then(drop, drop);
            }
            return p.then(function (r) { return r.clone(); });
          }
        }
      } catch (e) {}
      return _fetch(input, init);
    };
    wrapped.__mtWrapped = true;
    // the shell's live wire lays the moving prices over any board this panel reads
    // (looked for at each read: this frame can load before the shell has finished)
    var over = null;
    window.fetch = function (input, init) {
      if (!over) try { if (window.parent !== window && window.parent.MXLive) over = window.parent.MXLive.wrap(wrapped, window); } catch (e) {}
      return (over || wrapped)(input, init);
    };
    window.fetch.__mtWrapped = true;
  }

  // --- XMLHttpRequest ---
  try {
    var _open = XMLHttpRequest.prototype.open;
    XMLHttpRequest.prototype.open = function (method, url) {
      var args = Array.prototype.slice.call(arguments);
      try { args[1] = stamped(url); } catch (e) {}
      return _open.apply(this, args);
    };
  } catch (e) {}
})();

/* ---- the browser's scrollbar is not part of this terminal ------------------
 * A panel is its own document, so the shell cannot style what appears inside
 * it: each panel has to hide its own scrollbar, and the ones that forgot drew
 * a white OS scrollbar down the side of a black panel.
 *
 * Every panel's stylesheet now carries the rule, which is where it belongs: it
 * applies on the first paint, with no flash. This is the backstop, so a panel
 * added later cannot reintroduce the white bar by forgetting one line. It only
 * writes the rule when the document does not already have it, and it appends
 * LAST so a panel that deliberately styles its own scrollbar still wins.
 *
 * Nothing about scrolling changes. scrollbar-width:none hides the bar; the
 * wheel, the trackpad, the keyboard and programmatic scrolling all still work.
 */
(function () {
  try {
    var ID = "_mx_noscrollbar";
    if (document.getElementById(ID)) return;
    var put = function () {
      if (document.getElementById(ID)) return;
      var head = document.head || document.documentElement;
      if (!head) return;
      var st = document.createElement("style");
      st.id = ID;
      st.textContent =
        "html{color-scheme:dark;scrollbar-width:none}" +
        "*{scrollbar-width:none}" +
        "::-webkit-scrollbar{width:0;height:0}" +
        "*::-webkit-scrollbar{width:0;height:0}";
      head.appendChild(st);
    };
    put();
    if (document.readyState === "loading")
      document.addEventListener("DOMContentLoaded", put, { once: true });
  } catch (e) {}
})();

/* ---------------------------------------------------------------------------
 * MXQuotes - ONE place that knows where a price comes from.
 *
 * WHY THIS EXISTS. Four panels had each grown their own private copy of a
 * mxSnapshot() helper (ALERTS, QM, MOST, SECF), FOCUS had no live read at all,
 * and every one of them described its own source differently. That is four
 * answers to the single most important question the terminal is asked: how old
 * is this price. It is also why a live feed could not simply be switched on -
 * it would have had to be switched on five times, in five slightly different
 * shapes, and any one of them missed would have gone on quietly serving the
 * published board while the panel beside it moved.
 *
 * THE CACHE PROBLEM THIS HAD TO SOLVE FIRST. The wrapper above stamps every
 * static_data read with ?v=<build>, which is deliberate and correct: it makes
 * the url stable so repeat reads are served from cache, and it changes on every
 * publish so nothing stale survives one. But a POLL is the one read where that
 * is exactly wrong. A panel left open holds the build stamp it loaded with, so
 * every poll asks for a url the browser already has an answer for, and is
 * served that answer for as long as the window stays open. A sixty second timer
 * against a cached url is not a refresh, it is a timer. So the poll carries its
 * own time stamp, which the wrapper leaves alone because the url already has a
 * query string, and asks for it no-store.
 *
 * WHAT COUNTS AS LIVE. Not "the request succeeded". Every route here can be
 * served the published board, and the board is stamped with the session it was
 * built from, so a payload that stamps itself is a SNAPSHOT and says so, with
 * its own as-of. Only an unstamped payload from a configured live endpoint may
 * call itself live. Today there is no such endpoint: /api/parity/ is refused
 * off a development host and is not implemented on the backend at all, so in
 * production every caller here resolves to the board and every panel says
 * SNAPSHOT.
 *
 * The licensed feed arrives through the shell (mx_live.js): it polls once for the
 * whole desk, and this module lays its rows over the board. When the feed stops,
 * the next read is the board again.
 */
(function () {
  if (window.MXQuotes) return;

  // Set this to a url and every subscribing panel goes live. It is read at
  // call time, not captured, so the shell may set it after the panels load.
  if (!("MX_LIVE_QUOTES" in window)) window.MX_LIVE_QUOTES = null;

  var BOARD = "../../static_data/market_";
  var POLL_MS = 20000;        // how often a live source is asked
  var BOARD_MS = 60000;       // how often the published board is re-read
  var feeds = {};             // ex -> {subs, timer, last, inflight}
  var held = {};              // ex -> the board last read, for a minute

  function devHost() {
    var h = location.hostname;
    return h === "localhost" || h === "127.0.0.1" || h === "[::1]" ||
           /\.localhost$/.test(h) || /\.test$/.test(h);
  }

  function getJSON(u, bust) {
    var url = u + (u.indexOf("?") < 0 ? "?" : "&") + "t=" + Date.now();
    return fetch(bust ? url : u, bust ? { cache: "no-store" } : undefined)
      .then(function (r) {
        if (!r.ok) throw new Error(r.status + " " + u.split("/").pop());
        var ct = (r.headers.get("content-type") || "").toLowerCase();
        if (ct.indexOf("json") < 0) throw new Error("not JSON: " + u.split("/").pop());
        return r.json();
      });
  }

  // The board stamps itself with the session it was built from. That stamp is
  // what makes it a snapshot rather than a feed, so it is carried through and
  // never discarded.
  function stampOf(d) {
    if (!d) return null;
    return d.asOf || d.as_of || d.asof || d.generated || d.updated || null;
  }

  function wire() { try { return window.parent !== window && window.parent.MXLive || null; } catch (e) { return null; } }

  function fetchOnce(ex) {
    var w = wire();
    if (w) {
      w.need(ex);
      var h = held[ex];
      if (!h || Date.now() - h.at > 55000) {      // the board is asked once a minute, the prices ride on top of it
        h = held[ex] = { at: Date.now(), p: getJSON(BOARD + encodeURIComponent(ex) + ".json?raw=1", true) };
        h.p["catch"](function () { delete held[ex]; });
      }
      return h.p.then(function (b) {
        b = b || {}; b.stocks = b.stocks || []; b.__source = "board";
        if (feeds[ex]) feeds[ex].board = b;
        return w.overlay(ex, b);
      });
    }
    var live = window.MX_LIVE_QUOTES;
    var board = BOARD + encodeURIComponent(ex) + ".json";
    var p;
    if (live) {
      var u = String(live).replace(/\{ex\}/gi, encodeURIComponent(ex));
      if (u === String(live)) u += (u.indexOf("?") < 0 ? "?" : "&") + "ex=" + encodeURIComponent(ex);
      p = getJSON(u, true).then(function (d) {
        d = d || {};
        d.stocks = d.stocks || d.rows || [];
        // a live endpoint that hands back a stamped payload is handing back the
        // board, and is reported as the board
        d.__source = stampOf(d) ? "board" : "live";
        return d;
      })["catch"](function () { return null; });
    } else if (devHost()) {
      p = getJSON("/api/parity/snapshot?ex=" + encodeURIComponent(ex), true)
        .then(function (d) {
          d = d || {}; d.stocks = d.stocks || []; d.__source = stampOf(d) ? "board" : "live"; return d;
        })["catch"](function () { return null; });
    } else {
      p = Promise.resolve(null);
    }
    return p.then(function (d) {
      if (d && d.stocks && d.stocks.length) return d;
      return getJSON(board, true).then(function (b) {
        b = b || {}; b.stocks = b.stocks || []; b.__source = "board"; return b;
      });
    });
  }

  function emit(ex, payload, err) {
    var f = feeds[ex];
    if (!f) return;
    f.subs.slice().forEach(function (cb) {
      try { cb(payload, err || null); } catch (e) {}
    });
  }

  function moved(ex) {                    // a price moved: no request, only the overlay
    var f = feeds[ex], w = wire();
    if (!f || !f.board || !w || !f.subs.length) return;
    f.payload = w.overlay(ex, f.board); f.last = null;
    emit(ex, f.payload);
  }

  function tick(ex) {
    var f = feeds[ex];
    if (!f || f.inflight) return;
    if (document.hidden) return;          // a window nobody is looking at asks for nothing
    f.inflight = true;
    fetchOnce(ex).then(function (d) {
      f.inflight = false;
      var sig = JSON.stringify([d.__source, stampOf(d), (d.stocks || []).length,
                                (d.stocks || []).map(function (r) { return r.price; })]);
      if (sig === f.last) return;         // nothing moved: do not wake the panels
      f.last = sig;
      f.payload = d;
      emit(ex, d);
    })["catch"](function (e) {
      f.inflight = false;
      emit(ex, null, e);                  // a missed poll is reported, never thrown
    });
  }

  window.MXQuotes = {
    // cb(payload, err). Called on every CHANGE, and once immediately if a
    // payload is already in hand. Returns an unsubscribe function.
    subscribe: function (ex, cb) {
      ex = String(ex || "NSE").toUpperCase();
      var f = feeds[ex] || (feeds[ex] = { subs: [], timer: null, last: null, payload: null, inflight: false });
      f.subs.push(cb);
      if (f.payload) { try { cb(f.payload, null); } catch (e) {} }
      if (!f.timer) {
        f.timer = setInterval(function () { tick(ex); },
                              window.MX_LIVE_QUOTES ? POLL_MS : BOARD_MS);
        tick(ex);
        document.addEventListener("visibilitychange", function () {
          if (!document.hidden) tick(ex);   // catch up the moment it is looked at
        });
      }
      return function () {
        var i = f.subs.indexOf(cb);
        if (i >= 0) f.subs.splice(i, 1);
        if (!f.subs.length && f.timer) { clearInterval(f.timer); f.timer = null; }
      };
    },
    // the source of the payload in hand: "live", "board", or null if none yet
    sourceOf: function (d) { return d && d.__source ? d.__source : null; },
    stampOf: stampOf,
    isLive: function (d) { return !!d && d.__source === "live"; },
    // LIVE, or DELAYED 15 MIN when the licence is for delayed prices
    label: function (d) { return !d || d.__source !== "live" ? "" : d.__delay > 0 ? "DELAYED " + Math.round(d.__delay) + " MIN" : "LIVE"; },
    refresh: function (ex) { tick(String(ex || "NSE").toUpperCase()); },
    // a single read, for a panel that wants the board once rather than a feed.
    // It still goes through this module, so it gets the same cache policy and
    // the same honest source reporting as a subscriber.
    once: function (ex) {
      ex = String(ex || "NSE").toUpperCase();
      var f = feeds[ex];
      if (f && f.payload) return Promise.resolve(f.payload);
      return fetchOnce(ex);
    }
  };
  var tries = 0;
  (function join() {
  var w0 = wire();
  if (!w0) { if (window.parent !== window && ++tries < 60) setTimeout(join, 500); return; }
  w0.on(function (ex) {
    if (window.closed || !window.document || !window.document.defaultView) return false;
    moved(ex);
    try { window.dispatchEvent(new CustomEvent("mxlive", { detail: { ex: ex } })); } catch (e) {}
  });
  })();
})();
