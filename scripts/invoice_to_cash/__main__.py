"""CLI: python -m invoice_to_cash <report|propose|approve|apply> ...   (run from the scripts directory)"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from . import draft, report, sources
from .reconcile import reconcile


def cmd_report(a) -> int:
    asof = date.fromisoformat(a.asof) if a.asof else date.today()
    if a.snapshot:
        snap = sources.load_snapshot(a.snapshot)
        if a.fedha_url:   # Clients part from files, Fedha part from a (test) Fedha instance
            snap.update(sources.fetch_fedha(a.fedha_url, draft.token_from_env(a.fedha_token_env)))
    else:
        snap = sources.fetch_live(asof)
        if a.save_snapshot:
            sources.save_snapshot(snap, a.save_snapshot)
    res = reconcile(sources.to_inputs(snap, asof, a.delivery_proposals))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"reconcile-{asof}.json").write_text(report.to_json(res), encoding="utf-8")
    (out / f"reconcile-{asof}.md").write_text(report.to_markdown(res), encoding="utf-8")
    counts = res.baseline["action_items"]
    print(f"asof {asof}: " + ", ".join(f"{k}={v}" for k, v in counts.items()) + f" -> {out}")
    return 0


def cmd_propose(a) -> int:
    data = json.loads(Path(a.report).read_text(encoding="utf-8"))
    ledger = draft.Ledger(a.ledger)
    new = draft.propose(ledger, data["findings"])
    print(f"{len(new)} new draft proposal(s); {len(ledger.data['proposals'])} total in {a.ledger}")
    for p in new:
        print(" ", p["id"], p["kind"], p["finding_key"], p["summary"])
    return 0


def cmd_approve(a) -> int:
    ledger = draft.Ledger(a.ledger)
    p = draft.approve(ledger, a.id, a.approved_by, a.approval_ref)
    print(f"{p['id']} approved by {p['approved_by']} ({p['approval_ref']}); still nothing is sent")
    return 0


def cmd_apply(a) -> int:
    ledger = draft.Ledger(a.ledger)
    token = draft.token_from_env(a.token_env)
    p = draft.apply(ledger, a.id, a.base_url, token, allow_hosts=a.allow_host, write_approval_ref=a.write_approval_ref)
    print(f"{p['id']} {p['status']}: {json.dumps(p.get('result'), ensure_ascii=False)}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="invoice_to_cash")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report", help="read-only reconcile (live or from a snapshot folder)")
    r.add_argument("--asof"); r.add_argument("--snapshot"); r.add_argument("--save-snapshot")
    r.add_argument("--delivery-proposals"); r.add_argument("--out", required=True)
    r.add_argument("--fedha-url", help="with --snapshot: read the Fedha part from this instance instead (bearer token in --fedha-token-env)")
    r.add_argument("--fedha-token-env", default="FEDHA_TOKEN")
    r.set_defaults(fn=cmd_report)
    p = sub.add_parser("propose", help="turn draftable findings of a report into draft proposals (ledger only)")
    p.add_argument("--report", required=True); p.add_argument("--ledger", required=True); p.set_defaults(fn=cmd_propose)
    ap_ = sub.add_parser("approve", help="record that Martien or Sandra approved creating a DRAFT (does not send)")
    ap_.add_argument("--ledger", required=True); ap_.add_argument("--id", required=True)
    ap_.add_argument("--approved-by", required=True); ap_.add_argument("--approval-ref", required=True); ap_.set_defaults(fn=cmd_approve)
    ax = sub.add_parser("apply", help="create the approved DRAFT in Fedha (localhost only unless a write approval ref is given)")
    ax.add_argument("--ledger", required=True); ax.add_argument("--id", required=True); ax.add_argument("--base-url", required=True)
    ax.add_argument("--token-env", default="FEDHA_TOKEN", help="name of the env var holding the Fedha bearer token")
    ax.add_argument("--allow-host", action="append", default=[]); ax.add_argument("--write-approval-ref"); ax.set_defaults(fn=cmd_apply)
    a = ap.parse_args(argv)
    try:
        return a.fn(a)
    except draft.DraftRefused as e:
        print("REFUSED: " + str(e), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
