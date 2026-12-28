# Export file format (version 1)

Produced by **Export JSON** in the Effective Interest Rate Calculator
(`buildExportJson` in `src/domain/jsonSchema.ts`). Downloaded as
`<fundName with non [A-Za-z0-9_-] runs replaced by _>_<YYYY-MM-DD>.json`, or
`effective-interest-scenario_<YYYY-MM-DD>.json` if no fund name is set. The date is
the export day (UTC), not the valuation date.

```jsonc
{
  "version": 1,                       // must be exactly 1, or both importers reject the file
  "cashFlows": [                      // the user's transactions, in entry order (not necessarily sorted)
    { "date": "2025-06-01",           // YYYY-MM-DD
      "amount": 10000,                // positive number; direction gives the sign
      "direction": "deposit" }        // "deposit" (money in) | "withdrawal" (money out)
  ],
  "valuationDate": "2026-01-15",      // the "as of" date in the form at export time (string or null)
  "currentValue": 8500,               // fund value on valuationDate (number or null)
  "history": [                        // saved snapshots, in save order
    { "calculationDateTime": "2026-01-15T10:00:00.000Z", // when "Calculate & Save Snapshot" was clicked (UTC)
      "valuationDate": "2026-01-15",  // the as-of date of that snapshot
      "currentValue": 8500,           // the value entered for it
      "netInvested": 8000 }           // deposits - withdrawals at save time (optional; missing in older files)
  ],
  "fundName": "Gamma Balanced Fund"   // string or null; required (non-empty) by the Summary page only
}
```

The `id` of each cash flow is removed on export and a new one is generated on import.

## What is *not* in the file

IRR, simple rate and profit are **never stored** in current exports. The app
recomputes them each time it renders:

| Where | Cash flows used | netInvested used | Function |
|---|---|---|---|
| Results panel (live) | **all** cash flows, even ones dated after `valuationDate` | computed from all flows | `useCalculator` |
| History table and chart | only flows with `date <= snapshot.valuationDate` (string comparison) | stored value if present, otherwise computed from those flows | `computeSnapshotMetrics` |
| Summary page | same as History | same, **but stored legacy `irr`/`simpleRate`/`profit` win if present** | `parseSummaryFundJson` → `enrichHistorySnapshot` |

Consequences worth explaining to users:

- **Profit** for a snapshot is `currentValue - netInvested` (the stored value). **IRR and simple rate** come from the cash-flow list. If the stored `netInvested` disagrees with the cash flows up to that date, the profit and the rates on that row tell different stories.
- Editing or backdating a cash flow after a snapshot was saved changes that snapshot's IRR and simple rate, but not its stored netInvested or profit.
- A snapshot dated before the first cash flow has no relevant flows, so its IRR and simple rate are N/A.

## Legacy fields

Older versions wrote `irr`, `simpleRate`, `profit` (and sometimes left out `netInvested`)
in each history entry. The importers still accept these:

- The main calculator **ignores** them and recomputes everything.
- The Summary page **uses them as stored**. If all four fields are present the row is used exactly as stored. Otherwise the missing ones are computed, and the fund gets a ⚡ marker when irr or simpleRate had to be computed.
- If you edit a snapshot in the History table, its legacy fields are removed.

A snapshot without `netInvested` gets ⚠️ in the History table ("Calculated from current
cash flows. Click edit to set a fixed value.").

## Import validation (exact error messages)

Main calculator (`parseImportedJson`) checks these in order:
1. `Imported data must be an object.`
2. `Unsupported scenario version. Expected version 1.`
3. `Invalid or missing cashFlows array in imported data.`
4. `Cash flow at index N is not an object.` / `... has invalid or missing date.` / `... has invalid or missing amount.` / `... has invalid direction.`
5. `valuationDate must be a string or null.`
6. `currentValue must be a number or null.`
7. `Invalid or missing history array in imported data.`
8. `History entry at index N is not an object.`

The main importer does **not** check date formats, positive amounts, or the contents of history entries. A malformed date passes import and then yields NaN or N/A results.

Summary page (`parseSummaryFundJson`) adds these checks: `Fund name is required and cannot be empty.`
(checked right after version), `History array cannot be empty. At least one snapshot is required.`,
`History entry at index N has invalid or missing valuationDate.`, `... has invalid or missing currentValue.`
It deduplicates funds by `fundName` case-insensitively; the file imported later replaces the earlier one.

## Not an export: localStorage state

The autosave under key `effective-interest-calculator-state-v1` has the same shape plus an `id` on each cash flow and **no `version`**. Adding `"version": 1` makes it importable.

## The maths (for explaining results)

**IRR (XIRR-style, money-weighted, annualized and compounded).** Deposits are negative, withdrawals positive, and `currentValue` is a final positive flow on the valuation date. Solve `Σ CF_i / (1+R)^(days_i/365) = 0`, where days are counted from the earliest flow. The solver uses Newton–Raphson from 10%, then falls back to bisection on [-99.99%, +1000%] with |NPV| tolerance 1e-7 and 100 iterations each. It returns null when there are fewer than 2 flows, all flows have the same sign, there is no root in range, or it does not converge. With very short holding periods (days or weeks) annualizing magnifies small moves, so a 1% gain over 10 days shows as roughly 44% IRR.

**Simple annual rate (balance × days).** `profit × 365 / Σ(balance_j × days_j)`. Here balance is the running net invested between events and profit is `currentValue - net invested from the flows`. It returns null if the balance goes negative over any period or if Σ ≤ 0 (for example, valuation on the same day as the only deposit). It is usually a little below the IRR for a gain and a little above it for a loss, because it does not compound.

The app shows rates as `(x*100).toFixed(2)%`, money with up to 2 decimals in the user's locale, and `N/A` for null.
