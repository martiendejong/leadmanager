"""Invoice-to-cash reconcile (jw-11107, WF-01). Pure logic: no network, no clock, no secrets.

Takes read-only snapshots of what we agreed (Clients agreements and due list, optional Delivery invoice
moments) and what the books say (Fedha invoices, contracts and their period overview) and produces:

  * one deduplicated action list in four categories (INVOICE_DUE, ACCEPTED_NOT_INVOICED, PAYMENT_OVERDUE, UNCLEAR),
  * end-to-end traces of agreements (agreement -> contract -> invoice -> sent proof -> payment),
  * a baseline (lag from agreed invoice moment to invoice, open and unmatched items, send proof).

Rules: never guess an amount. When two sources disagree, or a link is missing, the item becomes UNCLEAR with
the conflicting values listed. Nothing here writes anywhere; drafting lives in draft.py behind approval.
"""
from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable, Optional

INVOICE_DUE = "INVOICE_DUE"
ACCEPTED_NOT_INVOICED = "ACCEPTED_NOT_INVOICED"
PAYMENT_OVERDUE = "PAYMENT_OVERDUE"
UNCLEAR = "UNCLEAR"
CATEGORY_ORDER = [PAYMENT_OVERDUE, INVOICE_DUE, ACCEPTED_NOT_INVOICED, UNCLEAR]

# Fedha InvoiceStatus enum
DRAFT, SENT, PAID, OVERDUE, CANCELLED = 1, 2, 3, 4, 5

# Fedha only stamps lastSentAt for invoices sent after this date (jw-8361); older ones are "send unknown".
SEND_STAMP_SINCE = date(2026, 11, 25)
STALE_DRAFT_DAYS = 14

# Responsibility comes from the interview of 25-26 Dec 2026 ("meestal doe ik het of vraag ik Sandra") and
# jw-9843 (Martien approves sending, Sandra works in Fedha). It is recorded as such, not as confirmed ownership.
RESP_BASIS = "interview 2026-12-25 + jw-9843; unconfirmed beyond that"
RESPONSIBLE = {
    INVOICE_DUE: "Martien approves and sends; Sandra prepares in Fedha",
    ACCEPTED_NOT_INVOICED: "Martien decides the invoice moment; Sandra prepares in Fedha",
    PAYMENT_OVERDUE: "Martien (customer contact); Sandra tracks payment in Fedha",
    UNCLEAR: "Sandra resolves administration links; Martien confirms agreement facts",
}

# Name aliases already used by the Clients sync (docs/FEDHA_SYNC.md); extended through input data if needed.
DEFAULT_ALIASES = {"persch art international": "persch art", "giethoorn hospitality": "port of giethoorn"}

D0 = Decimal("0")


def money(v: Any) -> Optional[Decimal]:
    if v is None or v == "":
        return None
    return Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def pdate(v: Any) -> Optional[date]:
    if not v:
        return None
    if isinstance(v, date) and not isinstance(v, datetime):
        return v
    if isinstance(v, datetime):
        return v.date()
    s = str(v).replace("Z", "")
    return datetime.fromisoformat(s.split(".")[0]).date()


def norm_name(name: str, aliases: dict[str, str]) -> str:
    n = re.sub(r"\b(b\.?v\.?|international|holding|v\.o\.f\.?)\b", " ", (name or "").lower())
    n = re.sub(r"[^a-z0-9 ]+", " ", n)
    n = re.sub(r"\s+", " ", n).strip()
    full = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower())).strip()
    return aliases.get(full, aliases.get(n, n))


def ym(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


@dataclass
class Finding:
    key: str
    category: str
    title: str
    client: Optional[str] = None
    amount_excl: Optional[Decimal] = None
    amount_incl: Optional[Decimal] = None
    due_date: Optional[date] = None
    days: Optional[int] = None          # days overdue / days waiting
    sources: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    conflict: bool = False
    confidence: str = "high"            # high | medium | low
    next_action: str = ""
    draftable: Optional[dict] = None    # input for draft.py; only set when there is no conflict
    responsible: str = ""
    responsible_basis: str = RESP_BASIS

    def to_dict(self) -> dict:
        d = asdict(self)
        for k in ("amount_excl", "amount_incl"):
            d[k] = str(d[k]) if d[k] is not None else None
        d["due_date"] = d["due_date"].isoformat() if d["due_date"] else None
        return d


@dataclass
class Inputs:
    asof: date
    fedha_invoices: list[dict]
    fedha_contracts: list[dict] = field(default_factory=list)
    fedha_overview: list[dict] = field(default_factory=list)
    clients_agreements: list[dict] = field(default_factory=list)
    clients_due: list[dict] = field(default_factory=list)
    clients_invoices: dict[str, list[dict]] = field(default_factory=dict)  # clientId -> ClientInvoice list
    sync_unmatched: list[dict] = field(default_factory=list)
    clients_list: list[dict] = field(default_factory=list)   # /api/clients, only used for link hints
    delivery_proposals: Optional[list[dict]] = None   # None = source not available (jw-8685 not built)
    aliases: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_ALIASES))


@dataclass
class Result:
    asof: date
    findings: list[Finding]
    traces: list[dict]
    baseline: dict
    dependencies: list[dict]
    source_status: dict


