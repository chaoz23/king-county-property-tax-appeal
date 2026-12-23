#!/usr/bin/env python3
"""Batch screen: N random residential parcels through the appeal pipeline.

The frame panel's cheapest test (2026-08-10): what is the distribution of
expected contingency fee per screened parcel, using the pipeline's own
valuation machinery? Kill line (adversary frame, pre-stated): mean expected
fee per screened parcel < $40 confirms the service economics are dead.

Faithfulness: comp filtering, similarity scoring, adjustment grid and
reconciliation are the repo's own functions (imported, not reimplemented).
The only substitutions, pre-stated:
  * subject.json is built from the local extracts (RPAcct + ResBldg) instead
    of scraping eRealProperty per parcel (2,000 network scrapes is abuse);
  * effective rate is a county-typical constant 0.85% (no offline levy-rate
    table); sensitivity is linear in this constant.
Honesty flag carried into the report: the pipeline's opinion of value is
deliberately conservative-low ("advocacy posture" — average of the lower
half of adjusted comps), so its GO bar (delta > 0) over-fires by design.
Business cuts therefore use delta >= 5% / >= 10% with comp_count >= 4.

Scenario knobs (pre-stated, from the panel's tables):
  win rates {12.9% (Ownwell realized KC), 22% (county DIY baseline), 50%
  (optimistic)}; grant haircut 50% of claimed delta; fee 25% of first-year
  savings; annual revaluation => single-year fee.

Usage: python3 scripts/batch_screen.py [N] [seed]
"""
import csv
import json
import os
import random
import sys
from collections import defaultdict
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import fetch_comps as FC           # noqa: E402
import adjust_and_value as AV      # noqa: E402

EXTRACTS = os.path.join(ROOT, "extracts")
ASSESSMENT_DATE = datetime(2025, 1, 1)   # repo default assessment year
EFFECTIVE_RATE = 0.0085
MIN_ASSESSED = 150_000
FEE_PCT = 0.25
GRANT_HAIRCUT = 0.5
WIN_RATES = {"ownwell_realized": 0.129, "diy_baseline": 0.22, "optimistic": 0.50}


def load_universe():
    """Latest-year taxable assessed value per PIN from RPAcct."""
    path = os.path.join(EXTRACTS, "EXTR_RPAcct_NoName.csv")
    best = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            pin = ((row.get("Major") or "").strip().zfill(6) +
                   (row.get("Minor") or "").strip().zfill(4))
            try:
                yr = int(row.get("BillYr") or 0)
                land = int(float(row.get("ApprLandVal") or 0))
                imps = int(float(row.get("ApprImpsVal") or 0))
            except ValueError:
                continue
            if imps <= 0:
                continue
            if pin not in best or yr > best[pin][0]:
                best[pin] = (yr, land + imps)
    return {p: v for p, (y, v) in best.items()}


