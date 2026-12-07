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
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

import openpyxl

from sync_users import HERE, MEMBERS_XML, apartment_attribute, attr_value, connect, load_env, read_members

ZAPTEC_API = "https://api.zaptec.com"
BRF_NR = "9105"
IMD_TYPE = "MV"  # Motorvärmare/Laddstolpe
FIRST_DATA_ROW = 11


_TOKENS: dict[str, tuple[str, float]] = {}  # användare -> (token, giltig till)


class Zaptec:
    def __init__(self, username: str, password: str):
        # Token återanvänds tills den går ut – Zaptec svarar 503 vid täta inloggningar.
        cached = _TOKENS.get(username)
        if cached and cached[1] > time.time():
            self.token = cached[0]
            return
        data = urllib.parse.urlencode({"grant_type": "password", "username": username,
                                       "password": password}).encode()
        with urllib.request.urlopen(urllib.request.Request(f"{ZAPTEC_API}/oauth/token", data=data),
                                    timeout=60) as r:
            res = json.load(r)
        self.token = res["access_token"]
        _TOKENS[username] = (self.token, time.time() + int(res.get("expires_in", 3600)) - 60)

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


def apartment_lookup(users: list[dict] | None = None, use_librebooking: bool = True) -> dict[str, str]:
    """e-post (gemener) -> lägenhetsnummer från medlemmar.xml, och om use_librebooking
    även från LibreBooking (som då går före XML:en).

    users: färdighämtade LibreBooking-användare (annars hämtas de).
    """
    lookup: dict[str, str] = {}
    xml = MEMBERS_XML
    if xml.exists():
        members, _ = read_members(xml)
        lookup.update({m.email.lower(): m.apartment for m in members})
    elif not use_librebooking:
        raise RuntimeError("medlemmar.xml saknas – ladda upp en medlemsförteckning "
                           "eller använd LibreBooking för att koppla lägenheter")
    if not use_librebooking:
        return lookup
    lb = connect()
    try:
        attr_id = int(apartment_attribute(lb)["id"])
        for u in users if users is not None else lb.users():
            apt = attr_value(u, attr_id).lstrip("0")
            if u.get("emailAddress") and apt:
                lookup[u["emailAddress"].strip().lower()] = apt
    finally:
        lb.logout()
    return lookup


def compute_billing(month: str | None = None, users: list[dict] | None = None,
                    use_librebooking: bool = True) -> dict:
    """Hämtar månadens sessioner och summerar per lägenhet."""
    load_env(HERE / ".env")
    first, last = month_range(month)
    # Zaptec-tider är UTC; använd svenska (CET) månadsgränser.
    tz = dt.timezone(dt.timedelta(hours=1))
    start = dt.datetime.combine(first, dt.time(), tz).astimezone(dt.timezone.utc).replace(tzinfo=None)
    end = dt.datetime.combine(last + dt.timedelta(days=1), dt.time(), tz).astimezone(dt.timezone.utc).replace(tzinfo=None)

    for key in ("ZAPTEC_USER", "ZAPTEC_PASSWORD"):
        if not os.environ.get(key):
            raise RuntimeError(f"Sätt {key} (t.ex. i .env)")
    sessions = Zaptec(os.environ["ZAPTEC_USER"], os.environ["ZAPTEC_PASSWORD"]).sessions(start, end)
    lookup = apartment_lookup(users, use_librebooking)

    per_apt: dict[str, float] = defaultdict(float)
    per_apt_users: dict[str, set] = defaultdict(set)
    per_apt_count: dict[str, int] = defaultdict(int)
    unmatched: dict[str, float] = defaultdict(float)
    for s in sessions:
        kwh = float(s.get("Energy") or 0)
        email = (s.get("UserEmail") or s.get("UserUserName") or "").strip().lower()
        apt = lookup.get(email)
        if apt:
            per_apt[apt] += kwh
            per_apt_count[apt] += 1
            per_apt_users[apt].add(s.get("UserFullName") or email)
        else:
            unmatched[f"{s.get('UserFullName') or '(okänd)'} <{email or '-'}>"] += kwh

    rows = [{"apartment": apt, "kwh": round(per_apt[apt], 3), "billed": round(per_apt[apt]),
             "sessions": per_apt_count[apt], "users": sorted(per_apt_users[apt])}
            for apt in sorted(per_apt, key=int)]
    return {"month": f"{first:%Y-%m}", "first": first.isoformat(), "last": last.isoformat(),
            "session_count": len(sessions), "rows": rows, "used_librebooking": use_librebooking,
            "total_kwh": round(sum(per_apt.values()), 3),
            "unmatched": [{"who": w, "kwh": round(k, 3)} for w, k in sorted(unmatched.items())]}