class Ctx:
    """Lookup tables derived once from the inputs."""

    def __init__(self, inp: Inputs):
        self.inp = inp
        self.asof = inp.asof
        self.invoices = [i for i in inp.fedha_invoices]
        self.live_invoices = [i for i in self.invoices if i["status"] != CANCELLED]
        self.invoice_by_number = {str(i["invoiceNumber"]): i for i in self.invoices}
        self.contact_name = {i["contactId"]: i.get("contactName") for i in self.invoices if i.get("contactId")}
        for c in list(inp.fedha_contracts) + list(inp.fedha_overview):
            if c.get("contactName"):
                self.contact_name.setdefault(c["contactId"], c["contactName"])
        self.client_name = {c["clientId"]: c["clientName"] for c in inp.clients_agreements}
        self.agreements = {c["clientId"]: c for c in inp.clients_agreements}

        # contact -> client: (1) Clients invoices with sourceRef fedha:<number> (explicit link), (2) normalised name.
        self.contact_to_client: dict[int, tuple[str, str]] = {}
        for cid, invs in inp.clients_invoices.items():
            for ci in invs:
                ref = (ci.get("sourceRef") or "")
                if ref.startswith("fedha:"):
                    fi = self.invoice_by_number.get(ref.split(":", 1)[1])
                    if fi and fi.get("contactId"):
                        self.contact_to_client.setdefault(fi["contactId"], (cid, "linked invoice " + ref))
        by_norm = {norm_name(n, inp.aliases): cid for cid, n in self.client_name.items()}
        for ct, name in self.contact_name.items():
            if ct in self.contact_to_client:
                continue
            cid = by_norm.get(norm_name(name or "", inp.aliases))
            if cid:
                self.contact_to_client[ct] = (cid, "name match")
        self.unmatched_contacts = {u["fedhaContactId"]: u for u in inp.sync_unmatched}
        self.inp_unmatched = dict(self.unmatched_contacts)
        for ct in list(self.contact_to_client):
            self.unmatched_contacts.pop(ct, None)
        self.client_contacts: dict[str, list[int]] = {}
        for ct, (cid, _) in self.contact_to_client.items():
            self.client_contacts.setdefault(cid, []).append(ct)

    def link_hint(self, contact_id: int) -> Optional[str]:
        """Suggest (never apply) a Clients client for an unlinked Fedha contact, from the client's primary contact name."""
        toks = {t for t in re.split(r"[^a-z]+", ((self.inp_unmatched.get(contact_id) or {}).get("name") or self.contact_name.get(contact_id) or "").lower()) if len(t) >= 4}
        for c in self.inp.clients_list:
            ctoks = {t for t in re.split(r"[^a-z]+", (c.get("primaryContactName") or "").lower()) if len(t) >= 4}
            if toks & ctoks:
                return f"possible link: Clients client '{c['name']}' (primary contact '{c.get('primaryContactName')}'); confirm before linking"
        return None

    def label_for_contact(self, contact_id: int) -> str:
        if contact_id in self.contact_to_client:
            return self.client_name.get(self.contact_to_client[contact_id][0], self.contact_name.get(contact_id, "?"))
        return (self.contact_name.get(contact_id) or f"contact {contact_id}") + " (no Clients client)"

    def invoices_for_client(self, client_id: str) -> list[dict]:
        cts = set(self.client_contacts.get(client_id, []))
        return [i for i in self.live_invoices if i.get("contactId") in cts]


# ---------------------------------------------------------------- generators

def _fin(key, category, title, **kw) -> Finding:
    f = Finding(key=key, category=category, title=title, **kw)
    f.responsible = RESPONSIBLE[category]
    return f


def find_receivables(ctx: Ctx) -> list[Finding]:
    """Overdue payments, one item per customer (many small old invoices must not flood the list)."""
    groups: dict[int, list[dict]] = {}
    for i in ctx.invoices:
        if i["status"] in (SENT, OVERDUE) and (money(i.get("outstandingAmount")) or D0) > 0:
            due = pdate(i.get("dueDate"))
            if due and due < ctx.asof:
                groups.setdefault(i["contactId"], []).append(i)
    out = []
    for ct, invs in groups.items():
        total = sum((money(i["outstandingAmount"]) for i in invs), D0)
        days = max((ctx.asof - pdate(i["dueDate"])).days for i in invs)
        nums = ", ".join(str(i["invoiceNumber"]) for i in sorted(invs, key=lambda x: pdate(x["dueDate"])))
        f = _fin(f"ar:{ct}", PAYMENT_OVERDUE,
                 f"{len(invs)} overdue invoice(s) EUR {total} incl. VAT ({nums})",
                 client=ctx.label_for_contact(ct), amount_incl=total, days=days,
                 due_date=min(pdate(i["dueDate"]) for i in invs),
                 sources=[f"fedha:invoice:{i['invoiceNumber']}" for i in invs],
                 next_action="Check payment in the bank, then chase (reminder level per jw-8603 once built)")
        for i in invs:
            n = i["invoiceNumber"]
            if pdate(i.get("paidDate")):
                f.conflict = True
                f.notes.append(f"{n}: paidDate {pdate(i['paidDate'])} is set but EUR {money(i['outstandingAmount'])} is still outstanding "
                               "(paidAmount " + str(money(i.get("paidAmount")) or D0) + "); verify against the bank before chasing")
            if (money(i.get("paidAmount")) or D0) > 0 and not pdate(i.get("paidDate")):
                f.notes.append(f"{n}: partial payment of EUR {money(i['paidAmount'])} recorded")
            if not i.get("lastSentAt") and pdate(i["invoiceDate"]) >= SEND_STAMP_SINCE:
                f.confidence = "medium"
                f.notes.append(f"{n}: no lastSentAt although dated after send stamping started; sending is not proven")
            elif not i.get("lastSentAt"):
                f.confidence = "medium"
                f.notes.append(f"{n}: send date unknown (invoice predates send stamping)")
        if ct in ctx.unmatched_contacts:
            f.notes.append("Fedha contact has no Clients client (jw-8361/8360 sync list)")
            if ctx.link_hint(ct):
                f.notes.append(ctx.link_hint(ct))
        out.append(f)
    return out


