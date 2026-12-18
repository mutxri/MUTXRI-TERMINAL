#!/usr/bin/env python3
"""enforce_price_scale.py - catch bars that are off by a factor of 100.

WHY THIS EXISTS
    enforce_market_integrity.py asks one question of a price: is it recent? That
    catches a quote nobody has updated. It cannot catch a quote that is wrong in
    the unit it is quoted in, because a wrong number carries today's date just as
    happily as a right one.

    The boards here quote in cents (ZAc on the JSE) while several upstream feeds
    hand back the same security in whole currency. Yahoo's chart API does it
    inside a single response: for RTN.JO on 2026-12-17 it returned
    regularMarketPrice 1341.0 in ZAc and a quote.close array of 13.41 in rand.
    Read the wrong field and every bar is a hundred times out.

    That is not hypothetical. Across 1,224 history files on 2026-12-17, 28 carry
    a step of almost exactly 100x: NSE_BRIT, CCC.JO, AOVP.JO, NGX_UHOMREIT and
    others. A chart with one of these in it draws a spike that never happened,
    and anything derived from the series - a return, a high, a ratio - is wrong
    for as long as the bad bar is in range.

WHAT COUNTS AS EVIDENCE
    A real security does not move by a factor of one hundred and come straight
    back. Two shapes are therefore mechanical, not market:

      SPIKE   one bar sits ~100x off BOTH its neighbours, and those neighbours
              agree with each other.
                  NSE_BRIT 2014-12-17:  0.275 -> 27.25 -> 0.265

      RUN     a stretch of bars is shifted by ~100x, bounded by a step out and a
              matching step back.
                  CCC.JO 2026-07-07 steps down 100x, 2026-07-15 steps back up

    In both the true value is knowable exactly, because the surrounding bars fix
    the unit. Dividing by 100 to match them is a unit conversion, not a guess.

WHAT THIS REFUSES TO DO
    A shift that never comes back is NOT repaired. AOVP.JO steps 100x on
    2026-10-26 and stays there to the end of the series; nothing inside the file
    says which side is the right unit, and the listing agrees with the shifted
    value, so "fixing" it would be choosing a number rather than deriving one.
    Those are reported for a human to settle against the exchange. Inventing the
    answer is how a terminal starts publishing numbers it cannot defend.

USAGE
    python enforce_price_scale.py              report only, writes nothing
    python enforce_price_scale.py --apply      repair spikes and bounded runs
    python enforce_price_scale.py --apply --sym NSE_BRIT      one security
"""

import datetime
import glob
import io
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
HIST = os.path.join(HERE, "static_data", "history")

APPLY = "--apply" in sys.argv
ONLY = None
if "--sym" in sys.argv:
    i = sys.argv.index("--sym")
    if i + 1 < len(sys.argv):
        ONLY = sys.argv[i + 1]

# The factor to look for, and how close a step has to be to count. Feeds carry
# floating point noise (0.7799999713897705 where 0.78 was meant), so an exact
# comparison would miss most of the real cases; 3% is wide enough for that and
# nowhere near wide enough to swallow a genuine move.
FACTOR = 100.0
TOL = 0.03

# OHLC fields that carry a price and must be scaled together. Volume is left
# alone: a unit error in price does not touch the share count.
PRICE_FIELDS = ("o", "h", "l", "c", "open", "high", "low", "close",
                "prevClose", "adjClose")


def near(ratio, target):
    """Is `ratio` within tolerance of `target`, proportionally?"""
    if not ratio or not target:
        return False
    return abs(ratio / target - 1.0) <= TOL


def close_of(bar):
    for k in ("c", "close"):
        v = bar.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    return None


def rescale(bar, factor):
    """Multiply every price field in one bar. Returns what changed."""
    touched = {}
    for k in PRICE_FIELDS:
        v = bar.get(k)
        if isinstance(v, (int, float)) and v != 0:
            touched[k] = v
            bar[k] = v * factor
    # a stored percentage change is derived from the prices around it and is
    # no longer trustworthy once they move; drop it rather than rescale it,
    # because it is a ratio and does not scale the same way
    bar.pop("chg", None)
    bar.pop("chgPct", None)
    return touched