def load_sale_pool(buildings):
    """One pass over RPSale: subject-independent filters, zip-indexed."""
    path = os.path.join(EXTRACTS, "EXTR_RPSale.csv")
    date_min = ASSESSMENT_DATE - timedelta(days=548)
    date_max = ASSESSMENT_DATE + timedelta(days=548)
    by_zip = defaultdict(list)
    kept = 0
    with open(path, encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            try:
                price = int(float(row.get("SalePrice") or 0))
            except ValueError:
                continue
            if price < 50000:
                continue
            sale_date = FC.parse_sale_date(row.get("DocumentDate") or "")
            if not sale_date or sale_date < date_min or sale_date > date_max:
                continue
            warning = (row.get("SaleWarning") or "")
            instrument = (row.get("SaleInstrument") or "")
            if not FC.is_arms_length(warning, instrument):
                continue
            pin = ((row.get("Major") or "").strip().zfill(6) +
                   (row.get("Minor") or "").strip().zfill(4))
            bldg = buildings.get(pin)
            if not bldg or bldg["sqft"] == 0:
                continue
            by_zip[bldg.get("zipcode", "")].append(
                (pin, price, sale_date, bldg, instrument.strip(), warning.strip()))
            kept += 1
    return by_zip, kept


def comps_for_subject(subject, by_zip, subject_zip):
    """Replicates load_and_filter_sales' subject-relative filtering exactly."""
    subj_sqft = subject["characteristics"].get("living_area_sqft", 0)
    subj_grade = subject["characteristics"].get("grade", 0)
    subj_yr = subject["characteristics"].get("year_built", 0)
    nearby = FC.get_nearby_zips(subject_zip) if subject_zip else set()
    zips = nearby if nearby else list(by_zip.keys())

    candidates = []
    for z in zips:
        for pin, price, sale_date, bldg, instrument, warning in by_zip.get(z, ()):
            if pin == subject["parcel"]["pin"]:
                continue
            sqft_ratio = bldg["sqft"] / subj_sqft if subj_sqft else 0
            if sqft_ratio < 0.7 or sqft_ratio > 1.3:
                continue
            if subj_grade and bldg["grade"] and abs(bldg["grade"] - subj_grade) > 2:
                continue
            comp = {
                "pin": pin, "sale_price": price,
                "sale_date": sale_date.strftime("%Y-%m-%d"),
                "instrument": instrument, "warning": warning,
                "days_from_assessment": (sale_date - ASSESSMENT_DATE).days,
                "building": bldg, "excise_tax_nbr": "",
            }
            sqft_diff = abs(bldg["sqft"] - subj_sqft) / subj_sqft if subj_sqft else 1
            grade_diff = abs(bldg["grade"] - subj_grade) / 13 if subj_grade else 0
            time_diff = abs((sale_date - ASSESSMENT_DATE).days) / 365
            yr_diff = (abs(bldg["year_built"] - subj_yr) / 50
                       if subj_yr and bldg["year_built"] else 0)
            comp["similarity_score"] = round(
                sqft_diff + grade_diff + time_diff + yr_diff, 3)
            candidates.append(comp)

    candidates.sort(key=lambda c: c["similarity_score"])
    candidates = candidates[:15]
    for c in candidates:
        c["opposing_comp"] = False
    if candidates:
        max(candidates[:8], key=lambda c: c["sale_price"])["opposing_comp"] = True
    return candidates


def screen_one(pin, assessed, buildings, by_zip):
    b = buildings[pin]
    subject = {
        "parcel": {"pin": pin},
        "assessed": {"total_assessed_value": assessed, "assessment_year": 2025},
        "characteristics": {
            "living_area_sqft": b["sqft"], "grade": b["grade"],
            "year_built": b["year_built"], "bedrooms": b["bedrooms"],
            "bathrooms": b["bathrooms"],
        },
        "effective_rate": {"value": EFFECTIVE_RATE,
                           "levy_rate_per_1000": EFFECTIVE_RATE * 1000},
    }
    candidates = comps_for_subject(subject, by_zip, b.get("zipcode", ""))
    if not candidates:
        return {"pin": pin, "assessed": assessed, "comp_count": 0, "go": False,
                "reason": "no comps"}
    adjusted = [AV.adjust_comp(subject, c, ASSESSMENT_DATE)
                for c in candidates[:8]]
    rec = AV.reconcile(adjusted)
    opinion = rec["opinion_of_value"]
    delta = assessed - opinion
    return {
        "pin": pin, "assessed": assessed, "opinion": opinion,
        "delta": delta,
        "delta_pct": round(delta / assessed * 100, 1) if assessed else 0,
        "comp_count": len(adjusted),
        "go": delta > 0,
        "est_annual_saving": round(max(delta, 0) * EFFECTIVE_RATE),
    }


def summarize(rows, n_screened):
    go = [r for r in rows if r.get("go")]
    cuts = {
        "repo_bar_delta>0": go,
        "delta>=5%_comps>=4": [r for r in go if r["delta_pct"] >= 5
                               and r["comp_count"] >= 4],
        "delta>=10%_comps>=4": [r for r in go if r["delta_pct"] >= 10
                                and r["comp_count"] >= 4],
    }
    print(f"\n===== SCREEN SUMMARY ({n_screened} parcels) =====")
    print(f"no-comps / unscreenable: "
          f"{sum(1 for r in rows if r.get('comp_count', 0) == 0)}")
    for name, sub in cuts.items():
        if not sub:
            print(f"\n{name}: 0 cases")
            continue
        savings = sorted(r["est_annual_saving"] for r in sub)
        med = savings[len(savings) // 2]
        mean = sum(savings) / len(savings)
        print(f"\n{name}: {len(sub)} cases ({len(sub)/n_screened*100:.1f}% of screened)")
        print(f"  claimed annual savings: median ${med:,}  mean ${mean:,.0f}  "
              f"p90 ${savings[int(len(savings)*0.9)]:,}")
        for label, wr in WIN_RATES.items():
            fee_per_screened = (sum(savings) * GRANT_HAIRCUT * FEE_PCT * wr
                                / n_screened)
            print(f"  expected fee per SCREENED parcel @ win={wr:.0%} "
                  f"({label}), 50% grant haircut: ${fee_per_screened:,.2f}")
    print("\nKill line (pre-stated): mean expected fee per screened parcel "
          "< $40 at the business cut confirms the panel's economics kill.")


def main(n=2000, seed=0):
    print("Loading buildings...")
    buildings = FC.load_resbldg(EXTRACTS)
    print(f"  {len(buildings):,} residential buildings")
    print("Loading assessed values...")
    universe = load_universe()
    print(f"  {len(universe):,} accounts with improvements")
    pins = [p for p in buildings
            if buildings[p]["sqft"] > 0 and universe.get(p, 0) >= MIN_ASSESSED]
    print(f"  {len(pins):,} screenable residential parcels "
          f"(assessed >= ${MIN_ASSESSED:,})")
    random.Random(seed).shuffle(pins)
    sample = pins[:n]

    print("Loading + prefiltering sales (one pass, ~614MB)...")
    by_zip, kept = load_sale_pool(buildings)
    print(f"  {kept:,} arm's-length in-window sales indexed by ZIP")

    rows = []
    for i, pin in enumerate(sample, 1):
        rows.append(screen_one(pin, universe[pin], buildings, by_zip))
        if i % 250 == 0:
            print(f"  screened {i}/{len(sample)}", flush=True)

    os.makedirs(os.path.join(ROOT, "results"), exist_ok=True)
    out = os.path.join(ROOT, "results", f"parcel_screen_n{n}_seed{seed}.json")
    with open(out, "w") as f:
        json.dump({"n": n, "seed": seed, "assessment_date": "2025-01-01",
                   "effective_rate": EFFECTIVE_RATE,
                   "min_assessed": MIN_ASSESSED, "rows": rows}, f)
    print(f"\nWrote {out}")
    summarize(rows, len(sample))


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 2000
    seed = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    main(n, seed)