def find_drafts(ctx: Ctx) -> list[Finding]:
    out = []
    drafts = [i for i in ctx.invoices if i["status"] == DRAFT]
    for i in drafts:
        age = (ctx.asof - pdate(i["invoiceDate"])).days
        sub = money(i["subtotal"])
        f = _fin(f"inv:{i['invoiceNumber']}", INVOICE_DUE,
                 f"Draft invoice {i['invoiceNumber']} EUR {sub} excl. VAT waiting for approval and sending ({(i.get('description') or '')[:60]})",
                 client=ctx.label_for_contact(i["contactId"]), amount_excl=sub, amount_incl=money(i["total"]),
                 due_date=pdate(i["invoiceDate"]), days=max(age, 0), sources=[f"fedha:invoice:{i['invoiceNumber']}"],
                 next_action="Martien reviews the draft in Fedha and sends it (or cancels it)")
        if age > STALE_DRAFT_DAYS:
            f.notes.append(f"draft is {age} days old")
        for j in drafts:
            if j is not i and j["contactId"] == i["contactId"] and money(j["subtotal"]) == sub \
                    and abs((pdate(j["invoiceDate"]) - pdate(i["invoiceDate"])).days) <= 45:
                f.notes.append(f"same customer and amount as draft {j['invoiceNumber']}: possible duplicate, check before sending")
        if i["contactId"] in ctx.unmatched_contacts and ctx.link_hint(i["contactId"]):
            f.notes.append("Fedha contact has no Clients client; " + ctx.link_hint(i["contactId"]))
        out.append(f)
    return out


_NL_MONTHS = {"januari": 1, "februari": 2, "maart": 3, "april": 4, "mei": 5, "juni": 6, "juli": 7, "augustus": 8, "september": 9,
              "oktober": 10, "november": 11, "december": 12}


def invoice_periods(inv: dict) -> set[str]:
    """Months an invoice is for: the Dutch month names (and year) in its description, else the invoice date's month."""
    desc = (inv.get("description") or "").lower()
    months = [n for w, n in _NL_MONTHS.items() if re.search("(?<![a-z])" + w + "(?![a-z])", desc)]
    years = re.findall(r"(?<!\d)(20\d\d)(?!\d)", desc)
    d = pdate(inv["invoiceDate"])
    if months:
        y = int(years[-1]) if years else d.year
        return {f"{y:04d}-{m:02d}" for m in months}
    return {ym(d)}


def _covering_invoices(ctx: Ctx, contact_id: Optional[int], start: date, end: date) -> list[dict]:
    if contact_id is None:
        return []
    wanted, d = set(), start.replace(day=1)
    while d <= end:
        wanted.add(ym(d))
        d = (d + timedelta(days=32)).replace(day=1)
    return [i for i in ctx.live_invoices if i.get("contactId") == contact_id and invoice_periods(i) & wanted]


def _month_end(d: date) -> date:
    n = d.replace(day=28) + timedelta(days=4)
    return n - timedelta(days=n.day)


def _classify_overlap(ctx: Ctx, contact_id: Optional[int], start: date, end: date, amt: Optional[Decimal]):
    """('covered', invoice) when exactly one invoice in the period carries the agreed amount, ('overlap', [invoices]) when others
    exist, else (None, [])."""
    inv = _covering_invoices(ctx, contact_id, start, end)
    if not inv:
        return None, []
    exact = [i for i in inv if amt is not None and money(i["subtotal"]) == amt]
    if len(inv) == 1 and len(exact) == 1:
        return "covered", exact[0]
    return "overlap", inv


def find_contract_periods(ctx: Ctx, due_key_by_cm: dict) -> list[Finding]:
    out = []
    for c in ctx.inp.fedha_overview:
        if not c.get("isActive", True):
            continue
        ct = c["contactId"]
        cl = ctx.contact_to_client.get(ct)
        amt = money(c["amount"])
        vat = Decimal(str(c.get("vatRate", 21)))
        inv_day = next((x.get("invoiceDay") for x in ctx.inp.fedha_contracts if x["id"] == c["contractId"]), 1) or 1
        for p in c.get("periods", []):
            if not p.get("missing"):
                continue
            ps = pdate(p["periodStart"])
            due = ps.replace(day=min(inv_day, _month_end(ps).day))
            if due > ctx.asof:
                continue
            key = due_key_by_cm.get((ct, ym(ps)), f"due:c{ct}:{ym(ps)}")
            f = _fin(key, INVOICE_DUE, f"Recurring period {ym(ps)} of contract '{c['title']}' has no invoice",
                     client=ctx.label_for_contact(ct), amount_excl=amt, amount_incl=(amt * (1 + vat / 100)).quantize(Decimal("0.01")),
                     due_date=due, days=(ctx.asof - due).days, sources=[f"fedha:contract:{c['contractId']}:{ym(ps)}"],
                     next_action="Prepare the draft in Fedha (draft path: draft.py), Martien approves before sending")
            kind, overlap = _classify_overlap(ctx, ct, ps, _month_end(ps), amt)
            if kind == "covered":
                if overlap["status"] == DRAFT:   # the draft is that period's invoice: report it once, under the draft
                    f.key = f"inv:{overlap['invoiceNumber']}"
                    f.title = f"Period {ym(ps)} of contract '{c['title']}' is covered by draft {overlap['invoiceNumber']}, not yet linked to the contract"
                    f.notes.append("draft invoice has the agreed amount in this period")
                    f.sources.append(f"fedha:invoice:{overlap['invoiceNumber']}")
                    out.append(f)
                continue
            if kind == "overlap":
                f.conflict = True
                f.notes.append("not linked to the contract but invoice(s) for this customer exist in the period: "
                               + ", ".join(f"{i['invoiceNumber']} (EUR {money(i['total'])} incl., status {i['status']})" for i in overlap)
                               + "; it may already cover this period")
            if cl:
                agreed = _active_monthly(ctx, cl[0])
                if agreed is not None and c.get("frequency") == 1 and agreed != amt:
                    f.conflict = True
                    f.notes.append(f"amount differs: Fedha contract EUR {amt}/month vs Clients active monthly agreements EUR {agreed}/month")
                f.sources.append(f"clients:agreement:{ctx.client_name[cl[0]]}")
            else:
                f.conflict = True
                f.notes.append("Fedha contact is not linked to a Clients client; the agreed amount cannot be cross-checked")
            if not f.conflict:
                f.draftable = {"kind": "contract_period", "contractId": c["contractId"], "periodDate": ps.isoformat(), "contactId": ct}
            out.append(f)
    return out


