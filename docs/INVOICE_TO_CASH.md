# Invoice-to-cash verification (jw-11107, WF-01)

Read-only reconcile of what we agreed (Clients) against what the books say (Fedha), a deduplicated action list, end-to-end traces,
a baseline, and an approval-gated path that can only create **Draft** invoices. Code: `scripts/invoice_to_cash/`.
It extends the existing pieces and replaces none of them: Clients `/api/agreements`, `/api/invoicing/due` and the Fedha sync
(jw-8360/8361), Fedha `/contracts/overview`, `/contracts/missing-invoices` and `/contracts/create-missing-invoice`.

## Run it (from `scripts/`)

```
python -m invoice_to_cash report --out <dir outside git> [--asof 2026-12-26] [--save-snapshot <dir>] [--delivery-proposals file.json]
python -m invoice_to_cash report --out <dir> --snapshot <dir>               # offline, from a saved snapshot
python -m pytest invoice_to_cash/tests -q
```

Live mode reads the vault (read-only Fedha key 9/468, Clients login 12/439) with stdout suppressed, and only issues GET requests plus the
Clients login POST (a test enforces this). The report and snapshots contain customer data: keep them out of git.

## What the list contains

| Category | Rule |
|---|---|
| `PAYMENT_OVERDUE` | Fedha Sent/Overdue invoice, outstanding > 0, due date passed; one item per customer |
| `INVOICE_DUE` | Draft invoice waiting for approval; Fedha contract period without invoice (invoice day passed); Clients "Due" service |
| `ACCEPTED_NOT_INVOICED` | Active one-off service in Clients without a matching Fedha invoice; Delivery milestone accepted and approved but not invoiced |
| `UNCLEAR` | Sources conflict or a link is missing. Amounts are listed per source, never chosen. Includes unlinked Fedha contacts with money open or recent activity, Proposed services, paid date without payment |

Dedupe: findings share a key per invoice or per customer and month; a draft that has the agreed amount in a period absorbs that period's item.
Every item has sources, responsible person (basis: interview 25-26 Dec 2026 and jw-9843, not confirmed ownership) and a next action.

## Draft and approval path

`propose` (ledger only) -> `approve --approved-by martien|sandra --approval-ref <link>` -> `apply` (creates a Draft in Fedha, nothing else).

- Only conflict-free findings can be proposed. Re-running never duplicates (proposal id is derived from the finding key; Fedha refuses a period that already has an invoice).
- `apply` accepts localhost only. Any other host needs `--allow-host <host>` **and** `--write-approval-ref`, which is the approval for writing to that system.
- It never calls send, status, pay, cancel or delete, and verifies afterwards that the invoice is a Draft with no `lastSentAt`.
- The ledger records who approved and with which reference. It cannot prove identity; the real gates are the Draft status and the host guard. Sending stays a deliberate action in Fedha by Martien.

Local demo with a scratch Fedha: `demo/seed_local_fedha.py` plus `demo/clients_snapshot/` (synthetic customer, never real data).

## Known limits

- Delivery invoice moments (jw-8685/8694) are not built: milestones are only covered through Clients one-off services; `--delivery-proposals` accepts
  `[{id,title,trigger,state,accepted,amount,invoiceNumber,client}]` once that endpoint exists.
- Payment matching against the bank is not checked: the read-only Fedha key has no transactions scope. Paid status relies on Fedha itself.
- "Accepted" for a one-off is service status Active in Clients, not a checked signed document.
- Baseline lag samples are few; admin effort is not measured by any system (see the report's proposals P1 to P6).
