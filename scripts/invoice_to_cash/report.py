"""Render a Result as JSON and Markdown. The report holds customer data: write it outside git."""
from __future__ import annotations

import json

from .reconcile import CATEGORY_ORDER, PROPOSALS, Result

TITLES = {
    "INVOICE_DUE": "Invoice due (create or send)",
    "ACCEPTED_NOT_INVOICED": "Accepted but not invoiced",
    "PAYMENT_OVERDUE": "Payment overdue",
    "UNCLEAR": "Unmatched or unclear (needs a human fact, no amount guessed)",
}


def to_json(r: Result) -> str:
    return json.dumps({"asof": r.asof.isoformat(), "source_status": r.source_status, "findings": [f.to_dict() for f in r.findings],
                       "traces": r.traces, "baseline": r.baseline, "dependencies": r.dependencies, "proposals": PROPOSALS},
                      ensure_ascii=False, indent=1, default=str)


def to_markdown(r: Result) -> str:
    L = [f"# Invoice-to-cash reconcile {r.asof}", "",
         "Read-only. Sources: Fedha (invoices, contracts, periods), Clients (agreements, due list, synced invoices). "
         "Nothing was written, sent or booked. Amounts are shown only where a source states them; conflicts are listed, never resolved by guessing.", ""]
    L += ["Sources read: " + ", ".join(f"{k}={v}" for k, v in r.source_status.items()), ""]
    for cat in CATEGORY_ORDER:
        items = [f for f in r.findings if f.category == cat]
        L += [f"## {TITLES[cat]} ({len(items)})", ""]
        if not items:
            L += ["None.", ""]
            continue
        L += ["| # | Customer | What | Amount | Days | Responsible | Next action | Sources |", "|---|---|---|---|---|---|---|---|"]
        for n, f in enumerate(items, 1):
            amt = (f"EUR {f.amount_excl} excl." if f.amount_excl is not None else "") + (" / " if f.amount_excl is not None and f.amount_incl is not None else "") \
                + (f"EUR {f.amount_incl} incl." if f.amount_incl is not None else "") or "unknown"
            notes = ("<br>" + "<br>".join("note: " + x for x in f.notes)) if f.notes else ""
            L.append(f"| {n} | {f.client or '?'} | {f.title}{notes} | {amt} | {f.days if f.days is not None else ''} | {f.responsible} | {f.next_action} | "
                     f"{', '.join(f.sources[:5])}{' ...' if len(f.sources) > 5 else ''} |")
        L.append("")
    L += ["## End-to-end traces", ""]
    for t in r.traces:
        L.append(f"### {t['verdict']}: {t['subject']} ({t['kind']})")
        for c in t["checks"]:
            L.append(f"- {c['status'].upper()}: {c['check']} - {c['detail']}")
        L.append("")
    b = r.baseline
    L += ["## Baseline", "", "```json", json.dumps(b, ensure_ascii=False, indent=1, default=str), "```", "",
          "## Proposed measurable improvements (proposals, to validate with Martien and Sandra)", ""]
    for p in PROPOSALS:
        L.append(f"- {p['id']}: {p['what']} Measure: {p['measure']}. Target: {p['target']}.")
    L += ["", "## Dependencies and blockers", ""]
    for d in r.dependencies:
        L.append(f"- {d['id']} ({d['blocking']}): {d['what']}")
    L.append("")
    return "\n".join(L)