def _active_monthly(ctx: Ctx, client_id: str) -> Optional[Decimal]:
    tot, seen = D0, False
    for s in ctx.agreements[client_id].get("services", []):
        if s["status"] == "Active" and s["billingInterval"] == "Monthly":
            a = money(s.get("billingAmount") if s.get("billingAmount") is not None else s.get("monthlyAmount"))
            if a is not None:
                tot += a
                seen = True
    return tot if seen else None


def find_clients_due(ctx: Ctx) -> tuple[list[Finding], dict]:
    out, keymap = [], {}
    for grp in ctx.inp.clients_due:
        cid = grp["clientId"]
        cts = ctx.client_contacts.get(cid, [])
        for it in grp["items"]:
            st = it["state"]
            if it.get("interval") == "OneOff":
                continue  # one-off agreements are matched against Fedha invoices in find_one_off_and_proposed
            if st == "Due" and not pdate(it.get("periodStart")):
                out.append(_fin(f"svc:{it['serviceId'][:8]}", UNCLEAR, f"Service '{it['serviceName']}' is Due but Clients gives no period start",
                                client=grp["clientName"], sources=[f"clients:due:{it['serviceId']}"], conflict=True,
                                next_action="Martien adds the start date in Clients"))
                continue
            if st == "Due":
                ps = pdate(it["periodStart"])
                ct = cts[0] if len(cts) == 1 else None
                key = f"due:c{ct}:{ym(ps)}" if ct is not None else f"due:k{cid[:8]}:{ym(ps)}:{it['serviceId'][:8]}"
                if ct is not None:
                    keymap[(ct, ym(ps))] = key
                amt = money(it["amountExclVat"])
                f = _fin(key, INVOICE_DUE, f"'{it['serviceName']}' period {ps} to {pdate(it['periodEnd'])} is due according to the agreement",
                         client=grp["clientName"], amount_excl=amt, amount_incl=money(it["amountInclVat"]), due_date=ps,
                         days=(ctx.asof - ps).days, sources=[f"clients:due:{it['serviceId']}"],
                         next_action="Create the draft in Fedha, Martien approves before sending")
                if it.get("periodsOverdue", 0) > 1:
                    f.notes.append(f"{it['periodsOverdue']} periods are open for this service")
                if ct is None:
                    f.conflict = True
                    f.notes.append("Clients client has " + ("no" if not cts else "several") + " linked Fedha contact(s); cannot check Fedha for an existing invoice")
                else:
                    pe = pdate(it["periodEnd"]) or _month_end(ps)
                    kind, overlap = _classify_overlap(ctx, ct, ps, pe, amt)
                    if kind == "covered":
                        if overlap["status"] == DRAFT:
                            f.key = f"inv:{overlap['invoiceNumber']}"
                            f.title = f"Period {ps} to {pe} of '{it['serviceName']}' is covered by draft {overlap['invoiceNumber']}"
                            f.notes.append("Clients counts only Sent/Paid invoices as covering, so it still shows the period as due")
                            f.sources.append(f"fedha:invoice:{overlap['invoiceNumber']}")
                            out.append(f)
                        continue
                    if kind == "overlap":
                        f.conflict = True
                        f.notes.append("Fedha already has other invoice(s) in this period: "
                                       + ", ".join(f"{i['invoiceNumber']} (EUR {money(i['total'])} incl., status {i['status']})" for i in overlap)
                                       + "; not counted as covering in Clients (unlinked or draft)")
                    else:
                        f.draftable = {"kind": "one_off", "contactId": ct, "description": f"{it['serviceName']} {ym(ps)}",
                                       "amountExcl": str(amt), "vatRate": str(it["vatRate"]), "ref": key}
                out.append(f)
            elif st == "NeedsInput" and not it.get("isFree"):
                out.append(_fin(f"svc:{it['serviceId'][:8]}", UNCLEAR,
                                f"Service '{it['serviceName']}' cannot be invoiced: {it['explanation']}",
                                client=grp["clientName"], sources=[f"clients:due:{it['serviceId']}"], conflict=True,
                                next_action="Martien confirms amount and start date in Clients"))
    return out, keymap


