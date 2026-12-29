/* One live wire for the whole desk. The shell asks the backend for the prices
   that moved, once per market, and every panel reads them from here, so ten open
   panels cost one request and can never disagree. With no feed running, nothing
   changes: every read is the published board. */
(function(){
  if(window.MXLive) return;
  var ON_MS = 5000, OFF_MS = 60000, EXES = {NSE:1, NGX:1, JSE:1, EGX:1};
  var S = {}, subs = [];
  function st(ex){ return S[ex] || (S[ex] = {on:false, seq:0, rows:{}, fails:0, wanted:0, timer:null, busy:false}); }
  function tell(ex){ subs.slice().forEach(function(f){ try{ if(f(ex) === false) subs.splice(subs.indexOf(f), 1); }catch(e){ subs.splice(subs.indexOf(f), 1); } }); }
  function drop(ex){ var s = st(ex), was = s.on; s.on = false; s.seq = 0; s.rows = {}; if(was) tell(ex); }
  function ask(ex){
    var s = st(ex);
    clearTimeout(s.timer);
    if(s.busy) return;
    if(document.hidden || Date.now() - s.wanted > 900000){ s.timer = setTimeout(function(){ ask(ex); }, ON_MS); return; }
    s.busy = true;
    var t = ''; try{ t = localStorage.getItem('mt_token') || ''; }catch(e){}
    window.fetch('/api/live/quotes?ex=' + ex + '&since=' + s.seq, t ? {headers:{Authorization:'Bearer ' + t}} : {})
      .then(function(r){ if(!r.ok) throw 0; return r.json(); })
      .then(function(d){
        s.busy = false; s.fails = 0;
        if(!d || !d.on) return drop(ex);
        var fresh = !s.on;
        if(d.seq < s.seq){ s.rows = {}; s.seq = 0; s.on = false; return; }     // the server began again: take it whole next time
        (d.rows || []).forEach(function(r){ s.rows[r.t] = r; });
        s.on = true; s.seq = d.seq; s.at = d.at; s.delay = d.delay; s.state = d.state;
        if(fresh || (d.rows || []).length) tell(ex);
      })
      ['catch'](function(){ s.busy = false; if(++s.fails >= 3) drop(ex); })     // three misses in a row and the board takes over
      .then(function(){ s.timer = setTimeout(function(){ ask(ex); }, s.on || s.fails ? ON_MS : OFF_MS); });
  }
  function need(ex){
    ex = String(ex || '').toUpperCase(); if(!EXES[ex]) return;
    var s = st(ex), idle = !s.wanted; s.wanted = Date.now();
    if(idle) ask(ex);
  }
  function key(r){ return String(r.ticker || r.code || r.sym || '').toUpperCase().replace(/\.(JO|CA)$/, ''); }
  function scaled(v, k){
    if(typeof v === 'number') return v * k;
    var m = /^([\d.]+)\s*([KMBT]?)$/.exec(String(v || '').trim()); if(!m) return v;
    var n = parseFloat(m[1]) * {'':1, K:1e3, M:1e6, B:1e9, T:1e12}[m[2]] * k;
    var u = n >= 1e12 ? ['T',1e12] : n >= 1e9 ? ['B',1e9] : n >= 1e6 ? ['M',1e6] : n >= 1e3 ? ['K',1e3] : ['',1];
    return (n / u[1]).toFixed(2) + u[0];
  }
  var ZONE = {NSE:'Africa/Nairobi', NGX:'Africa/Lagos', JSE:'Africa/Johannesburg', EGX:'Africa/Cairo'};
  function stamp(ex, sec){
    var p = {}; new Intl.DateTimeFormat('en-GB', {timeZone:ZONE[ex], year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hour12:false})
      .formatToParts(new Date(sec * 1000)).forEach(function(x){ p[x.type] = x.value; });
    return {day:p.year + '-' + p.month + '-' + p.day, text:p.day + '/' + p.month + '/' + p.year + ' ' + p.hour + ':' + p.minute};
  }
  function overlay(ex, board){
    var s = S[ex]; if(!s || !s.on || !board || !board.stocks) return board;
    var last = 0, out = Object.assign({}, board);
    out.stocks = board.stocks.map(function(b){
      var q = s.rows[key(b)]; if(!q) return b;
      var day = stamp(ex, q.ts).day;
      if(b.asOf && /^\d{4}-/.test(b.asOf) && b.asOf > day) return b;            // the board already holds a later session
      if(q.ts > last) last = q.ts;
      var n = Object.assign({}, b), pc = q.pc != null ? q.pc : (b.asOf === day || !b.asOf ? b.prevClose : b.price);
      n.price = q.p; if('ltp' in b) n.ltp = q.p;
      if(pc){ n.prevClose = pc; n.chg = +(q.p - pc).toFixed(4); n.chgPct = +((q.p / pc - 1) * 100).toFixed(4); }
      if(q.o != null) n.open = q.o; if(q.h != null) n.high = q.h; if(q.l != null) n.low = q.l;
      if(q.v != null) n.volume = q.v; if(q.to != null) n.turnover = q.to;
      if(b.price && b.marketCap != null) n.marketCap = scaled(b.marketCap, q.p / b.price);
      if(b.w52High && q.p > b.w52High) n.w52High = q.p; if(b.w52Low && q.p < b.w52Low) n.w52Low = q.p;
      delete n.todayClose; if(s.state === 'closed') n.todayClose = q.p;
      n.asOf = day; n.live = true; return n;
    });
    if(last){ out.__source = 'live'; out.__delay = s.delay; out.asOf = ex + ' ' + stamp(ex, last).text + ' (' + s.state + ')'; }
    return out;
  }
  function label(ex){ var s = S[ex]; return s && s.on ? (s.delay > 0 ? 'DELAYED ' + Math.round(s.delay) + ' MIN' : 'LIVE') : ''; }
  /* any read of a board or a map, from any page, gets the moving prices laid over it */
  function wrap(f, me){
    return function(input, init){
      var u = typeof input === 'string' ? input : '', m = /static_data\/(?:market|heatmap)_(NSE|NGX|JSE|EGX)\.json(?![^?]*\/)/.exec(u);
      var p = f.call(me, input, init); if(!m || /[?&]raw=1/.test(u)) return p;
      need(m[1]);
      return p.then(function(r){
        var s = S[m[1]]; if(!r.ok || !s || !s.on) return r;
        return r.clone().json().then(function(d){ return new me.Response(JSON.stringify(overlay(m[1], d)), {status:200, headers:{'Content-Type':'application/json'}}); }, function(){ return r; });
      });
    };
  }
  window.MXLive = {need:need, on:function(f){ subs.push(f); }, overlay:overlay, label:label, wrap:wrap, isOn:function(ex){ return !!(S[ex] && S[ex].on); }, state:S};
  window.fetch = wrap(window.fetch, window);
  document.addEventListener('visibilitychange', function(){ if(!document.hidden) Object.keys(S).forEach(function(ex){ if(S[ex].wanted) ask(ex); }); });

  /* the watchlist, the tape and the company sheet belong to the shell itself */
  window.MXLive.on(function(ex){
    if(typeof currentEx === 'undefined' || ex !== currentEx || typeof primeQuotes !== 'function') return;
    primeQuotes(ex);
    sheet(ex);
  });
  /* the open company sheet: its figures change where they stand, nothing is redrawn */
  function sheet(ex){
    var h = document.getElementById('rightInfo'), q = h && h.querySelector('.qsym'), last = h && h.querySelector('.des-last'); if(!q || !last) return;
    var tk = key({ticker:q.textContent.trim()});
    fetch('static_data/market_' + ex + '.json').then(function(r){ return r.json(); }).then(function(d){
      var r = (d.stocks || []).filter(function(x){ return key(x) === tk; })[0];
      if(!r || r.price == null || key({ticker:q.textContent.trim()}) !== tk) return;
      function two(v){ return Number(v).toLocaleString(undefined, {maximumFractionDigits:2}); }
      last.firstChild.nodeValue = two(r.price);
      var c = h.querySelector('.des-chg'), up = r.chgPct >= 0;
      if(c && r.chgPct != null){ c.className = 'des-chg ' + (up ? 'up' : 'down'); c.textContent = (up ? '+' : '') + Number(r.chgPct).toFixed(2) + '%'; }
      var a = h.querySelector('.des-asof'); if(a) a.textContent = (r.volume ? 'Vol ' + Number(r.volume).toLocaleString() + ' \u00b7 ' : '') + (r.live ? label(ex) : 'at ' + (r.asOf || ''));
      var set = {OPEN:r.open != null && two(r.open), 'PREV CLOSE':r.prevClose != null && two(r.prevClose), 'DAY RANGE':r.low != null && r.high != null && two(r.low) + ' - ' + two(r.high),
                 VOLUME:r.volume != null && Number(r.volume).toLocaleString(), 'MKT CAP':r.marketCap != null && String(r.marketCap), 'DATA AS OF':r.asOf};
      h.querySelectorAll('.des-r').forEach(function(x){ var k = x.querySelector('.des-k'), v = x.querySelector('.des-v'); if(k && v && set[k.textContent]) v.textContent = set[k.textContent]; });
      var g = document.getElementById('desChart'), on = g && g.querySelector('.des-rng .on');
      if(g && g.__bars && typeof desDrawChart === 'function'){
        g.__filed = g.__filed || g.__bars.slice(); g.__bars = g.__filed.slice();
        var z = g.__bars[g.__bars.length - 1];
        if(r.live && z && r.asOf >= z.t){ if(z.t === r.asOf) g.__bars.pop(); g.__bars.push({t:r.asOf, o:r.open || r.price, h:r.high || r.price, l:r.low || r.price, c:r.price, v:r.volume}); }
        desDrawChart(g.dataset.sym, g.__bars, on ? Number(on.dataset.d) : 366);
      }
    })['catch'](function(){});
  }
  setInterval(function(){ try{ need(currentEx); }catch(e){} }, 20000);
  setTimeout(function(){ try{ need(currentEx); }catch(e){} }, 1500);
})();