def write_workbook(billing: dict, out, template: str | Path = HERE / "debiteringsmall.xlsx",
                   price_ex_moms: float | None = None) -> int:
    """Fyller i mallen och sparar till out (sökväg eller fil-objekt). Returnerar antal rader."""
    first, last = dt.date.fromisoformat(billing["first"]), dt.date.fromisoformat(billing["last"])
    wb = openpyxl.load_workbook(template)
    ws = wb["IMD"]
    ws["B4"] = BRF_NR
    ws["B5"] = IMD_TYPE
    ws["B8"] = "kWh"
    if price_ex_moms is not None:
        ws["B6"] = price_ex_moms
        ws["B7"] = round(price_ex_moms * 1.25, 4)
    row = FIRST_DATA_ROW
    for r in billing["rows"]:
        if r["billed"] < 1:
            continue
        ws.cell(row, 1, int(r["apartment"]))
        ws.cell(row, 2, 0)
        ws.cell(row, 3, r["billed"])
        ws.cell(row, 4, first).number_format = "yyyy-mm-dd"
        ws.cell(row, 5, last).number_format = "yyyy-mm-dd"
        row += 1
    wb.save(out)
    return row - FIRST_DATA_ROW


def main() -> int:
    load_env(HERE / ".env")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--month", help="ÅÅÅÅ-MM (standard: förra månaden)")
    ap.add_argument("--template", default=str(HERE / "debiteringsmall.xlsx"))
    ap.add_argument("--out", help="utfil (standard: debitering_laddning_ÅÅÅÅ-MM.xlsx)")
    ap.add_argument("--price-ex-moms", type=float, help="Kr/kWh exkl moms")
    ap.add_argument("--no-librebooking", action="store_true",
                    help="koppla lägenhet bara via medlemmar.xml, hämta inget från LibreBooking")
    args = ap.parse_args()

    try:
        b = compute_billing(args.month, use_librebooking=not args.no_librebooking)
    except RuntimeError as e:
        sys.exit(str(e))
    print(f"{b['session_count']} laddsessioner {b['first']} – {b['last']}")
    print(f"\n{'Lgh':>5} {'kWh':>9} {'Debiteras':>9}  Användare")
    for r in b["rows"]:
        print(f"{r['apartment']:>5} {r['kwh']:9.3f} {r['billed']:9d}  {', '.join(r['users'])}")
    if b["unmatched"]:
        print("\nOBS: sessioner som inte kunde kopplas till en lägenhet (ej med i filen):")
        for u in b["unmatched"]:
            print(f"  {u['who']}: {u['kwh']:.3f} kWh")

    out = Path(args.out or HERE / f"debitering_laddning_{b['month']}.xlsx")
    n = write_workbook(b, out, args.template, args.price_ex_moms)
    print(f"\n{n} rader, totalt {b['total_kwh']:.3f} kWh kopplat. Sparad: {out}")
    if args.price_ex_moms is None:
        print("Kr/enhet är inte ifyllt – ange --price-ex-moms om det ska stå i filen.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