def find_one_off_and_proposed(ctx: Ctx) -> tuple[list[Finding], list[dict]]:
    """Active one-off agreements without a matching invoice; Proposed services; plus lag samples."""
    out, lags = [], []
    for cl in ctx.inp.clients_agreements:
        cid = cl["clientId"]
        cts = ctx.client_contacts.get(cid, [])
        for s in cl.get("services", []):
            amt = money(s.get("billingAmount") if s.get("billingAmount") is not None else s.get("monthlyAmount"))
            start = pdate(s.get("startDate"))
            sid = s["id"][:8]
            if s["status"] == "Proposed" and amt is not None:
                out.append(_fin(f"svc:{sid}", UNCLEAR, f"Service '{s['name']}' EUR {amt} is only Proposed: agreement not confirmed, not invoiceable",
                                client=cl["clientName"], amount_excl=amt, sources=[f"clients:service:{s['id']}"], conflict=True,
                                next_action="Martien confirms or drops the agreement in Clients"))
            if s["status"] != "Active" or s["billingInterval"] != "OneOff" or amt is None:
                continue
            if start and start > ctx.asof:
                continue
            src = [f"clients:service:{s['id']}"]
            invs = [i for i in ctx.invoices_for_client(cid) if not start or pdate(i["invoiceDate"]) >= start - timedelta(days=15)]
            linked = [ci for ci in ctx.inp.clients_invoices.get(cid, []) if ci.get("serviceId") == s["id"] and ci.get("status") in ("Sent", "Paid", "Draft")]
            exact = [i for i in invs if amt in (money(i["subtotal"]), money(i["total"]))]
            if exact:
                i = exact[0]
                if start:
                    lags.append({"kind": "one_off", "ref": f"{cl['clientName']} / {s['name']}", "agreed": start.isoformat(),
                                 "invoiced": pdate(i["invoiceDate"]).isoformat(), "lag_days": (pdate(i["invoiceDate"]) - start).days})
                continue
            if linked:
                continue
            if not cts:
                out.append(_fin(f"oneoff:{cid[:8]}:{sid}", UNCLEAR,
                                f"One-off '{s['name']}' EUR {amt} excl. VAT is Active but the client has no linked Fedha contact: cannot tell whether it was invoiced",
                                client=cl["clientName"], amount_excl=amt, sources=src, conflict=True,
                                next_action="Sandra links the Fedha contact in Clients (/agreements), then re-run"))
            elif invs:
                f = _fin(f"oneoff:{cid[:8]}:{sid}", UNCLEAR,
                         f"One-off '{s['name']}' agreed EUR {amt} excl. VAT: invoices exist after the start date but none has that amount",
                         client=cl["clientName"], amount_excl=amt, sources=src + [f"fedha:invoice:{i['invoiceNumber']}" for i in invs], conflict=True,
                         next_action="Martien states which invoice belongs to this agreement and whether the amounts were renegotiated")
                f.notes.append("candidates: " + ", ".join(f"{i['invoiceNumber']} EUR {money(i['subtotal'])} excl. ({(i.get('description') or '')[:40]})" for i in invs))
                out.append(f)
            else:
                vat = Decimal(str(s.get("vatRate") or 21))
                f = _fin(f"oneoff:{cid[:8]}:{sid}", ACCEPTED_NOT_INVOICED,
                         f"One-off '{s['name']}' EUR {amt} excl. VAT is Active and no invoice exists after {start or 'its creation'}",
                         client=cl["clientName"], amount_excl=amt, amount_incl=(amt * (1 + vat / 100)).quantize(Decimal("0.01")), due_date=start,
                         days=(ctx.asof - start).days if start else None, sources=src, confidence="medium",
                         next_action="Martien confirms the invoice moment; Sandra prepares the draft")
                f.notes.append("accepted = service status Active in Clients; no signed acceptance document is checked here")
                if len(cts) == 1:
                    f.draftable = {"kind": "one_off", "contactId": cts[0], "description": s["name"], "amountExcl": str(amt),
                                   "vatRate": str(vat), "ref": f.key}
                out.append(f)
    return out, lags


def find_delivery(ctx: Ctx) -> list[Finding]:
    out = []
    for p in ctx.inp.delivery_proposals or []:
        pid = str(p["id"])
        num = p.get("invoiceNumber")
        if p.get("state") == "invoiced" or num:
            if num and str(num) not in ctx.invoice_by_number:
                out.append(_fin(f"ms:{pid}", UNCLEAR, f"Delivery milestone {pid} is marked invoiced as {num} but Fedha has no such invoice",
                                client=p.get("client"), sources=[f"delivery:proposal:{pid}"], conflict=True,
                                next_action="Sandra checks the invoice number in Fedha"))
            continue
        if p.get("state") == "approved" and p.get("accepted"):
            amt = money(p.get("amount"))
            f = _fin(f"ms:{pid}", ACCEPTED_NOT_INVOICED, f"Milestone '{p.get('title', pid)}' ({p.get('trigger')}) is accepted and approved for invoicing but not invoiced",
                     client=p.get("client"), amount_excl=amt, sources=[f"delivery:proposal:{pid}"],
                     next_action="Prepare the draft in Fedha; Martien approves before sending")
            if amt is None:
                f.conflict = True
                f.category = UNCLEAR
                f.responsible = RESPONSIBLE[UNCLEAR]
                f.notes.append("proposal has no amount")
            out.append(f)
    return out


