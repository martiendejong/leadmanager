"""Data-driven tests for the invoice-to-cash reconcile. All data is synthetic."""
from datetime import date
from decimal import Decimal

import pytest

from invoice_to_cash import reconcile as R

ASOF = date(2026, 12, 26)
CID = "c0000000-0000-0000-0000-000000000001"


def inv(number, contact=1, status=R.SENT, date_="2026-12-01", due="2027-01-01", sub=100, total=121, out=None, desc="", sent="2026-12-01", paid=0, paid_date=None):
    return {"invoiceNumber": number, "contactId": contact, "contactName": "Acme B.V." if contact == 1 else f"Other {contact}", "invoiceDate": date_ + "T00:00:00",
            "dueDate": due + "T00:00:00", "status": status, "subtotal": sub, "total": total, "paidAmount": paid, "paidDate": paid_date,
            "outstandingAmount": (total - paid if out is None else out), "lastSentAt": sent, "description": desc}


def svc(sid="aaaaaaaa-0000-0000-0000-000000000001", interval="Monthly", amount=45, status="Active", start="2026-11-01T00:00:00Z", name="Hosting"):
    return {"id": sid, "clientId": CID, "kind": "Hosting", "status": status, "name": name, "startDate": start, "monthlyAmount": amount if interval == "Monthly" else None,
            "billingInterval": interval, "billingAmount": amount, "vatRate": None}


def agreements(*services, name="Acme B.V."):
    return [{"clientId": CID, "clientName": name, "services": list(services), "contracts": [], "concepts": [], "billing": {}}]


def overview(amount=45, periods=("2026-11-01", "2026-12-01"), contact=1, missing=True):
    return [{"contractId": 7, "title": "Hosting", "contactId": contact, "contactName": "Acme B.V.", "frequency": 1, "amount": amount, "vatRate": 21, "isActive": True,
             "periods": [{"periodStart": p + "T00:00:00Z", "missing": missing} for p in periods]}]


def run(invoices, **kw):
    inp = R.Inputs(asof=kw.pop("asof", ASOF), fedha_invoices=invoices, fedha_contracts=[{"id": 7, "contactId": 1, "invoiceDay": 5}], **kw)
    return R.reconcile(inp)


def by_key(res):
    return {f.key: f for f in res.findings}


# ---------------------------------------------------------------- receivables

def test_overdue_is_grouped_per_customer_and_uses_due_date():
    res = run([inv("1", due="2026-10-01"), inv("2", due="2026-11-01"), inv("3", due="2027-02-01")])
    f = by_key(res)["ar:1"]
    assert f.category == R.PAYMENT_OVERDUE and f.amount_incl == Decimal("242.00")
    assert f.days == (ASOF - date(2026, 10, 1)).days
    assert "3" not in " ".join(f.sources)          # not yet due


def test_paid_date_with_outstanding_amount_is_unclear_not_overdue():
    res = run([inv("1", status=R.OVERDUE, due="2026-10-01", paid_date="2026-07-01T00:00:00")])
    f = by_key(res)["ar:1"]
    assert f.category == R.UNCLEAR and f.conflict
    assert any("verify against the bank" in n for n in f.notes)


@pytest.mark.parametrize("status,outstanding,expected", [
    (R.PAID, 0, False), (R.CANCELLED, 121, False), (R.DRAFT, 121, False), (R.SENT, 0, False), (R.SENT, 121, True), (R.OVERDUE, 121, True)])
def test_which_invoices_count_as_overdue(status, outstanding, expected):
    res = run([inv("1", status=status, due="2026-10-01", out=outstanding)])
    assert ("ar:1" in by_key(res)) is expected


def test_missing_send_proof_lowers_confidence_but_stays_actionable():
    res = run([inv("1", due="2026-12-01", date_="2026-11-30", sent=None)])
    f = by_key(res)["ar:1"]
    assert f.category == R.PAYMENT_OVERDUE and f.confidence == "medium"


