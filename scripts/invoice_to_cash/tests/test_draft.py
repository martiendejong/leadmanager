"""Tests for the approval-gated draft path and the read-only guarantee of the sources. No network."""
import re
from datetime import date
from pathlib import Path

import pytest

from invoice_to_cash import draft as D


class FakeFedha:
    def __init__(self, missing=None, invoices=None, created_status=1, sent=None):
        self.missing, self.invoices, self.calls = missing or [], invoices or [], []
        self.created_status, self.sent = created_status, sent

    def get(self, path):
        self.calls.append(("GET", path))
        if path == "/contracts/missing-invoices":
            return self.missing
        if path == "/invoices":
            return self.invoices
        if path.startswith("/invoices/"):
            return {"id": 5, "invoiceNumber": "202699", "status": self.created_status, "lastSentAt": self.sent, "total": 54.45}
        raise AssertionError(path)

    def post(self, path, body):
        self.calls.append(("POST", path))
        return {"invoiceId": 5} if path == "/contracts/create-missing-invoice" else {"id": 5}


def finding(key="due:c1:2026-11", kind="contract_period", conflict=False, cat="INVOICE_DUE"):
    d = {"kind": kind, "contractId": 7, "periodDate": "2026-11-01", "contactId": 1} if kind == "contract_period" else \
        {"kind": "one_off", "contactId": 1, "description": "Workshop", "amountExcl": "800.00", "vatRate": "21", "ref": key}
    return {"key": key, "category": cat, "client": "Acme", "title": "t", "amount_excl": "45.00", "conflict": conflict, "draftable": d}


@pytest.fixture
def ledger(tmp_path):
    return D.Ledger(tmp_path / "ledger.json")


def approved(ledger, f=None):
    (p,) = D.propose(ledger, [f or finding()])
    D.approve(ledger, p["id"], "Martien", "approval-ref-1")
    return p["id"]


def test_propose_skips_conflicts_and_wrong_categories_and_is_idempotent(ledger):
    fs = [finding("a"), finding("b", conflict=True), finding("c", cat="UNCLEAR"), {"key": "d", "category": "INVOICE_DUE", "draftable": None}]
    assert [p["finding_key"] for p in D.propose(ledger, fs)] == ["a"]
    assert D.propose(ledger, fs) == []
    assert len(D.Ledger(ledger.path).data["proposals"]) == 1


@pytest.mark.parametrize("who,ref,ok", [("martien", "r", True), ("Sandra", "r", True), ("claude", "r", False), ("martien", " ", False)])
def test_only_martien_or_sandra_with_a_reference_can_approve(ledger, who, ref, ok):
    (p,) = D.propose(ledger, [finding()])
    if ok:
        assert D.approve(ledger, p["id"], who, ref)["status"] == "approved"
    else:
        with pytest.raises(D.DraftRefused):
            D.approve(ledger, p["id"], who, ref)


def test_apply_needs_approval(ledger):
    (p,) = D.propose(ledger, [finding()])
    with pytest.raises(D.DraftRefused, match="approved first"):
        D.apply(ledger, p["id"], "http://127.0.0.1:1/api", "t", http=FakeFedha())


@pytest.mark.parametrize("url,allow,ref,ok", [
    ("http://127.0.0.1:5199/api", (), None, True), ("http://localhost:5199/api", (), None, True),
    ("https://fedha.example.com/api", (), None, False),
    ("https://fedha.example.com/api", ("fedha.example.com",), None, False),
    ("https://fedha.example.com/api", (), "ref", False),
    ("https://fedha.example.com/api", ("fedha.example.com",), "ref", True)])
def test_host_guard(ledger, url, allow, ref, ok):
    pid = approved(ledger)
    fake = FakeFedha(missing=[{"contractId": 7, "periodDate": "2026-11-01T00:00:00Z"}])
    if ok:
        assert D.apply(ledger, pid, url, "t", allow_hosts=allow, write_approval_ref=ref, http=fake)["status"] == "drafted"
    else:
        with pytest.raises(D.DraftRefused):
            D.apply(ledger, pid, url, "t", allow_hosts=allow, write_approval_ref=ref, http=fake)
        assert not fake.calls


def test_contract_period_creates_exactly_one_draft_and_only_uses_allowed_calls(ledger):
    pid = approved(ledger)
    fake = FakeFedha(missing=[{"contractId": 7, "periodDate": "2026-11-01T00:00:00Z"}])
    p = D.apply(ledger, pid, "http://127.0.0.1:1/api", "t", http=fake)
    assert p["result"] == {"invoiceId": 5, "invoiceNumber": "202699", "status": "Draft", "total": 54.45, "sent": False}
    assert [c for c in fake.calls if c[0] == "POST"] == [("POST", "/contracts/create-missing-invoice")]
    assert all("send" not in c[1] and "status" not in c[1] and "pay" not in c[1] for c in fake.calls)
    with pytest.raises(D.DraftRefused):          # a second apply is refused, no second draft
        D.apply(ledger, pid, "http://127.0.0.1:1/api", "t", http=fake)


def test_period_that_is_no_longer_missing_creates_nothing(ledger):
    pid = approved(ledger)
    fake = FakeFedha(missing=[])
    with pytest.raises(D.DraftRefused, match="no longer lists"):
        D.apply(ledger, pid, "http://127.0.0.1:1/api", "t", http=fake)
    assert not [c for c in fake.calls if c[0] == "POST"]


def test_one_off_refuses_an_existing_invoice_with_same_description(ledger):
    pid = approved(ledger, finding("oneoff:x", kind="one_off", cat="ACCEPTED_NOT_INVOICED"))
    fake = FakeFedha(invoices=[{"contactId": 1, "status": 2, "invoiceNumber": "A1", "description": "workshop"}])
    with pytest.raises(D.DraftRefused, match="already exists"):
        D.apply(ledger, pid, "http://127.0.0.1:1/api", "t", http=fake)
    assert not [c for c in fake.calls if c[0] == "POST"]


def test_one_off_creates_a_draft(ledger):
    pid = approved(ledger, finding("oneoff:x", kind="one_off", cat="ACCEPTED_NOT_INVOICED"))
    fake = FakeFedha()
    p = D.apply(ledger, pid, "http://127.0.0.1:1/api", "t", http=fake, today=date(2026, 12, 26))
    assert p["status"] == "drafted" and ("POST", "/invoices") in fake.calls


@pytest.mark.parametrize("status,sent", [(2, None), (1, "2026-12-26T10:00:00")])
def test_a_result_that_is_not_a_pristine_draft_stops_the_flow(ledger, status, sent):
    pid = approved(ledger)
    fake = FakeFedha(missing=[{"contractId": 7, "periodDate": "2026-11-01T00:00:00Z"}], created_status=status, sent=sent)
    with pytest.raises(D.DraftRefused, match="pristine Draft"):
        D.apply(ledger, pid, "http://127.0.0.1:1/api", "t", http=fake)
    assert ledger.get(pid)["status"] == "needs_attention"


def test_sources_module_is_read_only():
    """Live sources may GET, plus exactly one POST: the Clients login. No other verb may appear."""
    src = (Path(__file__).parent.parent / "sources.py").read_text(encoding="utf-8")
    assert len(re.findall(r"\brq\.post\(", src)) == 1 and "auth/login" in src
    assert not re.search(r"\.(put|patch|delete)\(", src)