def find_unmatched(ctx: Ctx, taken: set[str]) -> list[Finding]:
    out = []
    listed_contacts = {int(k.split(":")[1]) for k in taken if k.startswith("ar:")}
    for ct, u in ctx.unmatched_contacts.items():
        nums = u.get("numbers", [])
        in_drafts = any(f"inv:{n}" in taken for n in nums)
        if ct in listed_contacts or in_drafts:
            continue
        open_amt = money(u.get("openAmount")) or D0
        dates = [pdate(ctx.invoice_by_number[n]["invoiceDate"]) for n in nums if n in ctx.invoice_by_number]
        if open_amt == 0 and (not dates or (ctx.asof - max(dates)).days > 120):
            continue   # historic customer without open money: counted in the baseline, not an action
        f = (_fin(f"contact:{ct}", UNCLEAR, f"Fedha contact '{u['name']}' has no Clients client ({u.get('invoiceCount', 0)} invoices, EUR {open_amt} open)",
                        client=u["name"], amount_incl=open_amt, sources=[f"fedha:contact:{ct}"] + [f"fedha:invoice:{n}" for n in nums[:6]], conflict=True,
                        next_action="Sandra links the contact in Clients (/agreements) or marks it as not a client"))
        hint = ctx.link_hint(ct)
        if hint:
            f.notes.append(hint)
        out.append(f)
    return out


# ---------------------------------------------------------------- merge / dedupe

def merge(findings: Iterable[Finding]) -> list[Finding]:
    groups: dict[str, list[Finding]] = {}
    for f in findings:
        groups.setdefault(f.key, []).append(f)
    out = []
    for key, grp in groups.items():
        base = min(grp, key=lambda f: CATEGORY_ORDER.index(f.category))
        if len(grp) > 1:
            for g in grp:
                if g is base:
                    continue
                base.sources += [s for s in g.sources if s not in base.sources]
                base.notes += [n for n in g.notes if n not in base.notes]
                base.conflict = base.conflict or g.conflict
                if base.amount_excl is not None and g.amount_excl is not None and base.amount_excl != g.amount_excl:
                    base.conflict = True
                    base.notes.append(f"sources disagree on the amount: EUR {base.amount_excl} vs EUR {g.amount_excl} excl. VAT; no amount chosen")
                base.amount_excl = base.amount_excl if base.amount_excl is not None else g.amount_excl
                base.amount_incl = base.amount_incl if base.amount_incl is not None else g.amount_incl
                base.draftable = base.draftable or g.draftable
                if g.confidence == "low" or base.confidence == "low":
                    base.confidence = "low"
            base.notes.append(f"merged {len(grp)} signals from {len({s.split(':')[0] for f in grp for s in f.sources})} source system(s)")
        if base.conflict and base.category != UNCLEAR:
            base.notes.append(f"was {base.category}, moved to UNCLEAR because the sources conflict")
            base.category = UNCLEAR
            base.responsible = RESPONSIBLE[UNCLEAR]
            base.draftable = None
            base.confidence = "low"
        if base.conflict:
            base.draftable = None
        out.append(base)
    out.sort(key=lambda f: (CATEGORY_ORDER.index(f.category), -(f.days or 0), -(f.amount_incl or f.amount_excl or D0)))
    return out


# ---------------------------------------------------------------- traces and baseline

def _check(name: str, status: str, detail: str) -> dict:
    return {"check": name, "status": status, "detail": detail}


def trace_recurring(ctx: Ctx) -> list[dict]:
    """One end-to-end trace per Fedha contract: agreement -> contract -> periods -> invoice -> sent proof -> payment."""
    traces, lags = [], []
    for c in ctx.inp.fedha_overview:
        ct = c["contactId"]
        cl = ctx.contact_to_client.get(ct)
        checks = []
        agreed = _active_monthly(ctx, cl[0]) if cl else None
        checks.append(_check("customer linked to a Clients client", "pass" if cl else "fail",
                             cl[1] if cl else "no Clients client linked to the Fedha contact"))
        if cl:
            if agreed is None:
                checks.append(_check("agreement amount equals contract amount", "unknown", "no active monthly agreement with an amount in Clients"))
            else:
                checks.append(_check("agreement amount equals contract amount", "pass" if agreed == money(c["amount"]) else "fail",
                                     f"Clients EUR {agreed}/month vs Fedha contract EUR {money(c['amount'])}/month"))
        periods = c.get("periods", [])
        missing = [p for p in periods if p.get("missing")]
        checks.append(_check("every expected period has an invoice", "pass" if not missing else "fail",
                             f"{len(periods) - len(missing)}/{len(periods)} periods invoiced; missing: {', '.join(ym(pdate(p['periodStart'])) for p in missing) or 'none'}"))
        inv_day = next((x.get("invoiceDay") for x in ctx.inp.fedha_contracts if x["id"] == c["contractId"]), 1) or 1
        for p in periods:
            if p.get("missing") or not p.get("invoiceDate"):
                continue
            ps = pdate(p["periodStart"])
            lags.append({"kind": "recurring", "ref": f"{c['title']} {ym(ps)}", "agreed": ps.replace(day=min(inv_day, 28)).isoformat(),
                         "invoiced": pdate(p["invoiceDate"]).isoformat(),
                         "lag_days": (pdate(p["invoiceDate"]) - ps.replace(day=min(inv_day, 28))).days})
        invd = [p for p in periods if not p.get("missing")]
        if invd:
            unsent = [p for p in invd if p.get("status") not in ("Draft", 1) and not p.get("sentAt")]
            checks.append(_check("sent invoices carry proof of sending", "pass" if not unsent else "fail",
                                 f"{len(unsent)} invoiced period(s) without sentAt"))
        traces.append({"kind": "recurring", "subject": f"{c['title']} ({c['contactName']})", "checks": checks,
                       "verdict": _verdict(checks)})
    return traces, lags


