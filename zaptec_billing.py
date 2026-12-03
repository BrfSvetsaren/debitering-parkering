#!/usr/bin/env python3
"""Skapa debiteringsfil (IMD) för laddning från Zaptec för en månad.

- Hämtar alla laddsessioner för månaden från Zaptec (chargehistory).
- Kopplar sessionens användare (e-post) till Lägenhetsnummer i LibreBooking,
  med medlemmar.xml som reserv.
- Fyller i debiteringsmall.xlsx: en rad per lägenhet, IMD-typ MV, enhet kWh.
  Mätarställning from = 0, tom = månadens förbrukning avrundad till hela kWh
  (mallen tillåter bara heltal; förbrukningen = tom - from).

Standard är förra månaden. Ange t.ex. --month 2026-11 för en annan.
Inloggning från .env: ZAPTEC_USER, ZAPTEC_PASSWORD, LIBREBOOKING_USER, LIBREBOOKING_PASSWORD.
Valfritt: --price-ex-moms för Kr/enhet exkl moms (inkl moms räknas som +25 %).
"""
from __future__ import annotations

import argparse
import calendar
import datetime as dt
import json
import os
import sys
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

import openpyxl

from sync_users import (APARTMENT_ATTRIBUTE_LABEL, HERE, LibreBooking, attr_value,
                        load_env, read_members)

ZAPTEC_API = "https://api.zaptec.com"
BRF_NR = "9105"
IMD_TYPE = "MV"  # Motorvärmare/Laddstolpe
FIRST_DATA_ROW = 11


class Zaptec:
    def __init__(self, username: str, password: str):
        data = urllib.parse.urlencode({"grant_type": "password", "username": username,
                                       "password": password}).encode()
        with urllib.request.urlopen(urllib.request.Request(f"{ZAPTEC_API}/oauth/token", data=data),
                                    timeout=60) as r:
            self.token = json.load(r)["access_token"]

    def get(self, path: str, **params) -> dict:
        url = f"{ZAPTEC_API}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}",
                                                   "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)

    def sessions(self, start: dt.datetime, end: dt.datetime) -> list[dict]:
        out, page = [], 0
        while True:
            res = self.get("/api/chargehistory", From=start.isoformat(), To=end.isoformat(),
                           PageSize=500, PageIndex=page, DetailLevel=0)
            out += res.get("Data") or []
            page += 1
            if page >= (res.get("Pages") or 0):
                return out


def month_range(month: str | None) -> tuple[dt.date, dt.date]:
    if month:
        y, m = map(int, month.split("-"))
    else:
        first_this = dt.date.today().replace(day=1)
        last_prev = first_this - dt.timedelta(days=1)
        y, m = last_prev.year, last_prev.month
    return dt.date(y, m, 1), dt.date(y, m, calendar.monthrange(y, m)[1])


def apartment_lookup() -> dict[str, str]:
    """e-post (gemener) -> lägenhetsnummer. LibreBooking först, medlemmar.xml som reserv."""
    lookup: dict[str, str] = {}
    xml = HERE / "medlemmar.xml"
    if xml.exists():
        members, _ = read_members(xml)
        lookup.update({m.email.lower(): m.apartment for m in members})
    lb = LibreBooking(os.environ.get("LIBREBOOKING_URL", "https://boka.brfsvetsaren.se"),
                      os.environ["LIBREBOOKING_USER"], os.environ["LIBREBOOKING_PASSWORD"])
    lb.login()
    try:
        attr = next(a for a in lb.user_attributes() if a["label"] == APARTMENT_ATTRIBUTE_LABEL)
        for u in lb.users():
            apt = attr_value(u, int(attr["id"])).lstrip("0")
            if u.get("emailAddress") and apt:
                lookup[u["emailAddress"].strip().lower()] = apt
    finally:
        lb.logout()
    return lookup


def main() -> int:
    load_env(HERE / ".env")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--month", help="ÅÅÅÅ-MM (standard: förra månaden)")
    ap.add_argument("--template", default=str(HERE / "debiteringsmall.xlsx"))
    ap.add_argument("--out", help="utfil (standard: debitering_laddning_ÅÅÅÅ-MM.xlsx)")
    ap.add_argument("--price-ex-moms", type=float, help="Kr/kWh exkl moms")
    args = ap.parse_args()

    first, last = month_range(args.month)
    # Zaptec-tider är UTC; använd svenska månadsgränser.
    tz = dt.timezone(dt.timedelta(hours=1))  # CET (vintertid); räcker för månadsgräns
    start = dt.datetime.combine(first, dt.time(), tz).astimezone(dt.timezone.utc)
    end = dt.datetime.combine(last + dt.timedelta(days=1), dt.time(), tz).astimezone(dt.timezone.utc)

    z = Zaptec(os.environ["ZAPTEC_USER"], os.environ["ZAPTEC_PASSWORD"])
    sessions = z.sessions(start.replace(tzinfo=None), end.replace(tzinfo=None))
    print(f"{len(sessions)} laddsessioner {first} – {last}")

    lookup = apartment_lookup()
    per_apt: dict[str, float] = defaultdict(float)
    per_apt_users: dict[str, set] = defaultdict(set)
    unmatched: dict[str, float] = defaultdict(float)
    for s in sessions:
        kwh = float(s.get("Energy") or 0)
        email = (s.get("UserEmail") or s.get("UserUserName") or "").strip().lower()
        apt = lookup.get(email)
        if apt:
            per_apt[apt] += kwh
            per_apt_users[apt].add(s.get("UserFullName") or email)
        else:
            unmatched[f"{s.get('UserFullName') or '(okänd)'} <{email or '-'}>"] += kwh

    wb = openpyxl.load_workbook(args.template)
    ws = wb["IMD"]
    ws["B4"] = BRF_NR
    ws["B5"] = IMD_TYPE
    ws["B8"] = "kWh"
    if args.price_ex_moms is not None:
        ws["B6"] = args.price_ex_moms
        ws["B7"] = round(args.price_ex_moms * 1.25, 4)

    row = FIRST_DATA_ROW
    print(f"\n{'Lgh':>5} {'kWh':>9} {'Debiteras':>9}  Användare")
    for apt in sorted(per_apt, key=int):
        kwh = per_apt[apt]
        billed = round(kwh)
        print(f"{apt:>5} {kwh:9.3f} {billed:9d}  {', '.join(sorted(per_apt_users[apt]))}")
        if billed < 1:
            continue
        ws.cell(row, 1, int(apt))
        ws.cell(row, 2, 0)
        ws.cell(row, 3, billed)
        ws.cell(row, 4, first)
        ws.cell(row, 5, last)
        ws.cell(row, 4).number_format = ws.cell(row, 5).number_format = "yyyy-mm-dd"
        row += 1

    if unmatched:
        print("\nOBS: sessioner som inte kunde kopplas till en lägenhet (ej med i filen):")
        for who, kwh in sorted(unmatched.items()):
            print(f"  {who}: {kwh:.3f} kWh")

    out = Path(args.out or HERE / f"debitering_laddning_{first:%Y-%m}.xlsx")
    wb.save(out)
    total = sum(per_apt.values())
    print(f"\n{row - FIRST_DATA_ROW} rader, totalt {total:.3f} kWh kopplat. Sparad: {out}")
    if args.price_ex_moms is None:
        print("Kr/enhet är inte ifyllt – ange --price-ex-moms om det ska stå i filen.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