# ---------------------------------------------------------------- recurring periods and drafts

def test_missing_period_without_conflict_is_due_and_draftable():
    res = run([], clients_agreements=agreements(svc()), fedha_overview=overview(), clients_list=[])
    nov, dec = by_key(res)["due:c1:2026-11"], by_key(res)["due:c1:2026-12"]
    assert nov.category == dec.category == R.INVOICE_DUE
    assert nov.draftable == {"kind": "contract_period", "contractId": 7, "periodDate": "2026-11-01", "contactId": 1}
    assert nov.days == (ASOF - date(2026, 11, 5)).days


def test_period_before_invoice_day_is_not_due_yet():
    res = run([], clients_agreements=agreements(svc()), fedha_overview=overview(periods=("2026-12-01",)), asof=date(2026, 12, 3))
    assert not res.findings


def test_amount_mismatch_between_contract_and_agreement_is_unclear_and_not_draftable():
    res = run([], clients_agreements=agreements(svc(amount=100)), fedha_overview=overview(amount=500))
    f = by_key(res)["due:c1:2026-11"]
    assert f.category == R.UNCLEAR and f.draftable is None
    assert any("500" in n and "100" in n for n in f.notes)


def test_draft_with_agreed_amount_covers_the_period_and_is_reported_once():
    d = inv("D1", status=R.DRAFT, date_="2026-11-25", sub=45, total=54.45, desc="Hosting november 2026", sent=None)
    res = run([d], clients_agreements=agreements(svc()), fedha_overview=overview(periods=("2026-11-01",)))
    assert [f.key for f in res.findings] == ["inv:D1"]
    assert any("agreed amount in this period" in n for n in res.findings[0].notes)


def test_other_invoice_in_the_period_with_other_amount_is_a_conflict():
    o = inv("X1", status=R.SENT, date_="2026-11-10", sub=200, total=242, desc="Server november en december 2026")
    res = run([o], clients_agreements=agreements(svc(amount=200)), fedha_overview=overview(amount=500, periods=("2026-11-01",)))
    f = by_key(res)["due:c1:2026-11"]
    assert f.category == R.UNCLEAR and any("X1" in n for n in f.notes)


def test_possible_duplicate_drafts_are_flagged():
    a = inv("D1", status=R.DRAFT, sub=200, total=242, sent=None)
    b = inv("D2", status=R.DRAFT, sub=200, total=242, sent=None, date_="2026-12-10")
    res = run([a, b])
    assert any("possible duplicate" in n for n in by_key(res)["inv:D1"].notes)


@pytest.mark.parametrize("desc,issued,expected", [
    ("Hosting november 2026", "2026-11-25", {"2026-11"}),
    ("Server september en oktober 2026", "2026-11-04", {"2026-09", "2026-10"}),
    ("Maintenance", "2026-12-05", {"2026-12"}),
    ("Website maart", "2027-03-02", {"2027-03"}),
])
def test_invoice_periods(desc, issued, expected):
    assert R.invoice_periods(inv("1", desc=desc, date_=issued)) == expected


# ---------------------------------------------------------------- one-off / accepted

def test_active_one_off_without_invoice_is_accepted_not_invoiced():
    ag = agreements(svc(interval="OneOff", amount=800, start="2026-12-10T00:00:00Z", name="Workshop"))
    res = run([inv("9", sub=50, total=60.5, date_="2026-01-01", desc="other")], clients_agreements=ag)
    f = [x for x in res.findings if x.key.startswith("oneoff:")][0]
    assert f.category == R.ACCEPTED_NOT_INVOICED and f.amount_excl == Decimal("800.00")
    assert f.draftable["kind"] == "one_off"


def test_one_off_with_matching_invoice_is_covered_and_gives_a_lag_sample():
    ag = agreements(svc(interval="OneOff", amount=800, start="2026-12-01T00:00:00Z"))
    res = run([inv("9", sub=800, total=968, date_="2026-12-08")], clients_agreements=ag)
    assert not [f for f in res.findings if f.key.startswith("oneoff:")]
    assert res.baseline["invoice_lag_days"]["samples"][0]["lag_days"] == 7