def trace_one_off(ctx: Ctx, limit: int = 6) -> list[dict]:
    traces = []
    for cl in ctx.inp.clients_agreements:
        cid = cl["clientId"]
        for s in cl.get("services", []):
            if s["billingInterval"] != "OneOff" or s["status"] != "Active":
                continue
            amt = money(s.get("billingAmount"))
            cts = ctx.client_contacts.get(cid, [])
            checks = [_check("agreement recorded with amount and start date", "pass" if amt and s.get("startDate") else "fail",
                             f"amount {amt}, start {pdate(s.get('startDate'))}")]
            checks.append(_check("customer linked to a Fedha contact", "pass" if cts else "fail", f"contacts {cts}" if cts else "no linked Fedha contact"))
            if cts:
                invs = [i for i in ctx.invoices_for_client(cid) if not s.get("startDate") or pdate(i["invoiceDate"]) >= pdate(s["startDate"]) - timedelta(days=15)]
                exact = [i for i in invs if amt and amt in (money(i["subtotal"]), money(i["total"]))]
                if exact:
                    i = exact[0]
                    checks.append(_check("invoice with the agreed amount exists", "pass", f"{i['invoiceNumber']} EUR {money(i['subtotal'])} excl."))
                    checks.append(_check("invoice sending is proven", "pass" if i.get("lastSentAt") else ("unknown" if i["status"] == DRAFT else "fail"),
                                         "lastSentAt " + str(i.get("lastSentAt"))[:10] if i.get("lastSentAt") else f"status {i['status']}, lastSentAt empty"))
                    checks.append(_check("payment recorded", "pass" if i["status"] == PAID else "unknown", f"status {i['status']}, outstanding EUR {money(i['outstandingAmount'])}"))
                else:
                    checks.append(_check("invoice with the agreed amount exists", "fail",
                                         "no invoice with that amount" + (f"; other invoices: {', '.join(str(i['invoiceNumber']) for i in invs)}" if invs else "; no invoices after start")))
            traces.append({"kind": "one_off", "subject": f"{cl['clientName']} / {s['name']}", "checks": checks, "verdict": _verdict(checks)})
    return traces[:limit]


MILESTONE_WORDS = re.compile(r"aanbetaling|deposit|slotfactuur|mijlpaal|milestone|oplevering|termijn|deelfactuur", re.I)


def trace_milestones(ctx: Ctx, limit: int = 4) -> list[dict]:
    """Invoices that look like agreed milestones (deposit, final invoice, ...): can we walk back to a recorded agreement and forward to payment?"""
    traces = []
    recent = sorted((i for i in ctx.live_invoices if MILESTONE_WORDS.search(i.get("description") or "")),
                    key=lambda i: pdate(i["invoiceDate"]), reverse=True)
    for i in recent[:limit]:
        ct = i["contactId"]
        cl = ctx.contact_to_client.get(ct)
        checks = [_check("invoice exists in Fedha", "pass", f"{i['invoiceNumber']} EUR {money(i['subtotal'])} excl., dated {pdate(i['invoiceDate'])}, status {i['status']}")]
        checks.append(_check("customer linked to a Clients client", "pass" if cl else "fail", cl[1] if cl else "no Clients client linked" + (f"; {ctx.link_hint(ct)}" if ctx.link_hint(ct) else "")))
        if cl:
            ag = ctx.agreements.get(cl[0], {})
            docs = [d for d in ag.get("contracts", []) + ag.get("concepts", []) if d.get("kind") in ("Order", "Quote", "Agreement")]
            amts = {money(s.get("billingAmount")) for s in ag.get("services", [])}
            checks.append(_check("agreement with this milestone is recorded in Clients", "pass" if money(i["subtotal"]) in amts else "fail",
                                 f"{len(docs)} order/quote document(s), service amounts {sorted(str(a) for a in amts if a)}; none states EUR {money(i['subtotal'])}"
                                 if money(i["subtotal"]) not in amts else "service amount matches"))
        else:
            checks.append(_check("agreement with this milestone is recorded in Clients", "unknown", "cannot look up: customer not linked"))
        if i["status"] == DRAFT:
            checks.append(_check("invoice sending is proven", "unknown", "still a draft"))
        else:
            checks.append(_check("invoice sending is proven", "pass" if i.get("lastSentAt") else "fail", str(i.get("lastSentAt"))[:10] if i.get("lastSentAt") else "lastSentAt empty"))
        checks.append(_check("payment recorded", "pass" if i["status"] == PAID else "unknown", f"status {i['status']}, outstanding EUR {money(i['outstandingAmount'])}, due {pdate(i.get('dueDate'))}"))
        traces.append({"kind": "milestone", "subject": f"{ctx.label_for_contact(ct)} / {(i.get('description') or '')[:60]}", "checks": checks, "verdict": _verdict(checks)})
    return traces


def _verdict(checks: list[dict]) -> str:
    if any(c["status"] == "fail" for c in checks):
        return "FAIL"
    if any(c["status"] == "unknown" for c in checks):
        return "PARTIAL"
    return "PASS"


