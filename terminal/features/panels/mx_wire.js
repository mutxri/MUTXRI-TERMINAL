/* The live wire for the whole desk: a small alert for urgent news, and the
   headlines read aloud. It lives in the shell, so both keep going whatever
   panel is open. NEWS holds the voice button, Settings holds the alert switch. */
(function(){
  if(window.MTWire) return;
  var API = (function(){ var h = location.hostname; return window.API_BASE || window.AUTH_API || 'https://mutxri-terminal.onrender.com'; })();
  var EVERY = 60000, FRESH = 45 * 60, seen = {}, since = 0, first = true, timer = null, bar = null, hide = null, queue = [], exWas = '';
  function get(k){ try{ return localStorage.getItem(k); }catch(e){ return null; } }
  function put(k, v){ try{ localStorage.setItem(k, v); }catch(e){} }
  function ex(){ try{ return String(currentEx || 'NSE').toUpperCase(); }catch(e){ return 'NSE'; } }
  function esc(s){ return String(s == null ? '' : s).replace(/[&<>"]/g, function(c){ return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]; }); }
  function plain(s){ var d = document.createElement('textarea'); d.innerHTML = String(s || ''); return d.value.replace(/\s+/g, ' ').replace(/\s[-|–]\s[^-|–]{2,40}$/, '').trim(); }
  /* urgent on its own, or urgent once it names a company on this board */
  /* something has happened, as opposed to somebody writing about it */
  var HARD = /\b(breaking|emergency|trading halt|halts? trading|suspends? trading|market (?:crash|plunge|rout)|war (?:on|with|escalates|breaks|declared)|declares? war|(?:air ?|missile |drone )?strikes? (?:on|against|hit|kill|near|sweep)\w*|(?:launch\w*|new|fresh|renewed|deadly) (?:air ?|missile |drone )?(?:strikes?|attacks?|offensive)|air ?strikes?|missiles?|invasion|invades?|coup|ceasefire|sanctions? (?:on|against)|earthquake|terror|explosion|blockade|pipeline (?:attack|blast)|debt default|defaults? on|(?:central bank|federal reserve|fed|cbk|cbn|sarb|ecb|mpc) (?:raises?|cuts?|hikes?|lowers?|holds?)|raises interest rates|cuts interest rates|rate (?:hike|cut)|devalu\w+|(?:oil|crude|brent|gold|shilling|naira|rand|pound|stocks?|shares) (?:prices? )?(?:jump|surge|soar|plunge|crash|tumble|spike|slump)\w*)\b/i;
  var FIRM = /\b(profit warning|suspend\w*|delist\w*|takeover|acqui(?:re|res|red|sition)|merger|resign\w*|steps down|sacked|fired|fraud|insolven\w+|receivership|liquidat\w+|default\w*|strike|shutdown|blast|bonus issue|rights issue|cuts dividend|special dividend|downgrad\w+|upgrad\w+|dies|arrested|record profit|profit (?:jumps|falls|drops|plunges|doubles|surges))\b/i;
  /* questions, forecasts, lists and explainers are not breaking news */
  var SOFT = /\?|^\s*(?:how|why|what|when|who|where|which|opinion|analysis|explainer|column|\d+ )\b|\b(?:could|may|might|how to|here'?s|explained|outlook|stocks to|outlets|podcast|review|essays?|history of|lessons?|preview|analysts? say|last year)\b/i;
  /* what a market-wide story reaches, by the business each company is in */
  var REACH = [
    [/\b(oil|crude|brent|opec|fuel|petrol|diesel|hormuz|refiner\w+|petrochemical\w*|iran\w*|gulf|tehran)\b/i, 'Oil and fuel prices', {NSE:['TOTL','KQ','KPC'], NGX:['SEPLAT','ARADEL','OANDO'], JSE:['SOL'], EGX:['AMOC','EGAS']}],
    [/\b(red sea|suez|bab el.?mandeb|houthi\w*|shipping)\b/i, 'Shipping costs', {EGX:['CSAG','ETRS'], NSE:['KPC','EABL'], JSE:['GND']}],
    [/\b(cbk|central bank of kenya|kenya.{0,30}(?:rate|bond|shilling)|shilling)\b/i, 'Bank lending rates', {NSE:['KCB','EQTY','COOP','NCBA']}],
    [/\b(cbn|central bank of nigeria|naira)\b/i, 'Naira and bank lending rates', {NGX:['GTCO','ZENITHBANK','UBA','ACCESSCORP']}],
    [/\b(sarb|south african reserve bank|the rand|rand)\b/i, 'Rand and bank lending rates', {JSE:['SBK','FSR','ABG','NED']}],
    [/\b(central bank of egypt|egyptian pound)\b/i, 'Pound and bank lending rates', {EGX:['COMI','HDBK','ADIB']}],
    [/\b(federal reserve|the fed|fed (?:raises|cuts|hikes|holds)|us interest rates?)\b/i, 'Dollar and foreign money', {NSE:['SCOM','EQTY','KCB'], NGX:['GTCO','ZENITHBANK'], JSE:['SBK','NPN'], EGX:['COMI']}],
    [/\bgold\b/i, 'Gold price', {JSE:['GFI','ANG','HAR'], NSE:['GLD']}],
    [/\b(platinum|palladium)\b/i, 'Platinum price', {JSE:['IMP','NPH','SSW']}],
    [/\b(electricity|power tariff|blackout)\b/i, 'Power supply', {NSE:['KPLC','KEGN'], NGX:['GEREGU','TRANSPOWER']}],
    [/\btea\b/i, 'Tea price', {NSE:['WTK','KAPC','LIMT']}],
    [/\b(airline|aviation|jet fuel|flights?)\b/i, 'Air travel', {NSE:['KQ'], JSE:['SOL'], EGX:['AMOC']}]
  ];
  var STOP = {kenya:1, africa:1, african:1, east:1, group:1, holdings:1, limited:1, company:1, bank:1, national:1, nairobi:1, south:1, first:1, united:1, general:1, the:1, standard:1, nation:1, press:1, egypt:1, egyptian:1, nigeria:1, nigerian:1, international:1, investment:1, investments:1, capital:1, plc:1, ltd:1, media:1, cairo:1, lagos:1, trust:1, new:1, global:1, property:1, development:1, industries:1, industrial:1, insurance:1, express:1, liberty:1, home:1, total:1, crown:1, cement:1, tourism:1, real:1, estate:1, financial:1, services:1};
  function named(title){
    var t = ' ' + title.toLowerCase().replace(/[^a-z0-9& ]/g, ' ').replace(/\s+/g, ' ') + ' ', out = [];
    var L = []; try{ L = listing[ex()] || []; }catch(e){}
    for(var i = 0; i < L.length && out.length < 3; i++){
      var s = L[i], tk = String(s.ticker || s.sym || '').replace(/\.JO$/, ''), w = String(s.name || '').toLowerCase().replace(/[^a-z0-9& ]/g, ' ').split(/\s+/).filter(Boolean);
      if(!w.length || /-P\d*$/.test(tk)) continue;
      var one = w[0].length > 3 && !STOP[w[0]] ? w[0] : (w.length > 1 && !(STOP[w[0]] && STOP[w[1]] && w.length > 2) ? w[0] + ' ' + w[1] : w.slice(0, 3).join(' '));
      if(w[0] === 'kenya' || w[0] === 'nation' || w[0] === 'standard' || w[0] === 'east' || w[0] === 'liberty' || w[0] === 'express' || w[0] === 'home') one = w.slice(0, 2).join(' ');
      if(one.length > 3 && t.indexOf(' ' + one + ' ') >= 0 && out.indexOf(tk) < 0) out.push(tk);
    }
    return out;
  }
  /* which shares, and through what */
  function touch(title){
    var n = named(title); if(n.length) return {hit:n, why:''};
    for(var i = 0; i < REACH.length; i++) if(REACH[i][0].test(title)){
      var a = (REACH[i][2][ex()] || []).filter(onBoard); return {hit:a.slice(0, 4), why:REACH[i][1]};
    }
    return {hit:[], why:''};
  }
  function onBoard(k){ var L = []; try{ L = listing[ex()] || []; }catch(e){} return !L.length || L.some(function(r){ return String(r.ticker || r.sym || '').replace(/\.JO$/, '') === k; }); }
  function affects(title){ return touch(title).hit; }
  function critical(n){
    if(SOFT.test(n.title)) return 0;
    if(FIRM.test(n.title) && named(n.title).length) return 3;
    if(HARD.test(n.title)) return n.why ? 2 : (n.home === ex() ? 1 : 0);
    return 0;
  }
  /* the same event told by twenty papers is one alert */
  function topic(n){ var t = named(n.title); return ex() + '|' + (t.length ? t[0] : n.why || n.title.slice(0, 30)); }
  function told(){ try{ return JSON.parse(get('mt_wireTold') || '{}'); }catch(e){ return {}; } }
  function tell(n){ var d = told(), now = Date.now() / 1000; Object.keys(d).forEach(function(k){ if(now - d[k] > 86400) delete d[k]; }); d[topic(n)] = now; put('mt_wireTold', JSON.stringify(d)); }
  function clock(ts){ var d = new Date(ts * 1000), h = d.getHours(), p = function(v){ return (v < 10 ? '0' : '') + v; }; return (h % 12 || 12) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds()) + (h < 12 ? ' AM' : ' PM'); }
  /* ---- the alert ---- */
  function css(){
    if(document.getElementById('mtWireCss')) return;
    var s = document.createElement('style'); s.id = 'mtWireCss';
    s.textContent = '#mtWire{display:none;align-items:center;gap:10px;flex:none;height:26px;padding:0 6px 0 10px;background:#ff0000;color:#fff;font:700 12px/26px "JetBrains Mono",Consolas,monospace;border-radius:0;cursor:pointer;position:relative;z-index:60;overflow:hidden}' +
      '#mtWire.on{display:flex}#mtWire .t{flex:none;font-variant-numeric:tabular-nums}#mtWire .h{flex:1 1 auto;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;text-transform:uppercase}' +
      '#mtWire .w{flex:none;font-weight:400}' +
      '#mtWire .a{flex:none;background:#fff;color:#c00000;padding:0 6px;height:16px;line-height:16px;font-weight:700;border:0;border-radius:0;font-family:inherit;font-size:11px;cursor:pointer}' +
      '#mtWire .x{flex:none;background:none;border:0;color:#fff;font:400 18px/24px inherit;width:24px;height:24px;padding:0;cursor:pointer}' +
      '@media(max-width:820px){#mtWire{gap:6px;font-size:11px}#mtWire .w{display:none}}';
    document.head.appendChild(s);
  }
  function show(n){
    if(get('mt_newsAlert') === 'off') return;
    css();
    if(!bar){ bar = document.createElement('div'); bar.id = 'mtWire'; bar.setAttribute('role', 'alert'); var top = document.querySelector('.topbar'); if(top && top.parentNode) top.parentNode.insertBefore(bar, top.nextSibling); else document.body.appendChild(bar); }
    bar.innerHTML = '<span class="t">' + clock(n.ts) + ' |</span><span class="h" title="' + esc(n.title) + '">' + esc(n.title) + '</span>' +
      (n.why ? '<span class="w">' + esc(n.why) + '</span>' : '') +
      n.hit.map(function(k){ return '<button type="button" class="a" data-k="' + esc(k) + '">' + esc(k) + '</button>'; }).join('') + '<button type="button" class="x" aria-label="Close alert">&times;</button>';
    bar.className = 'on'; tell(n); fit();
    bar.onclick = function(e){
      var k = e.target.getAttribute('data-k');
      if(e.target.className === 'x'){ off(); return; }
      if(k){ try{ pick(k); }catch(x){} off(); return; }
      try{ (window.MTDesk ? MTDesk.open('news') : MTPanelWins.open('news')); }catch(x){} off();
    };
    clearTimeout(hide); hide = setTimeout(off, 600000);      /* stays until it is closed, or ten minutes */
  }
  function pick(k){ var L = listing[ex()] || []; var s = L.filter(function(r){ return String(r.ticker || r.sym).replace(/\.JO$/, '') === k; })[0]; openStock(s ? s.sym : k); }
  function off(){ if(bar) bar.className = ''; fit(); }
  function fit(){ try{ window.dispatchEvent(new Event('resize')); }catch(e){} }
  /* ---- the voice ---- */
  var synth = window.speechSynthesis, busy = false, asked = [];
  function voiceOn(){ return get('mt_newsVoice') === 'on'; }
  function next(){
    if(!synth || busy || !(asked.length || (voiceOn() && queue.length))) return;
    var n = asked.length ? asked.shift() : queue.shift(), u = new SpeechSynthesisUtterance(n.title + '.');
    var V = synth.getVoices().filter(function(v){ return /^en/i.test(v.lang); });
    /* a woman's voice, the most natural one this machine has; African English first */
    var W = [/asilia/i, /ezinne/i, /leah/i, /sonia|libby|maisie/i, /jenny|aria|ava|emma|michelle/i, /google uk english female/i, /samantha|serena|kate|martha|karen|moira|tessa/i, /hazel|susan|zira/i, /female/i];
    u.voice = null; W.some(function(r){ u.voice = V.filter(function(v){ return r.test(v.name); })[0] || null; return u.voice; });
    if(!u.voice) u.voice = V.filter(function(v){ return v.localService; })[0] || V[0] || null;
    u.lang = u.voice ? u.voice.lang : 'en-GB'; u.rate = 1.02;
    busy = true;
    u.onend = u.onerror = function(){ if(window.__mtU !== u) return; busy = false; setTimeout(next, 500); };
    window.__mtU = u;             /* held, or the browser can drop it mid-sentence */
    synth.speak(u);
  }
  /* one story, asked for: it goes ahead of the wire and the wire carries on after it.
     A reader who has switched the voice off is left in silence. */
  function hush(){ if(!synth) return; window.__mtU = null; busy = false; asked = []; synth.cancel(); setTimeout(next, 900); }
  function read(text, more){
    if(!synth || get('mt_newsVoice') === 'off') return false;
    var parts = [].concat(text || []).join(' ').replace(/\s+/g, ' ').trim().match(/[^.!?]+[.!?]*["')\u2019\u201d]*\s*|.+$/g) || [], out = [], b = '';
    parts.forEach(function(p){ if((b + p).length > 220 && b){ out.push(b); b = ''; } b += p; }); if(b.trim()) out.push(b);
    if(!more){ window.__mtU = null; busy = false; asked = []; synth.cancel(); }
    out.forEach(function(p){ asked.push({title:p.trim().replace(/\.$/, '')}); });
    setTimeout(next, 60); return true;
  }
  function say(n){ if(queue.length > 12) queue.splice(0, queue.length - 12); queue.push(n); next(); }
  var recent = [];
  function voice(on){
    put('mt_newsVoice', on ? 'on' : 'off');
    queue = []; asked = []; busy = false; window.__mtU = null; if(synth) synth.cancel();
    if(on){ recent.slice(0, 5).forEach(function(n){ queue.push(n); }); setTimeout(next, 120); if(!recent.length) poll(); }
    window.dispatchEvent(new CustomEvent('mt:voice', {detail:{on:on}}));
    return on;
  }
  /* ---- the wire ---- */
  function here(n){ return n.home === ex() || n.hit.length > 0; }
  function poll(){
    clearTimeout(timer); timer = setTimeout(poll, EVERY);
    if(!voiceOn() && get('mt_newsAlert') === 'off') return;
    if(document.hidden && !voiceOn()) return;
    var e = ex(); if(e !== exWas){ exWas = e; since = 0; first = true; recent = []; queue = []; }
    fetch(API + '/api/news/live?ex=' + encodeURIComponent(e) + (since ? '&since=' + since : ''), {cache:'no-store'}).then(function(r){ return r.json(); }).then(function(d){
      if(!d || !d.ok || e !== ex()) return;
      var now = Date.now() / 1000, fresh = [];
      (d.items || []).forEach(function(r){
        if(r.seen > since) since = r.seen;
        var title = plain(r.title), k = title.toLowerCase().replace(/[^a-z0-9]/g, '').slice(0, 80);
        if(!title || seen[k]) return; seen[k] = 1;
        if(now - r.ts > 86400) return;
        fresh.push({title:title, ts:r.ts, home:r.home, hit:touch(title).hit, why:touch(title).why});
      });
      fresh = fresh.filter(here).sort(function(a, b){ return b.ts - a.ts; });
      recent = fresh.concat(recent).slice(0, 20);
      var old = told(), hot = fresh.filter(function(n){ n.w = critical(n); return n.w && now - n.ts < (first ? 6 * 3600 : FRESH * 2) && !(now - (old[topic(n)] || 0) < 3 * 3600); });
      hot.sort(function(a, b){ return b.w - a.w || b.ts - a.ts; });
      if(hot[0]) show(hot[0]);
      if(voiceOn()){ if(first) fresh.slice(0, 5).forEach(say); else fresh.slice().reverse().forEach(say); }
      first = false;
    }).catch(function(){});
  }
  /* a saved "on" can only speak after the reader has touched the page */
  document.addEventListener('pointerdown', function w(){ document.removeEventListener('pointerdown', w, true); setTimeout(next, 200); }, true);
  window.MTWire = {read:read, hush:hush, voice:voice, voiceOn:voiceOn, can:!!synth, show:show, affects:affects, critical:critical, touch:touch, alerts:function(on){ put('mt_newsAlert', on ? 'on' : 'off'); if(!on) off(); }};
  setTimeout(poll, 6000);
})();