def test_one_off_with_other_amount_lists_candidates_and_does_not_guess():
    ag = agreements(svc(interval="OneOff", amount=500, start="2026-12-01T00:00:00Z"))
    res = run([inv("9", sub=600, total=726, date_="2026-12-08", desc="intake")], clients_agreements=ag)
    f = [x for x in res.findings if x.key.startswith("oneoff:")][0]
    assert f.category == R.UNCLEAR and f.draftable is None and any("9" in n for n in f.notes)


def test_one_off_for_unlinked_client_is_unclear():
    ag = agreements(svc(interval="OneOff", amount=500), name="Nobody Matching")
    res = run([inv("9")], clients_agreements=ag)
    f = [x for x in res.findings if x.key.startswith("oneoff:")][0]
    assert f.category == R.UNCLEAR and "no linked Fedha contact" in f.title


def test_proposed_service_is_not_invoiceable():
    res = run([], clients_agreements=agreements(svc(status="Proposed")))
    assert any(f.category == R.UNCLEAR and "only Proposed" in f.title for f in res.findings)


# ---------------------------------------------------------------- delivery milestones

def test_delivery_unavailable_is_recorded_as_dependency():
    res = run([])
    assert any(d["id"] == "D1" for d in res.dependencies)


def test_delivery_approved_milestone_not_invoiced_and_phantom_invoice_number():
    props = [{"id": 1, "title": "Go-live", "trigger": "on_deploy", "state": "approved", "accepted": True, "amount": 1000, "client": "Acme"},
             {"id": 2, "state": "invoiced", "invoiceNumber": "NOPE", "client": "Acme"},
             {"id": 3, "state": "approved", "accepted": False, "amount": 10}]
    res = run([inv("A1")], delivery_proposals=props)
    k = by_key(res)
    assert k["ms:1"].category == R.ACCEPTED_NOT_INVOICED and k["ms:2"].category == R.UNCLEAR and "ms:3" not in k
    assert not any(d["id"] == "D1" for d in res.dependencies)


# ---------------------------------------------------------------- unmatched contacts

def test_unmatched_contact_with_open_money_gets_a_link_hint_and_historic_one_is_skipped():
    invs = [inv("1", contact=5, status=R.PAID, date_="2026-12-01", out=0), inv("2", contact=6, status=R.PAID, date_="2024-01-01", out=0)]
    unmatched = [{"fedhaContactId": 5, "name": "Dana Demo", "invoiceCount": 1, "openAmount": 0, "numbers": ["1"]},
                 {"fedhaContactId": 6, "name": "Old Customer", "invoiceCount": 1, "openAmount": 0, "numbers": ["2"]}]
    res = run(invs, sync_unmatched=unmatched, clients_agreements=agreements(), clients_list=[{"id": CID, "name": "Acme", "primaryContactName": "Dana Demo"}])
    k = by_key(res)
    assert "contact:5" in k and "contact:6" not in k
    assert any("possible link" in n for n in k["contact:5"].notes)
    assert res.baseline["unmatched_contacts"] == 2


# ---------------------------------------------------------------- merge

def test_merge_conflicting_amounts_never_picks_one():
    a = R._fin("k", R.INVOICE_DUE, "a", amount_excl=Decimal("10"))
    b = R._fin("k", R.INVOICE_DUE, "b", amount_excl=Decimal("20"))
    (m,) = R.merge([a, b])
    assert m.category == R.UNCLEAR and any("disagree" in n for n in m.notes) and m.draftable is None


def test_every_finding_has_responsible_person_and_sources():
    ag = agreements(svc())
    res = run([inv("1", due="2026-10-01"), inv("D", status=R.DRAFT, sent=None)], clients_agreements=ag, fedha_overview=overview())
    assert res.findings
    for f in res.findings:
        assert f.responsible and f.sources and f.next_action