def baseline(ctx: Ctx, findings: list[Finding], lags: list[dict]) -> dict:
    asof = ctx.asof
    open_inv = [i for i in ctx.invoices if i["status"] in (SENT, OVERDUE) and (money(i.get("outstandingAmount")) or D0) > 0]
    overdue = [i for i in open_inv if pdate(i.get("dueDate")) and pdate(i["dueDate"]) < asof]
    drafts = [i for i in ctx.invoices if i["status"] == DRAFT]
    recent = [i for i in ctx.invoices if i["status"] in (SENT, PAID, OVERDUE) and pdate(i["invoiceDate"]) >= SEND_STAMP_SINCE]
    by_cat = {c: [f for f in findings if f.category == c] for c in CATEGORY_ORDER}
    lag_vals = [l["lag_days"] for l in lags]
    return {
        "asof": asof.isoformat(),
        "open_receivables_incl_vat": str(sum((money(i["outstandingAmount"]) for i in open_inv), D0)),
        "overdue_receivables_incl_vat": str(sum((money(i["outstandingAmount"]) for i in overdue), D0)),
        "overdue_invoice_count": len(overdue),
        "draft_count": len(drafts),
        "draft_median_age_days": statistics.median([(asof - pdate(i["invoiceDate"])).days for i in drafts]) if drafts else None,
        "send_proof_rate_since_2026-11-25": {"with_lastSentAt": sum(1 for i in recent if i.get("lastSentAt")), "total": len(recent)},
        "invoice_lag_days": {"samples": lags, "n": len(lag_vals),
                             "median": statistics.median(lag_vals) if lag_vals else None, "max": max(lag_vals) if lag_vals else None,
                             "caveat": "agreed moment = contract invoice day (recurring) or service start date (one-off); n is small, so indicative only"},
        "action_items": {c: len(v) for c, v in by_cat.items()},
        "unmatched_contacts": len(ctx.unmatched_contacts),
        "unclear_items": len(by_cat[UNCLEAR]),
        "admin_effort": {"measured": None, "note": "no system records the minutes Martien and Sandra spend on invoicing; jw-9843 plans 30 min per week. "
                                                    "Start a weekly self-reported minutes log (see proposals) before claiming savings."},
    }


PROPOSALS = [
    {"id": "P1", "what": "Run this reconcile weekly as the input to the jw-9843 invoice round; the list replaces manual scanning.",
     "measure": "number of open items per category at each run", "target": "INVOICE_DUE and ACCEPTED_NOT_INVOICED items older than 7 days = 0 after each round"},
    {"id": "P2", "what": "Make every agreed invoice moment a Clients service with amount and start date, or a Delivery proposal (jw-8685/8694).",
     "measure": "median days from agreed moment to invoice (baseline above)", "target": "median <= 5 days, max <= 14 days (to be validated with Martien and Sandra)"},
    {"id": "P3", "what": "Resolve the unlinked Fedha contacts and unlinked invoices so Clients can see them (Clients /agreements link action).",
     "measure": "unmatched contacts and UNCLEAR items", "target": "unmatched contacts = 0; UNCLEAR items only for genuine open decisions"},
    {"id": "P4", "what": "Send invoices through Fedha send action only, so lastSentAt proves delivery (jw-8361).",
     "measure": "share of sent invoices with lastSentAt", "target": "100% of invoices dated after 2026-11-25"},
    {"id": "P5", "what": "Reminder levels per overdue invoice (jw-8603) fed by the PAYMENT_OVERDUE list.",
     "measure": "days from due date to first reminder", "target": "<= 3 days after the weekly round (to be validated)"},
    {"id": "P6", "what": "Log minutes per weekly round (self-reported) to measure admin effort.",
     "measure": "minutes per week spent by Martien and Sandra on invoicing and chasing", "target": "baseline first; then <= 30 min/week as allotted in jw-9843"},
]


def reconcile(inp: Inputs) -> Result:
    ctx = Ctx(inp)
    findings: list[Finding] = []
    due_f, keymap = find_clients_due(ctx)
    one_f, one_lags = find_one_off_and_proposed(ctx)
    findings += find_receivables(ctx) + find_drafts(ctx) + due_f + find_contract_periods(ctx, keymap) + one_f + find_delivery(ctx)
    merged = merge(findings)
    merged += find_unmatched(ctx, {f.key for f in merged})
    merged = merge(merged)
    traces, rec_lags = trace_recurring(ctx)
    traces += trace_one_off(ctx)
    traces += trace_milestones(ctx)
    deps = []
    if inp.delivery_proposals is None:
        deps.append({"id": "D1", "what": "Delivery invoice moments (jw-8685/8694: /api/readiness 'accepted not invoiced') are not built or not supplied; milestones are only "
                                         "covered through Clients one-off services. Supply --delivery-proposals when the endpoint exists.", "blocking": "partial"})
    deps.append({"id": "D2", "what": "Bank-to-invoice payment matching is not verified: the read-only Fedha key has scopes invoices:read, contacts:read, contracts:read only. "
                                     "Paid status relies on Fedha's own paidAmount/paidDate. Needs a read-only transactions scope (jw-8612/8614 bank sync).", "blocking": "partial"})
    return Result(asof=inp.asof, findings=merged, traces=traces, baseline=baseline(ctx, merged, one_lags + rec_lags),
                  dependencies=deps,
                  source_status={"fedha_invoices": len(inp.fedha_invoices), "fedha_contracts": len(inp.fedha_overview),
                                 "clients": len(inp.clients_agreements), "clients_due_groups": len(inp.clients_due),
                                 "delivery_proposals": None if inp.delivery_proposals is None else len(inp.delivery_proposals)})
