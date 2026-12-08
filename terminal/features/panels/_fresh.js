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
    window.fetch = wrapped;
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
