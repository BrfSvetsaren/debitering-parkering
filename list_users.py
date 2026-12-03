#!/usr/bin/env python3
"""Lista alla användare i LibreBooking med Lägenhetsnummer.

Inloggning som i sync_users.py: LIBREBOOKING_URL, LIBREBOOKING_USER,
LIBREBOOKING_PASSWORD (miljövariabler eller .env). --csv skriver CSV till stdout.
"""
from __future__ import annotations

import csv
import os
import sys

from sync_users import APARTMENT_ATTRIBUTE_LABEL, HERE, LibreBooking, attr_value, load_env


def main() -> int:
    load_env(HERE / ".env")
    url = os.environ.get("LIBREBOOKING_URL", "https://boka.brfsvetsaren.se")
    user, pwd = os.environ.get("LIBREBOOKING_USER"), os.environ.get("LIBREBOOKING_PASSWORD")
    if not user or not pwd:
        sys.exit("Sätt LIBREBOOKING_USER och LIBREBOOKING_PASSWORD (t.ex. i .env)")

    lb = LibreBooking(url, user, pwd)
    lb.login()
    try:
        attrs = [a for a in lb.user_attributes() if a["label"] == APARTMENT_ATTRIBUTE_LABEL]
        if not attrs:
            sys.exit(f"Hittar inget användarattribut '{APARTMENT_ATTRIBUTE_LABEL}'")
        apt_id = int(attrs[0]["id"])
        rows = []
        for u in lb.users():
            rows.append({
                "id": u.get("id"),
                "lagenhet": attr_value(u, apt_id),
                "namn": f"{u.get('firstName', '')} {u.get('lastName', '')}".strip(),
                "epost": u.get("emailAddress", ""),
                "status": "aktiv" if str(u.get("statusId")) == "1" else "inaktiv",
            })
    finally:
        lb.logout()

    rows.sort(key=lambda r: (int(r["lagenhet"]) if r["lagenhet"].isdigit() else 10**9, r["namn"]))
    if "--csv" in sys.argv:
        w = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    else:
        print(f"{'Lgh':>5}  {'Namn':30} {'E-post':40} Status")
        for r in rows:
            print(f"{r['lagenhet'] or '-':>5}  {r['namn'][:30]:30} {r['epost'][:40]:40} {r['status']}")
        print(f"\n{len(rows)} användare, {sum(1 for r in rows if not r['lagenhet'])} utan lägenhetsnummer")
    return 0


if __name__ == "__main__":
    sys.exit(main())
