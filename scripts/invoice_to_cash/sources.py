"""Read-only data sources for the invoice-to-cash reconcile.

Live mode only issues GET requests, plus one POST to the Clients login endpoint (authentication, not a write).
Credentials come from the Jengo vault helper with stdout suppressed, so a secret never reaches a terminal or log.
Snapshots (raw JSON) can be saved for audit; they contain customer data, so keep them out of git.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from datetime import date
from pathlib import Path

from .reconcile import Inputs

FEDHA_BASE = "https://fedha.martiendejong.nl/api"
CLIENTS_BASE = "https://clients.prospergenics.com"
VAULT_HELPER = os.environ.get("JENGO_VAULT_API", "F:/projects/jengo/jengo-system-private/tools/vault-api.py")
# vault project 9 / cred 468 = read-only Fedha key (invoices:read, contacts:read, contracts:read); 12 / 439 = Clients login
FEDHA_CRED = (9, 468)
CLIENTS_CRED = (12, 439)

FILES = {
    "fedha_invoices": "fedha_invoices.json",
    "fedha_contracts": "fedha_contracts.json",
    "fedha_overview": "fedha_contracts_overview.json",
    "clients_agreements": "clients_agreements.json",
    "clients_due": "clients_due.json",
    "clients_invoices": "clients_invoices.json",
    "sync_unmatched": "clients_sync_unmatched.json",
    "clients_list": "clients_list.json",
}


def _vault(pid: int, cid: int, reason: str) -> dict:
    spec = importlib.util.spec_from_file_location("jengo_vault_api", VAULT_HELPER)
    mod = importlib.util.module_from_spec(spec)
    with contextlib.redirect_stdout(io.StringIO()):
        spec.loader.exec_module(mod)
        return mod.get_credential_details(pid, cid, reason=reason)


def fetch_live(asof: date, requests_module=None) -> dict:
    """Return the raw snapshot dict. GET only."""
    import requests as rq
    rq = requests_module or rq
    fk = _vault(*FEDHA_CRED, "jw-11107 read-only invoice-to-cash reconcile")["password"]
    cc = _vault(*CLIENTS_CRED, "jw-11107 read-only invoice-to-cash reconcile")
    fh = {"X-API-Key": fk}

    def fget(path):
        r = rq.get(FEDHA_BASE + path, headers=fh, timeout=45)
        r.raise_for_status()
        return r.json()

    login = rq.post(CLIENTS_BASE + "/api/auth/login", json={"email": cc["username"], "password": cc["password"]}, timeout=45)
    login.raise_for_status()
    ch = {"Authorization": "Bearer " + login.json()["token"]}

    def cget(path):
        r = rq.get(CLIENTS_BASE + path, headers=ch, timeout=45)
        r.raise_for_status()
        return r.json()

    clients = cget("/api/clients")
    status = cget("/api/fedha-sync/status")
    snap = {
        "fedha_invoices": fget("/invoices"),
        "fedha_contracts": fget("/contracts"),
        "fedha_overview": fget("/contracts/overview"),
        "clients_agreements": cget("/api/agreements"),
        "clients_due": cget("/api/invoicing/due"),
        "clients_invoices": {c["id"]: cget(f"/api/clients/{c['id']}/invoices") for c in clients},
        "sync_unmatched": status.get("unmatched", []),
        "clients_list": [{"id": c["id"], "name": c["name"], "primaryContactName": c.get("primaryContactName")} for c in clients],
    }
    snap["_meta"] = {"asof": asof.isoformat(), "mode": "live"}
    return snap


def fetch_fedha(base_url: str, token: str, bearer: bool = True, requests_module=None) -> dict:
    """GET-only read of the three Fedha lists from any Fedha instance (for example a local test instance with a JWT)."""
    import requests as rq
    rq = requests_module or rq
    h = {"Authorization": "Bearer " + token} if bearer else {"X-API-Key": token}
    out = {}
    for k, path in (("fedha_invoices", "/invoices"), ("fedha_contracts", "/contracts"), ("fedha_overview", "/contracts/overview")):
        r = rq.get(base_url.rstrip("/") + path, headers=h, timeout=45)
        r.raise_for_status()
        out[k] = r.json()
    return out


def save_snapshot(snap: dict, folder: str | Path) -> None:
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for k, name in FILES.items():
        (folder / name).write_text(json.dumps(snap[k], ensure_ascii=False, indent=1), encoding="utf-8")


def load_snapshot(folder: str | Path) -> dict:
    folder = Path(folder)
    snap = {}
    for k, name in FILES.items():
        p = folder / name
        snap[k] = json.loads(p.read_text(encoding="utf-8")) if p.exists() else ([] if k != "clients_invoices" else {})
    return snap


def to_inputs(snap: dict, asof: date, delivery_proposals_file: str | None = None) -> Inputs:
    dp = None
    if delivery_proposals_file:
        dp = json.loads(Path(delivery_proposals_file).read_text(encoding="utf-8"))
    return Inputs(asof=asof, fedha_invoices=snap["fedha_invoices"], fedha_contracts=snap["fedha_contracts"],
                  fedha_overview=snap["fedha_overview"], clients_agreements=snap["clients_agreements"],
                  clients_due=snap["clients_due"], clients_invoices=snap["clients_invoices"],
                  sync_unmatched=snap["sync_unmatched"], clients_list=snap.get("clients_list", []), delivery_proposals=dp)
