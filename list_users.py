#!/usr/bin/env python3
"""Lista alla användare i LibreBooking med Lägenhetsnummer.

Inloggning som i sync_users.py: LIBREBOOKING_URL, LIBREBOOKING_USER,
LIBREBOOKING_PASSWORD (miljövariabler eller .env). --csv skriver CSV till stdout.
"""
from __future__ import annotations

import csv
import sys

from sync_users import apartment_attribute, attr_value, connect


def user_rows(users: list[dict], apt_attr_id: int) -> list[dict]:
    rows = [{
        "id": u.get("id"),
        "lagenhet": attr_value(u, apt_attr_id),
        "namn": f"{u.get('firstName', '')} {u.get('lastName', '')}".strip(),
        "epost": u.get("emailAddress", ""),
        "telefon": u.get("phoneNumber") or "",
        "status": "aktiv" if str(u.get("statusId")) == "1" else "inaktiv",
    } for u in users]
    rows.sort(key=lambda r: (int(r["lagenhet"]) if r["lagenhet"].isdigit() else 10**9, r["namn"]))
    return rows


def fetch_users() -> tuple[list[dict], list[dict]]:
    """Returnerar (rå användardata från API:t, tabellrader)."""
    lb = connect()
    try:
        apt_id = int(apartment_attribute(lb)["id"])
        users = lb.users()
    finally:
        lb.logout()
    return users, user_rows(users, apt_id)


def main() -> int:
    try:
        _, rows = fetch_users()
    except RuntimeError as e:
        sys.exit(str(e))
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
