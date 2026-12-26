"""Draft-invoice approval path (jw-11107).

proposed -> approved (Martien or Sandra, with a reference) -> drafted (a DRAFT invoice exists in Fedha).

What this can never do: send, book, pay, cancel or delete. The only Fedha writes are
  POST /contracts/create-missing-invoice   (existing endpoint, creates a Draft and refuses a period that already has an invoice)
  POST /invoices                           (always creates a Draft)
Sending stays a deliberate step in Fedha (Martien). Only localhost is accepted as target unless a write approval
reference and an explicit --allow-host are given; this demo path is meant for test or explicitly authorised data.

Honest limit: the ledger records WHO approved and WITH WHAT reference, it cannot prove identity. The real gates are
(1) the Draft status in Fedha and (2) the explicit host guard here.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
APPROVERS = {"martien", "sandra"}
DRAFTABLE_CATEGORIES = {"INVOICE_DUE", "ACCEPTED_NOT_INVOICED"}
DRAFT_STATUS = 1


class DraftRefused(Exception):
    pass


class Ledger:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {"version": 1, "proposals": []}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def get(self, pid: str) -> dict:
        for p in self.data["proposals"]:
            if p["id"] == pid:
                return p
        raise DraftRefused(f"unknown proposal {pid}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def proposal_id(finding_key: str) -> str:
    return "dp-" + hashlib.sha1(finding_key.encode("utf-8")).hexdigest()[:10]


def propose(ledger: Ledger, findings: list[dict]) -> list[dict]:
    """Turn draftable, conflict-free findings into proposals. Re-running never duplicates (id is derived from the finding key)."""
    new = []
    have = {p["id"] for p in ledger.data["proposals"]}
    for f in findings:
        d = f.get("draftable")
        if not d or f.get("conflict") or f["category"] not in DRAFTABLE_CATEGORIES:
            continue
        pid = proposal_id(f["key"])
        if pid in have:
            continue
        p = {"id": pid, "finding_key": f["key"], "kind": d["kind"], "payload": d, "status": "proposed", "created_at": _now(),
             "summary": f"{f['client']}: {f['title']} ({f.get('amount_excl')} excl. VAT)"}
        ledger.data["proposals"].append(p)
        new.append(p)
    ledger.save()
    return new


def approve(ledger: Ledger, pid: str, approved_by: str, approval_ref: str) -> dict:
    p = ledger.get(pid)
    if approved_by.strip().lower() not in APPROVERS:
        raise DraftRefused(f"only {', '.join(sorted(APPROVERS))} may approve drafts")
    if not approval_ref.strip():
        raise DraftRefused("an approval reference (message or approval link) is required")
    if p["status"] != "proposed":
        raise DraftRefused(f"proposal is {p['status']}, only a proposed one can be approved")
    p.update(status="approved", approved_by=approved_by.strip().lower(), approval_ref=approval_ref.strip(), approved_at=_now())
    ledger.save()
    return p


def token_from_env(name: str) -> str:
    t = os.environ.get(name, "")
    if not t:
        raise DraftRefused(f"environment variable {name} with the Fedha bearer token is not set")
    return t


class Http:
    """Thin requests wrapper; tests inject a fake with the same two methods."""

    def __init__(self, base: str, token: str):
        import requests
        self.base, self.h, self.rq = base.rstrip("/"), {"Authorization": "Bearer " + token}, requests

    def get(self, path: str):
        r = self.rq.get(self.base + path, headers=self.h, timeout=45)
        r.raise_for_status()
        return r.json()

    def post(self, path: str, body: dict):
        r = self.rq.post(self.base + path, json=body, headers=self.h, timeout=45)
        if r.status_code >= 400:
            raise DraftRefused(f"Fedha refused {path}: {r.status_code} {r.text[:200]}")
        return r.json()


def _check_target(base_url: str, allow_hosts, write_approval_ref: Optional[str]) -> None:
    host = (urlparse(base_url).hostname or "").lower()
    if host in LOCAL_HOSTS:
        return
    if host in {h.lower() for h in allow_hosts} and write_approval_ref:
        return
    raise DraftRefused(f"target host '{host}' is not local. A non-local target needs --allow-host {host} AND --write-approval-ref "
                       "(the approval for writing to that system). Production writes are never done by this tool without it.")


def apply(ledger: Ledger, pid: str, base_url: str, token: str, allow_hosts=(), write_approval_ref: Optional[str] = None,
          http: Any = None, today: Optional[date] = None) -> dict:
    p = ledger.get(pid)
    if p["status"] != "approved":
        raise DraftRefused(f"proposal is {p['status']}; it must be approved first")
    _check_target(base_url, allow_hosts, write_approval_ref)
    http = http or Http(base_url, token)
    d = p["payload"]
    today = today or date.today()
    if d["kind"] == "contract_period":
        missing = http.get("/contracts/missing-invoices")
        want = d["periodDate"][:7]
        if not any(m["contractId"] == d["contractId"] and str(m["periodDate"])[:7] == want for m in missing):
            raise DraftRefused("Fedha no longer lists this contract period as missing (already invoiced?); nothing created")
        res = http.post("/contracts/create-missing-invoice", {"contractId": d["contractId"], "periodDate": d["periodDate"] + "T00:00:00Z"})
        invoice_id = res["invoiceId"]
    elif d["kind"] == "one_off":
        existing = [i for i in http.get("/invoices") if i["contactId"] == d["contactId"] and i["status"] != 5
                    and (i.get("description") or "").strip().lower() == d["description"].strip().lower()]
        if existing:
            raise DraftRefused(f"invoice {existing[0]['invoiceNumber']} with the same description already exists for this contact; nothing created")
        body = {"contactId": d["contactId"], "invoiceDate": today.isoformat() + "T00:00:00Z",
                "dueDate": (today + timedelta(days=30)).isoformat() + "T00:00:00Z", "description": d["description"],
                "items": [{"description": d["description"], "quantity": 1, "unit": "stuks", "unitPrice": float(d["amountExcl"]), "vatRate": int(float(d["vatRate"]))}]}
        invoice_id = http.post("/invoices", body)["id"]
    else:
        raise DraftRefused(f"unknown draft kind {d['kind']}")
    inv = http.get(f"/invoices/{invoice_id}")
    if inv["status"] != DRAFT_STATUS or inv.get("lastSentAt"):
        p.update(status="needs_attention", result={"invoiceId": invoice_id, "problem": "created invoice is not a pristine Draft"})
        ledger.save()
        raise DraftRefused("created invoice is not a pristine Draft; stop and check Fedha")
    p.update(status="drafted", drafted_at=_now(), target=urlparse(base_url).netloc, write_approval_ref=write_approval_ref,
             result={"invoiceId": invoice_id, "invoiceNumber": inv["invoiceNumber"], "status": "Draft", "total": inv["total"], "sent": False})
    ledger.save()
    return p
