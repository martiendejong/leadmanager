"""Seed a LOCAL test Fedha (scratch database) with the synthetic customer used by the demo. Refuses non-local URLs."""
import json
import os
import sys
from urllib.parse import urlparse

import requests

base = sys.argv[1].rstrip("/")
if (urlparse(base).hostname or "") not in ("localhost", "127.0.0.1"):
    sys.exit("refusing: seed only a local test instance")
tok = os.environ["FEDHA_TOKEN"]
h = {"Authorization": "Bearer " + tok}
c = requests.post(base + "/contacts", json={"name": "Demo Klant", "companyName": "Demo Klant B.V.", "type": 1}, headers=h).json()
k = requests.post(base + "/contracts", json={"title": "Hosting en beheer demo.example", "invoiceDescription": "Hosting en beheer demo.example {month} {year}",
                  "contactId": c["id"], "frequency": 1, "amount": 45, "vatRate": 21, "startDate": "2026-11-01T00:00:00Z", "invoiceDay": 5, "isActive": True},
                  headers=h)
print(json.dumps({"contactId": c["id"], "contract": k.status_code}))