def find_defects(bars):
    """Return (spikes, runs, tail) for one series.

    spikes: [i]              single bar off by FACTOR against both neighbours
    runs:   [(start, end, f)] inclusive span shifted by f, bounded both sides
    tail:   (i, f) or None   a shift that never returns, which we do not repair
    """
    closes = [close_of(b) for b in bars]
    n = len(bars)
    spikes, runs = [], []
    tail = None

    # --- isolated spikes -----------------------------------------------------
    for i in range(1, n - 1):
        a, b, c = closes[i - 1], closes[i], closes[i + 1]
        if not (a and b and c):
            continue
        up, down = b / a, c / b
        if near(up, FACTOR) and near(down, 1.0 / FACTOR):
            spikes.append((i, 1.0 / FACTOR))
        elif near(up, 1.0 / FACTOR) and near(down, FACTOR):
            spikes.append((i, FACTOR))

    spike_at = {i for i, _ in spikes}

    # --- bounded runs --------------------------------------------------------
    i = 1
    while i < n:
        a, b = closes[i - 1], closes[i]
        if not (a and b) or i in spike_at:
            i += 1
            continue
        step = b / a
        if not (near(step, FACTOR) or near(step, 1.0 / FACTOR)):
            i += 1
            continue
        # a step out. Walk forward for the matching step back.
        want = (1.0 / FACTOR) if near(step, FACTOR) else FACTOR
        j = i + 1
        end = None
        while j < n:
            p, q = closes[j - 1], closes[j]
            if p and q and near(q / p, want):
                end = j - 1
                break
            j += 1
        if end is not None and end >= i:
            runs.append((i, end, want))
            i = end + 2
        else:
            # never came back: this is the tail case, reported not repaired
            if tail is None:
                tail = (i, step)
            i += 1

    return spikes, runs, tail


def main():
    files = [f for f in sorted(glob.glob(os.path.join(HIST, "*.json")))
             if ".max." not in f and ".div." not in f]
    if ONLY:
        files = [f for f in files if os.path.basename(f)[:-5] == ONLY]

    n_files = n_spike = n_run = n_bars = n_tail = 0
    tails = []

    for path in files:
        sym = os.path.basename(path)[:-5]
        try:
            doc = json.load(io.open(path, encoding="utf-8"))
        except Exception as e:
            print("  SKIP %-18s unreadable: %s" % (sym, type(e).__name__))
            continue
        listlike = isinstance(doc, list)
        bars = doc if listlike else (doc.get("bars") or doc.get("rows") or [])
        if len(bars) < 3:
            continue

        spikes, runs, tail = find_defects(bars)
        if not (spikes or runs or tail):
            continue

        n_files += 1
        print("\n  %s  (%d bars)" % (sym, len(bars)))

        for i, factor in spikes:
            b = bars[i]
            print("    SPIKE %-12s %-14s x%-7.4g  neighbours %s / %s"
                  % (b.get("t") or b.get("date") or "?", close_of(b), factor,
                     close_of(bars[i - 1]), close_of(bars[i + 1])))
            if APPLY:
                rescale(b, factor)
            n_spike += 1
            n_bars += 1

        for start, end, factor in runs:
            print("    RUN   %s .. %s  %d bars  x%.4g"
                  % (bars[start].get("t") or "?", bars[end].get("t") or "?",
                     end - start + 1, factor))
            for k in range(start, end + 1):
                if APPLY:
                    rescale(bars[k], factor)
                n_bars += 1
            n_run += 1

        if tail is not None:
            i, step = tail
            print("    TAIL  %s onward steps x%.4g and never returns."
                  % (bars[i].get("t") or "?", step))
            print("          NOT repaired: nothing in the file says which side"
                  " is the right unit.")
            n_tail += 1
            tails.append((sym, bars[i].get("t"), step))

        if APPLY and (spikes or runs) and not listlike:
            # leave a record in the file, so the next reader can see that a
            # number was changed here and on what rule
            doc.setdefault("repairs", []).append({
                "by": "enforce_price_scale.py",
                "at": datetime.datetime.now().isoformat(timespec="seconds"),
                "rule": "unit step of ~%gx against neighbouring bars" % FACTOR,
                "spikes": len(spikes), "runs": len(runs)})
            with io.open(path, "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False)
        elif APPLY and (spikes or runs):
            with io.open(path, "w", encoding="utf-8") as f:
                json.dump(bars, f, ensure_ascii=False)

    print("\n  %d series with a scale defect" % n_files)
    print("  %d isolated spikes, %d bounded runs, %d bars rescaled%s"
          % (n_spike, n_run, n_bars, "" if APPLY else " (dry run, nothing written)"))
    if tails:
        print("\n  %d series shift and never return. These need an exchange"
              " print to settle, and are left alone:" % len(tails))
        for sym, t, step in tails:
            print("    %-18s from %-12s x%.4g" % (sym, t or "?", step))


main()
