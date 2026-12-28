#!/usr/bin/env python3
"""
Analyze JSON exports from the Effective Interest Rate Calculator
(github.com/dimuthnc/compound-interest-calculator).

This is a faithful, stdlib-only port of the app's domain logic so that the
numbers it prints match what the app shows:

  src/domain/irr.ts          -> compute_irr          (Newton-Raphson + bisection)
  src/domain/simpleRate.ts   -> compute_simple_rate  (balance x days)
  src/domain/cashflow.ts     -> snapshot_metrics     (computeSnapshotMetrics)
  src/domain/jsonSchema.ts   -> check_main_import    (parseImportedJson)
  src/domain/summarySchema.ts-> check_summary_import (parseSummaryFundJson)

Usage:
  analyze_export.py FILE.json [FILE2.json ...] [--json] [--as-of YYYY-MM-DD]

With several files it also prints a cross-fund comparison, deduplicating by
fundName case-insensitively (later file wins), like the Summary page does.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import date, datetime, timezone
from typing import Any

MAX_ITERATIONS = 100
TOLERANCE = 1e-7
DAYS_IN_YEAR = 365
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# --------------------------------------------------------------------------
# JS-like numeric helpers (JS yields Infinity/NaN where Python would raise)
# --------------------------------------------------------------------------
def js_pow(base: float, exp: float) -> float:
    try:
        return math.pow(base, exp)
    except OverflowError:
        return math.inf
    except ValueError:
        return math.nan


def js_div(a: float, b: float) -> float:
    if b == 0:
        if a == 0 or math.isnan(a):
            return math.nan
        return math.copysign(math.inf, a) * (1 if math.copysign(1, b) > 0 else -1)
    return a / b


def is_number(v: Any) -> bool:
    # JS: typeof v === "number" && Number.isFinite(v). bool is not a number in JS.
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def is_string(v: Any) -> bool:
    return isinstance(v, str)


def parse_date(s: str) -> date | None:
    """Parse the leading YYYY-MM-DD; mirrors `new Date("YYYY-MM-DD")` for valid input."""
    if not isinstance(s, str):
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def days_between(later: date, earlier: date) -> int:
    # date-fns differenceInCalendarDays
    return (later - earlier).days


# --------------------------------------------------------------------------
# Domain logic ports
# --------------------------------------------------------------------------
def net_invested(cash_flows: list[dict]) -> float:
    total = 0.0
    for cf in cash_flows:
        total += cf["amount"] if cf["direction"] == "deposit" else -cf["amount"]
    return total


def _npv(rate: float, flows: list[tuple[date, float]], base: date) -> float:
    acc = 0.0
    for d, amt in flows:
        years = days_between(d, base) / 365.0
        acc += js_div(amt, js_pow(1 + rate, years))
    return acc


def _npv_derivative(rate: float, flows: list[tuple[date, float]], base: date) -> float:
    acc = 0.0
    for d, amt in flows:
        days = days_between(d, base)
        if days == 0:
            continue
        years = days / 365.0
        acc -= js_div(amt * years, js_pow(1 + rate, years + 1))
    return acc


def compute_irr(flows: list[tuple[date, float]]) -> tuple[float | None, str]:
    """Returns (irr, how). `how` explains the outcome: newton | bisection | reason for null."""
    if len(flows) < 2:
        return None, "fewer than 2 cash flows (need at least one flow plus the valuation)"
    flows = sorted(flows, key=lambda f: f[0])  # stable, like Array.prototype.sort
    base = flows[0][0]
    if all(a >= 0 for _, a in flows) or all(a <= 0 for _, a in flows):
        return None, "all cash flows have the same sign"

    guess, low, high = 0.1, -0.9999, 10.0
    for _ in range(MAX_ITERATIONS):
        npv = _npv(guess, flows, base)
        der = _npv_derivative(guess, flows, base)
        if abs(npv) < TOLERANCE:
            return guess, "newton"
        if der == 0 or math.isnan(der):
            break
        nxt = guess - npv / der
        if math.isnan(nxt) or nxt <= low or nxt >= high:
            break
        guess = nxt

    npv_low = _npv(low, flows, base)
    npv_high = _npv(high, flows, base)
    if npv_low * npv_high > 0:
        return None, "no root between -99.99% and +1000% per year"
    for _ in range(MAX_ITERATIONS):
        mid = (low + high) / 2
        npv_mid = _npv(mid, flows, base)
        if abs(npv_mid) < TOLERANCE:
            return mid, "bisection"
        if npv_low * npv_mid < 0:
            high = mid
        else:
            low = mid
            npv_low = npv_mid
    return None, "did not converge (NPV tolerance 1e-7 not reached)"


def compute_simple_rate(cash_flows: list[dict], valuation: date, current_value: float) -> tuple[float | None, str, float]:
    """Returns (rate, reason, sum_weighted). Mirrors simpleRate.ts exactly."""
    if not cash_flows:
        return None, "no cash flows", 0.0
    srt = sorted(cash_flows, key=lambda c: c["date"])
    sum_w, bal = 0.0, 0.0
    last = parse_date(srt[0]["date"])
    for cf in srt:
        cur = parse_date(cf["date"])
        d = days_between(cur, last)
        if d > 0:
            if bal < 0:
                return None, "invested balance went negative (withdrew more than deposited)", sum_w
            sum_w += bal * d
        bal += cf["amount"] if cf["direction"] == "deposit" else -cf["amount"]
        last = cur
    final_days = days_between(valuation, last)
    if final_days > 0:
        if bal < 0:
            return None, "invested balance negative before valuation date", sum_w
        sum_w += bal * final_days
    profit = current_value - net_invested(cash_flows)
    if sum_w <= 0:
        return None, "balance x days is zero (e.g. valuation on the same day as the only deposit)", sum_w
    return profit * DAYS_IN_YEAR / sum_w, "ok", sum_w


def irr_flows(cash_flows: list[dict], valuation: date, current_value: float) -> list[tuple[date, float]]:
    out = [(parse_date(c["date"]), -c["amount"] if c["direction"] == "deposit" else c["amount"]) for c in cash_flows]
    out.append((valuation, current_value))
    return out


def snapshot_metrics(snap: dict, cash_flows: list[dict]) -> dict:
    """Port of computeSnapshotMetrics (as used by the main History table/chart)."""
    srt = sorted(cash_flows, key=lambda c: c["date"])
    vd = snap["valuationDate"]
    relevant = [c for c in srt if c["date"] <= vd]  # string compare, as in the app
    has_stored = is_number(snap.get("netInvested"))
    derived_net = net_invested(relevant)
    ni = snap["netInvested"] if has_stored else derived_net
    profit = snap["currentValue"] - ni
    irr = simple = None
    irr_how = simple_how = "no cash flows on or before this valuation date"
    vdate = parse_date(vd)
    if relevant and vdate:
        irr, irr_how = compute_irr(irr_flows(relevant, vdate, snap["currentValue"]))
        simple, simple_how, _ = compute_simple_rate(relevant, vdate, snap["currentValue"])
    return {
        "irr": irr, "irr_note": irr_how,
        "simpleRate": simple, "simpleRate_note": simple_how,
        "netInvested": ni, "netInvested_from_cashflows": derived_net,
        "hasStoredNetInvested": has_stored, "profit": profit,
        "relevantCashFlowCount": len(relevant),
    }


# --------------------------------------------------------------------------
# Import validators (exact error strings from the app)
# --------------------------------------------------------------------------
def _check_cash_flows(cfs: Any) -> str | None:
    if not isinstance(cfs, list):
        return "Invalid or missing cashFlows array in imported data."
    for i, cf in enumerate(cfs):
        if not isinstance(cf, dict):
            return f"Cash flow at index {i} is not an object."
        if not is_string(cf.get("date")):
            return f"Cash flow at index {i} has invalid or missing date."
        if not is_number(cf.get("amount")):
            return f"Cash flow at index {i} has invalid or missing amount."
        if cf.get("direction") not in ("deposit", "withdrawal"):
            return f"Cash flow at index {i} has invalid direction."
    return None


def check_main_import(raw: Any) -> str | None:
    if not isinstance(raw, dict):
        return "Imported data must be an object."
    if raw.get("version") != 1 or isinstance(raw.get("version"), bool):
        return "Unsupported scenario version. Expected version 1."
    err = _check_cash_flows(raw.get("cashFlows"))
    if err:
        return err
    vd = raw.get("valuationDate")
    if vd is not None and not is_string(vd):
        return "valuationDate must be a string or null."
    cv = raw.get("currentValue")
    if cv is not None and not is_number(cv):
        return "currentValue must be a number or null."
    if not isinstance(raw.get("history"), list):
        return "Invalid or missing history array in imported data."
    for i, h in enumerate(raw["history"]):
        if not isinstance(h, dict):
            return f"History entry at index {i} is not an object."
    return None


def check_summary_import(raw: Any) -> str | None:
    if not isinstance(raw, dict):
        return "Imported data must be an object."
    if raw.get("version") != 1 or isinstance(raw.get("version"), bool):
        return "Unsupported scenario version. Expected version 1."
    fn = raw.get("fundName")
    if not is_string(fn) or fn.strip() == "":
        return "Fund name is required and cannot be empty."
    err = _check_cash_flows(raw.get("cashFlows"))
    if err:
        return err
    hist = raw.get("history")
    if not isinstance(hist, list):
        return "Invalid or missing history array in imported data."
    if len(hist) == 0:
        return "History array cannot be empty. At least one snapshot is required."
    for i, h in enumerate(hist):
        if not isinstance(h, dict):
            return f"History entry at index {i} is not an object."
        if not is_string(h.get("valuationDate")):
            return f"History entry at index {i} has invalid or missing valuationDate."
        if not is_number(h.get("currentValue")):
            return f"History entry at index {i} has invalid or missing currentValue."
    return None


def summary_page_values(snap: dict, computed: dict) -> dict:
    """What the Summary page shows: stored legacy values win over computed ones (enrichHistorySnapshot)."""
    def pick(key: str) -> Any:
        v = snap.get(key, "__missing__")
        if key in ("irr", "simpleRate"):
            if is_number(v) or v is None:
                return v, True
            return computed[key], False
        if is_number(v):
            return v, True
        return computed[key], False

    irr, irr_s = pick("irr")
    sr, sr_s = pick("simpleRate")
    ni, ni_s = pick("netInvested")
    pr, pr_s = pick("profit")
    return {"irr": irr, "simpleRate": sr, "netInvested": ni, "profit": pr,
            "isDynamicallyCalculated": not (irr_s and sr_s)}


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------
def analyze(raw: Any, path: str, as_of: date) -> dict:
    res: dict[str, Any] = {"file": path, "issues": [], "notes": []}
    issue = lambda sev, msg: res["issues"].append({"severity": sev, "message": msg})  # noqa: E731

    res["mainImportError"] = check_main_import(raw)
    res["summaryImportError"] = check_summary_import(raw)
    if res["mainImportError"]:
        issue("error", f"The calculator's Import JSON would reject this file: {res['mainImportError']}")
    if res["summaryImportError"]:
        issue("error" if not res["mainImportError"] else "info",
              f"The Summary page would reject this file: {res['summaryImportError']}")
    if res["mainImportError"]:
        if isinstance(raw, dict) and "version" not in raw and isinstance(raw.get("cashFlows"), list) \
                and any(isinstance(c, dict) and "id" in c for c in raw["cashFlows"]):
            issue("info", "This looks like the app's localStorage state (key 'effective-interest-calculator-state-v1'), "
                          "not an Export JSON file. Adding \"version\": 1 at the top level makes it importable.")
        return res  # structure too broken to compute reliably

    fund = raw.get("fundName")
    res["fundName"] = fund.strip() if isinstance(fund, str) and fund.strip() else None
    known = {"version", "cashFlows", "valuationDate", "currentValue", "history", "fundName"}
    extra = sorted(set(raw) - known)
    if extra:
        issue("info", f"Unknown top-level keys (ignored by the app): {', '.join(extra)}")

    # ---- Cash flows
    cfs = raw["cashFlows"]
    bad_dates = [c["date"] for c in cfs if not ISO_DATE.match(c["date"]) or parse_date(c["date"]) is None]
    if bad_dates:
        issue("error", f"Cash flow dates not in valid YYYY-MM-DD form: {bad_dates}. The app would compute NaN/garbage for these.")
        res["notes"].append("Metrics skipped because some cash flow dates are invalid.")
        return res
    for i, c in enumerate(cfs):
        if c["amount"] <= 0:
            issue("warning", f"Cash flow #{i} ({c['date']}) has amount {c['amount']}. The UI expects > 0; import accepts it, but a zero/negative amount distorts the maths.")
    srt = sorted(cfs, key=lambda c: c["date"])
    if [c["date"] for c in cfs] != [c["date"] for c in srt]:
        res["notes"].append("Cash flows are not stored in date order; the app sorts them before calculating.")
    seen = {}
    for c in cfs:
        k = (c["date"], c["amount"], c["direction"])
        seen[k] = seen.get(k, 0) + 1
    dups = [k for k, n in seen.items() if n > 1]
    if dups:
        issue("warning", f"Identical cash flows appear more than once (possible double entry): {dups}")

    deposits = sum(c["amount"] for c in cfs if c["direction"] == "deposit")
    withdrawals = sum(c["amount"] for c in cfs if c["direction"] == "withdrawal")
    running, min_bal, min_date = 0.0, 0.0, None
    for c in srt:
        running += c["amount"] if c["direction"] == "deposit" else -c["amount"]
        if running < min_bal:
            min_bal, min_date = running, c["date"]
    if min_date:
        issue("warning", f"Invested balance goes negative ({min_bal:,.2f}) on {min_date}: more withdrawn than deposited. Simple rate will be N/A from then on.")
    res["cashFlows"] = {
        "count": len(cfs), "deposits": deposits, "withdrawals": withdrawals,
        "netInvested": deposits - withdrawals,
        "first": srt[0]["date"] if srt else None, "last": srt[-1]["date"] if srt else None,
        "sorted": srt,
    }

    # ---- Current scenario (top-level valuationDate/currentValue): the Results panel
    vd, cv = raw.get("valuationDate"), raw.get("currentValue")
    cur: dict[str, Any] = {"valuationDate": vd, "currentValue": cv}
    if vd is not None and parse_date(vd) is None:
        issue("error", f"Top-level valuationDate '{vd}' is not a valid date.")
    elif vd and cv is not None and srt:
        vdate = parse_date(vd)
        # useCalculator uses ALL cash flows here (no valuation-date filter)
        irr, how = compute_irr(irr_flows(srt, vdate, cv))
        sr, sr_how, _ = compute_simple_rate(srt, vdate, cv)
        ni = net_invested(srt)
        cur.update({"irr": irr, "irr_note": how, "simpleRate": sr, "simpleRate_note": sr_how,
                    "netInvested": ni, "profit": cv - ni,
                    "returnOnInvested": (cv - ni) / ni if ni > 0 else None,
                    "holdingDays": days_between(vdate, parse_date(srt[0]["date"]))})
        future = [c["date"] for c in srt if c["date"] > vd]
        if future:
            issue("warning", f"Cash flows dated after the top-level valuationDate {vd}: {future}. The live Results panel still includes them (snapshot rows exclude them).")
        if cv <= 0:
            issue("warning", "Top-level currentValue is <= 0; the app will not let a snapshot be saved with it.")
    if vd and parse_date(vd) and parse_date(vd) > as_of:
        issue("info", f"Top-level valuationDate {vd} is in the future relative to {as_of}.")
    res["current"] = cur
    res["notes"].append("On import the app restores valuationDate from the file; but on a normal page reload it resets the valuation date to today.")

    # ---- History snapshots
    hist = raw["history"]
    snaps = []
    for i, h in enumerate(hist):
        row: dict[str, Any] = {"index": i, "raw": h}
        if not is_string(h.get("valuationDate")) or parse_date(h["valuationDate"]) is None or not is_number(h.get("currentValue")):
            issue("error", f"Snapshot #{i} lacks a valid valuationDate/currentValue; the app cannot compute it (main view would crash or show NaN).")
            snaps.append(row)
            continue
        m = snapshot_metrics(h, cfs)
        row.update(m)
        row["summary"] = summary_page_values(h, m)
        legacy = [k for k in ("irr", "simpleRate", "profit") if k in h]
        row["legacyFields"] = legacy
        if not m["hasStoredNetInvested"]:
            issue("warning", f"Snapshot #{i} ({h['valuationDate']}) has no stored netInvested: the app derives it from cash flows and shows a ⚠️. Fine if no cash flows were edited since.")
        elif abs(m["netInvested"] - m["netInvested_from_cashflows"]) > 0.005:
            issue("warning", f"Snapshot #{i} ({h['valuationDate']}): stored netInvested {m['netInvested']:,.2f} ≠ {m['netInvested_from_cashflows']:,.2f} from cash flows up to that date. Profit uses the stored value but IRR/simple rate use the cash flows, so the row is internally inconsistent. Likely a cash flow was added/edited/backdated after the snapshot, or netInvested was hand-edited.")
        for k in legacy:
            stored, comp = h[k], m[k]
            differs = (stored is None) != (comp is None) or (stored is not None and comp is not None and abs(stored - comp) > (0.005 if k == "profit" else 5e-5))
            if differs:
                issue("warning", f"Snapshot #{i} ({h['valuationDate']}) carries legacy '{k}'={stored!r} but recomputation gives {comp!r}. The calculator shows the recomputed value; the Summary page shows the stored one.")
        if "calculationDateTime" not in h:
            issue("info", f"Snapshot #{i} has no calculationDateTime; the Summary page substitutes the import time.")
        else:
            try:
                cdt = datetime.fromisoformat(h["calculationDateTime"].replace("Z", "+00:00"))
                lag = (cdt.date() - parse_date(h["valuationDate"])).days
                row["calcLagDays"] = lag
                if lag > 7:
                    res["notes"].append(f"Snapshot #{i} was saved {lag} days after its valuation date (backfilled).")
                elif lag < -1:
                    issue("info", f"Snapshot #{i} was saved {-lag} days before its valuation date (forward-dated).")
            except (ValueError, AttributeError):
                issue("info", f"Snapshot #{i} calculationDateTime '{h.get('calculationDateTime')}' is not a valid ISO datetime.")
        if m["relevantCashFlowCount"] == 0:
            issue("warning", f"Snapshot #{i} ({h['valuationDate']}) predates every cash flow, so IRR and simple rate are N/A.")
        snaps.append(row)

    good = [s for s in snaps if "irr_note" in s]
    vds = [s["raw"]["valuationDate"] for s in good]
    if vds != sorted(vds):
        res["notes"].append("History is not in valuation-date order; the charts sort by valuationDate, the table keeps file order.")
    dup_vd = sorted({d for d in vds if vds.count(d) > 1})
    if dup_vd:
        issue("info", f"Multiple snapshots share a valuation date: {dup_vd}.")
    if len(good) < 2:
        res["notes"].append("Fewer than 2 snapshots: the app shows no trend chart.")
    if cur.get("valuationDate") and good:
        latest = max(good, key=lambda s: s["raw"]["valuationDate"])
        if latest["raw"]["valuationDate"] == cur["valuationDate"] and cur.get("currentValue") is not None \
                and abs(latest["raw"]["currentValue"] - cur["currentValue"]) > 0.005:
            issue("info", f"Top-level currentValue {cur['currentValue']} differs from the latest snapshot on the same date ({latest['raw']['currentValue']}).")

    # ---- Trend between consecutive snapshots (flow-adjusted)
    ordered = sorted(good, key=lambda s: s["raw"]["valuationDate"])
    periods = []
    for a, b in zip(ordered, ordered[1:]):
        da, db = a["raw"]["valuationDate"], b["raw"]["valuationDate"]
        flows_between = net_invested([c for c in srt if da < c["date"] <= db])
        gain = b["raw"]["currentValue"] - a["raw"]["currentValue"] - flows_between
        days = days_between(parse_date(db), parse_date(da))
        base = a["raw"]["currentValue"] + max(flows_between, 0)
        periods.append({"from": da, "to": db, "days": days, "netFlows": flows_between,
                        "marketGain": gain, "periodReturn": gain / base if base > 0 else None})
    res["snapshots"] = snaps
    res["periods"] = periods
    return res


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------
def pct(v: float | None) -> str:
    return "N/A" if v is None else f"{v * 100:.2f}%"


def money(v: float | None) -> str:
    return "—" if v is None else f"{v:,.2f}"


def render(res: dict) -> str:
    L: list[str] = []
    name = res.get("fundName") or "(no fundName)"
    L.append(f"# {name}  —  `{res['file']}`\n")
    L.append("## Importability")
    L.append(f"- Main calculator Import JSON: {'✅ accepted' if not res['mainImportError'] else '❌ ' + res['mainImportError']}")
    L.append(f"- Summary page import: {'✅ accepted' if not res['summaryImportError'] else '❌ ' + res['summaryImportError']}")
    if "cashFlows" in res:
        cf = res["cashFlows"]
        L.append("\n## Cash flows")
        L.append(f"{cf['count']} flows, {cf['first']} → {cf['last']} | deposits {money(cf['deposits'])} | withdrawals {money(cf['withdrawals'])} | net invested {money(cf['netInvested'])}\n")
        L.append("| # | Date | Direction | Amount | Running net invested |")
        L.append("|---|---|---|---:|---:|")
        run = 0.0
        for i, c in enumerate(cf["sorted"]):
            run += c["amount"] if c["direction"] == "deposit" else -c["amount"]
            L.append(f"| {i} | {c['date']} | {c['direction']} | {money(c['amount'])} | {money(run)} |")
    cur = res.get("current")
    if cur and "irr_note" in cur:
        L.append("\n## Current scenario (what the Results panel shows after import)")
        L.append(f"- Valuation date {cur['valuationDate']}, current value {money(cur['currentValue'])}, held {cur['holdingDays']} days since first flow")
        L.append(f"- Net invested {money(cur['netInvested'])} → profit {money(cur['profit'])}" +
                 (f" ({pct(cur['returnOnInvested'])} on net invested, not annualized)" if cur['returnOnInvested'] is not None else ""))
        L.append(f"- IRR (annualized, compounded): **{pct(cur['irr'])}**" + ("" if cur['irr'] is not None else f" — {cur['irr_note']}"))
        L.append(f"- Simple annual rate (balance × days): **{pct(cur['simpleRate'])}**" + ("" if cur['simpleRate'] is not None else f" — {cur['simpleRate_note']}"))
    elif cur:
        L.append(f"\n## Current scenario\n- valuationDate={cur.get('valuationDate')!r}, currentValue={cur.get('currentValue')!r}: not enough to compute live results.")
    snaps = [s for s in res.get("snapshots", []) if "irr_note" in s]
    if snaps:
        L.append("\n## History (recomputed exactly as the History table does)")
        L.append("| # | Valuation date | Saved at (UTC) | Value | Net invested | Profit | IRR | Simple | Flows used |")
        L.append("|---|---|---|---:|---:|---:|---:|---:|---:|")
        for s in snaps:
            r = s["raw"]
            ni = money(s["netInvested"]) + ("" if s["hasStoredNetInvested"] else " ⚠️")
            L.append(f"| {s['index']} | {r['valuationDate']} | {str(r.get('calculationDateTime', '—'))[:16].replace('T', ' ')} | {money(r['currentValue'])} | {ni} | {money(s['profit'])} | {pct(s['irr'])} | {pct(s['simpleRate'])} | {s['relevantCashFlowCount']} |")
        diff = [s for s in snaps if s["legacyFields"] or not s["hasStoredNetInvested"]]
        if any(s["summary"]["irr"] != s["irr"] or s["summary"]["simpleRate"] != s["simpleRate"] for s in diff):
            L.append("\nSummary page would show different values for some rows (it trusts stored legacy irr/simpleRate):")
            for s in diff:
                sv = s["summary"]
                L.append(f"- #{s['index']} {s['raw']['valuationDate']}: IRR {pct(sv['irr'])}, simple {pct(sv['simpleRate'])}{' ⚡' if sv['isDynamicallyCalculated'] else ''}")
    if res.get("periods"):
        L.append("\n## Between snapshots (value change minus new money)")
        L.append("| From | To | Days | Net new money | Market gain | Period return |")
        L.append("|---|---|---:|---:|---:|---:|")
        for p in res["periods"]:
            L.append(f"| {p['from']} | {p['to']} | {p['days']} | {money(p['netFlows'])} | {money(p['marketGain'])} | {pct(p['periodReturn'])} |")
    if res["issues"]:
        L.append("\n## Issues")
        icon = {"error": "❌", "warning": "⚠️", "info": "ℹ️"}
        for it in res["issues"]:
            L.append(f"- {icon[it['severity']]} {it['message']}")
    if res["notes"]:
        L.append("\n## Notes")
        L.extend(f"- {n}" for n in res["notes"])
    return "\n".join(L)


def render_comparison(results: list[dict]) -> str:
    funds: dict[str, dict] = {}
    for r in results:
        if r.get("summaryImportError") or not r.get("fundName"):
            continue
        funds[r["fundName"].lower()] = r  # later file replaces, case-insensitive
    if len(funds) < 2:
        return ""
    L = ["# Cross-fund comparison (Summary page view, latest snapshot per fund)\n",
         "| Fund | Latest valuation | Value | Net invested | Profit | IRR | Simple | Snapshots |",
         "|---|---|---:|---:|---:|---:|---:|---:|"]
    rows = []
    for r in funds.values():
        snaps = [s for s in r["snapshots"] if "summary" in s]
        if not snaps:
            continue
        # Summary page labels "last" by file order; we show latest by valuationDate.
        last = max(snaps, key=lambda s: s["raw"]["valuationDate"])
        sv = last["summary"]
        rows.append((sv["irr"] if sv["irr"] is not None else -math.inf, r["fundName"], last, sv, len(snaps)))
    for _, name, last, sv, n in sorted(rows, key=lambda x: x[0], reverse=True):
        L.append(f"| {name} | {last['raw']['valuationDate']} | {money(last['raw']['currentValue'])} | {money(sv['netInvested'])} | {money(sv['profit'])} | {pct(sv['irr'])} | {pct(sv['simpleRate'])} | {n} |")
    tot_v = sum(x[2]["raw"]["currentValue"] for x in rows)
    tot_n = sum(x[3]["netInvested"] for x in rows)
    L.append(f"\nTotal across funds: value {money(tot_v)}, net invested {money(tot_n)}, profit {money(tot_v - tot_n)} (latest dates differ per fund).")
    dropped = [r["file"] for r in results if r.get("summaryImportError")]
    if dropped:
        L.append(f"Excluded (Summary page would reject): {', '.join(dropped)}")
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+")
    ap.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    ap.add_argument("--as-of", help="treat this date as today (YYYY-MM-DD)")
    a = ap.parse_args()
    as_of = date.fromisoformat(a.as_of) if a.as_of else datetime.now(timezone.utc).date()

    results = []
    for f in a.files:
        try:
            with open(f, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, json.JSONDecodeError) as e:
            results.append({"file": f, "mainImportError": f"Not readable as JSON: {e}", "summaryImportError": "Not readable as JSON",
                            "issues": [{"severity": "error", "message": f"File is not valid JSON: {e}"}], "notes": []})
            continue
        results.append(analyze(raw, f, as_of))

    if a.json:
        print(json.dumps(results if len(results) > 1 else results[0], indent=2, default=str))
    else:
        print("\n\n---\n\n".join(render(r) for r in results))
        comp = render_comparison(results)
        if comp:
            print("\n\n---\n\n" + comp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
