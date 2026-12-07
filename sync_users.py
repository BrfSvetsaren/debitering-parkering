#!/usr/bin/env python3
"""Synka medlemmar från medlemmar.xml till LibreBooking-användare.

- Alla medlemmar med e-postadress blir en användare (unik per e-post).
- Lägenhetsnummer = fjärde talet i <lagenhet>, t.ex. 99-9105-1-28-5 -> 28,
  sparas i det anpassade användarattributet "Lägenhetsnummer".
- Nya användare skapas och sätts direkt som INAKTIVA.
- Befintliga användare (matchas på e-post) uppdateras om namn/telefon/lägenhet
  skiljer sig; deras status ändras aldrig.
- Användare i LibreBooking som saknas i XML:en rapporteras men raderas inte.

Körs som torrkörning som standard. Lägg till --apply för att skriva ändringar.

Inloggning läses från miljövariabler (eller .env bredvid skriptet):
  LIBREBOOKING_URL, LIBREBOOKING_USER, LIBREBOOKING_PASSWORD
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import secrets
import string
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Var medlemmar.xml m.m. sparas. Standard är projektmappen; i en container en volym.
DATA_DIR = Path(os.environ.get("DATA_DIR") or HERE)
MEMBERS_XML = DATA_DIR / "medlemmar.xml"
APARTMENT_ATTRIBUTE_LABEL = "Lägenhetsnummer"
LANGUAGE = "sv_sv"
TIMEZONE = "Europe/Stockholm"


# --------------------------------------------------------------------------- config

def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# --------------------------------------------------------------------------- XML

@dataclass
class Member:
    email: str
    first_name: str
    last_name: str
    phone: str
    apartments: list[int] = field(default_factory=list)
    member_numbers: list[str] = field(default_factory=list)
    names: list[str] = field(default_factory=list)

    @property
    def apartment(self) -> str:
        return str(min(self.apartments))


def apartment_number(lagenhet: str) -> int:
    parts = lagenhet.strip().split("-")
    if len(parts) < 4:
        raise ValueError(f"Oväntat lägenhetsformat: {lagenhet!r}")
    return int(parts[3])


def split_name(namn: str) -> tuple[str, str]:
    """'Efternamn, Förnamn' -> (förnamn, efternamn)."""
    if "," in namn:
        last, first = namn.split(",", 1)
    else:
        first, _, last = namn.rpartition(" ")
    return first.strip(), last.strip()


def clean_phone(raw: str) -> str:
    raw = (raw or "").strip()
    return "" if raw in ("", "-") else raw


def read_members(xml_path: Path) -> tuple[list[Member], list[str]]:
    """Returnerar (medlemmar, varningar). En medlem per unik e-postadress."""
    root = ET.parse(xml_path).getroot()
    by_email: dict[str, Member] = {}
    warnings: list[str] = []

    for row in root.findall("hbo_medlemsfort_tbl"):
        email = (row.findtext("epost_ex") or "").strip()
        if not email or email == "-" or "@" not in email:
            continue
        key = email.lower()
        namn = (row.findtext("namn") or "").strip()
        apt = apartment_number(row.findtext("lagenhet") or "")
        medlemsnr = (row.findtext("Medlemsnr") or "").strip()

        member = by_email.get(key)
        if member is None:
            first, last = split_name(namn)
            member = Member(email=email, first_name=first, last_name=last,
                            phone=clean_phone(row.findtext("mobil")))
            by_email[key] = member
        if apt not in member.apartments:
            member.apartments.append(apt)
        if medlemsnr not in member.member_numbers:
            member.member_numbers.append(medlemsnr)
        if namn not in member.names:
            member.names.append(namn)

    for m in by_email.values():
        if len(m.names) > 1:
            warnings.append(
                f"{m.email} delas av flera medlemmar ({'; '.join(m.names)}) – "
                f"en användare skapas för {m.first_name} {m.last_name}")
        if len(m.apartments) > 1:
            warnings.append(
                f"{m.email} har flera lägenheter {sorted(m.apartments)} – "
                f"Lägenhetsnummer sätts till {m.apartment}")
    return list(by_email.values()), warnings


# --------------------------------------------------------------------------- API

class LibreBooking:
    def __init__(self, base_url: str, username: str, password: str):
        self.base = base_url.rstrip("/")
        self.api = f"{self.base}/Web/Services/index.php"
        self.username = username
        self.password = password
        self.headers: dict[str, str] = {}
        self._web: urllib.request.OpenerDirector | None = None
        self._csrf: str | None = None

    # ---- REST
    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.api}{path}", data=data, method=method)
        req.add_header("Content-Type", "application/json")
        for k, v in self.headers.items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                text = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")
            raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {text}") from None
        return json.loads(text) if text.strip() else {}

    def login(self) -> None:
        res = self._request("POST", "/Authentication/Authenticate",
                            {"username": self.username, "password": self.password})
        if not res.get("isAuthenticated"):
            raise RuntimeError(f"Inloggning mot API misslyckades: {res.get('message')}")
        self.headers = {"X-Booked-SessionToken": res["sessionToken"],
                        "X-Booked-UserId": str(res["userId"])}

    def logout(self) -> None:
        if self.headers:
            try:
                self._request("POST", "/Authentication/SignOut", {
                    "userId": self.headers["X-Booked-UserId"],
                    "sessionToken": self.headers["X-Booked-SessionToken"]})
            except RuntimeError:
                pass

    def users(self) -> list[dict]:
        """Alla användare oavsett status.

        API:ts GetAllUsers returnerar bara aktiva användare, så id:n hämtas från
        adminsidan (filter "alla") och varje användare läses sedan via API:t.
        """
        if self._web is None:
            self._web_login()
        url = f"{self.base}/Web/admin/manage_users.php?as=0&pageSize=10000"
        page = self._web.open(url, timeout=120).read().decode("utf-8", "replace")
        ids = sorted({int(i) for i in re.findall(r"var user = \{\s*id:\s*(\d+)", page)})
        if not ids:
            raise RuntimeError("Hittade inga användare på adminsidan")
        return [self.user(i) for i in ids]

    def user(self, user_id: int) -> dict:
        return self._request("GET", f"/Users/{user_id}")

    def user_attributes(self) -> list[dict]:
        return self._request("GET", "/Attributes/Category/2").get("attributes", [])

    # ---- Webbgränssnitt
    # REST-API:t kan inte sätta status, och på den här servern nekas skrivningar
    # av användare via API:t ("Only application administrators ...") trots att
    # kontot är applikationsadministratör. Därför skrivs användare via adminsidan.
    def _web_post(self, query: str, fields: dict) -> str:
        if self._web is None:
            self._web_login()
        data = urllib.parse.urlencode({**fields, "CSRF_TOKEN": self._csrf}).encode()
        url = f"{self.base}/Web/admin/manage_users.php?{query}"
        with self._web.open(url, data=data, timeout=60) as resp:
            return resp.read().decode("utf-8", "replace")

    @staticmethod
    def _check(text: str, what: str) -> None:
        text = text.strip()
        if not text:
            return
        try:
            res = json.loads(text)
        except ValueError:
            raise RuntimeError(f"{what}: oväntat svar: {text[:300]}") from None
        errors = res.get("errors") if isinstance(res, dict) else None
        if errors or (isinstance(res, dict) and res.get("success") is False):
            raise RuntimeError(f"{what}: {errors or res}")

    def _form(self, p: dict) -> dict:
        form = {"fname": p["firstName"], "lname": p["lastName"], "email": p["emailAddress"],
                "username": p["userName"], "timezone": p["timezone"], "phone": p["phone"],
                "organization": p.get("organization", ""), "position": p.get("position", "")}
        for a in p.get("customAttributes", []):
            form[f"psiattribute[{a['attributeId']}]"] = a["attributeValue"]
        return form

    def find_user_id(self, email: str) -> int | None:
        q = urllib.parse.urlencode({"email": email})
        for u in self._request("GET", f"/Users/?{q}").get("users", []):
            if u["emailAddress"].strip().lower() == email.lower():
                return int(u["id"])
        return None

    def create_user(self, payload: dict) -> int:
        form = self._form(payload)
        form["password"] = payload["password"]
        form["group_id"] = ""
        # SEND_AS_EMAIL utelämnas medvetet: användaren ska inte få något mejl.
        self._check(self._web_post("action=addUser", form), f"Skapa {payload['emailAddress']}")
        uid = self.find_user_id(payload["emailAddress"])
        if uid is None:
            raise RuntimeError(f"Skapa {payload['emailAddress']}: användaren hittades inte efteråt")
        return uid

    def update_user(self, user_id: int, payload: dict) -> None:
        self._check(self._web_post(f"action=updateUser&uid={user_id}", self._form(payload)),
                    f"Uppdatera användare {user_id}")

    def _web_login(self) -> None:
        jar = http.cookiejar.CookieJar()
        self._web = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        self._web.open(f"{self.base}/Web/index.php", timeout=60).read()
        form = urllib.parse.urlencode({"email": self.username, "password": self.password,
                                       "login": "submit", "resume": "", "captcha": ""}).encode()
        self._web.open(f"{self.base}/Web/index.php", data=form, timeout=60).read()
        page = self._web.open(f"{self.base}/Web/admin/manage_users.php", timeout=60).read().decode()
        m = re.search(r'name="CSRF_TOKEN" value="([^"]+)"', page)
        if not m:
            raise RuntimeError("Inloggning i webbgränssnittet misslyckades (ingen CSRF-token)")
        self._csrf = m.group(1)

    def deactivate_user(self, user_id: int) -> None:
        self._web_post(f"uid={user_id}&action=deactivate", {})
        status = str(self.user(user_id).get("statusId"))
        if status == "1":
            raise RuntimeError(f"Användare {user_id} är fortfarande aktiv efter inaktivering")


# --------------------------------------------------------------------------- sync

def random_password(length: int = 24) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def attr_value(user: dict, attr_id: int) -> str:
    for a in user.get("customAttributes") or []:
        if int(a["id"]) == attr_id:
            return (a.get("value") or "").strip()
    return ""


def php_regex_to_python(regex: str) -> re.Pattern | None:
    if not regex:
        return None
    m = re.fullmatch(r"/(.*)/([a-z]*)", regex)
    pattern, flags = (m.group(1), m.group(2)) if m else (regex, "")
    return re.compile(pattern, re.IGNORECASE if "i" in flags else 0)


def same_apartment(a: str, b: str) -> bool:
    return a.lstrip("0") == b.lstrip("0")


def connect() -> LibreBooking:
    """Inloggad LibreBooking-klient enligt miljövariabler/.env."""
    load_env(HERE / ".env")
    url = os.environ.get("LIBREBOOKING_URL", "https://boka.brfsvetsaren.se")
    user = os.environ.get("LIBREBOOKING_USER")
    pwd = os.environ.get("LIBREBOOKING_PASSWORD")
    if not user or not pwd:
        raise RuntimeError("Sätt LIBREBOOKING_USER och LIBREBOOKING_PASSWORD (t.ex. i .env)")
    lb = LibreBooking(url, user, pwd)
    lb.login()
    return lb


@dataclass
class SyncPlan:
    apt_attr_id: int
    apt_regex: str
    to_create: list[Member]
    to_update: list[tuple[Member, dict, list[str]]]
    invalid: list[Member]
    not_in_xml: list[dict]


def apartment_attribute(lb: LibreBooking) -> dict:
    attrs = [a for a in lb.user_attributes() if a["label"] == APARTMENT_ATTRIBUTE_LABEL]
    if not attrs:
        raise RuntimeError(f"Hittar inget användarattribut '{APARTMENT_ATTRIBUTE_LABEL}'")
    return attrs[0]


def plan_sync(lb: LibreBooking, members: list[Member], users: list[dict] | None = None) -> SyncPlan:
    attr = apartment_attribute(lb)
    apt_attr_id = int(attr["id"])
    apt_regex = php_regex_to_python(attr.get("regex") or "")
    if users is None:
        users = lb.users()
    existing = {u["emailAddress"].strip().lower(): u for u in users if u.get("emailAddress")}
    to_create, to_update, invalid = [], [], []

    for m in members:
        if apt_regex and not apt_regex.search(m.apartment):
            invalid.append(m)
            continue
        u = existing.get(m.email.lower())
        if u is None:
            to_create.append(m)
            continue
        changes = []
        if u["firstName"] != m.first_name or u["lastName"] != m.last_name:
            changes.append(f"namn '{u['firstName']} {u['lastName']}' -> '{m.first_name} {m.last_name}'")
        if (u.get("phoneNumber") or "") != m.phone and m.phone:
            changes.append(f"telefon '{u.get('phoneNumber') or ''}' -> '{m.phone}'")
        cur_apt = attr_value(u, apt_attr_id)
        if not same_apartment(cur_apt, m.apartment):
            changes.append(f"lägenhet '{cur_apt}' -> '{m.apartment}'")
        if changes:
            to_update.append((m, u, changes))

    xml_emails = {m.email.lower() for m in members}
    not_in_xml = [u for e, u in existing.items() if e not in xml_emails]
    return SyncPlan(apt_attr_id, attr.get("regex") or "", to_create, to_update, invalid, not_in_xml)


def create_member(lb: LibreBooking, m: Member, apt_attr_id: int) -> int:
    """Skapar användaren och inaktiverar den direkt. Returnerar id."""
    payload = {
        "firstName": m.first_name, "lastName": m.last_name,
        "emailAddress": m.email, "userName": m.email,
        "timezone": TIMEZONE, "language": LANGUAGE, "phone": m.phone,
        "organization": "", "position": "",
        "password": random_password(),
        "customAttributes": [{"attributeId": apt_attr_id, "attributeValue": m.apartment}],
    }
    uid = lb.create_user(payload)
    lb.deactivate_user(uid)
    return uid


def update_member(lb: LibreBooking, m: Member, u: dict, apt_attr_id: int) -> None:
    full = lb.user(int(u["id"]))
    payload = {
        "firstName": m.first_name, "lastName": m.last_name,
        "emailAddress": full["emailAddress"], "userName": full["userName"],
        "timezone": full.get("timezone") or TIMEZONE,
        "phone": m.phone or full.get("phoneNumber") or "",
        "organization": full.get("organization") or "",
        "position": full.get("position") or "",
        "customAttributes": [{"attributeId": apt_attr_id, "attributeValue": m.apartment}],
        "groups": [int(g["id"]) for g in full.get("groups") or []],
    }
    lb.update_user(int(u["id"]), payload)


def main() -> int:
    load_env(HERE / ".env")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--xml", default=str(MEMBERS_XML))
    ap.add_argument("--apply", action="store_true", help="skriv ändringar (annars torrkörning)")
    ap.add_argument("--no-update", action="store_true", help="skapa bara nya, uppdatera inte befintliga")
    ap.add_argument("--limit", type=int, help="skapa högst så här många nya användare (för test)")
    args = ap.parse_args()

    members, warnings = read_members(Path(args.xml))
    print(f"{len(members)} unika medlemmar med e-post i {args.xml}")
    for w in warnings:
        print(f"  OBS: {w}")

    try:
        lb = connect()
    except RuntimeError as e:
        sys.exit(str(e))
    try:
        plan = plan_sync(lb, members)

        if plan.invalid:
            print(f"\n{len(plan.invalid)} medlemmar hoppas över – Lägenhetsnummer godkänns inte av "
                  f"attributets regex {plan.apt_regex!r} i LibreBooking:")
            for m in plan.invalid:
                print(f"  {m.email:40} lgh {m.apartment}")

        print(f"\nSkapa (inaktiva): {len(plan.to_create)}")
        for m in plan.to_create:
            print(f"  + {m.first_name} {m.last_name} <{m.email}> lgh {m.apartment}")
        print(f"\nUppdatera: {0 if args.no_update else len(plan.to_update)}")
        if not args.no_update:
            for m, u, changes in plan.to_update:
                print(f"  ~ {m.email}: {', '.join(changes)}")
        print(f"\nFinns i LibreBooking men inte i XML (rörs ej): {len(plan.not_in_xml)}")
        for u in plan.not_in_xml:
            print(f"  ? {u['userName']} <{u['emailAddress']}>")

        if not args.apply:
            print("\nTorrkörning – inget ändrat. Kör med --apply för att genomföra.")
            return 0

        errors = 0
        to_create, to_update = plan.to_create, plan.to_update
        if args.limit is not None:
            to_create = to_create[:args.limit]
            to_update = to_update[:args.limit]
        for m in to_create:
            try:
                uid = create_member(lb, m, plan.apt_attr_id)
                print(f"Skapad + inaktiverad: {m.email} (id {uid})")
            except RuntimeError as e:
                errors += 1
                print(f"FEL: {e}", file=sys.stderr)

        if not args.no_update:
            for m, u, _ in to_update:
                try:
                    update_member(lb, m, u, plan.apt_attr_id)
                    print(f"Uppdaterad: {m.email}")
                except RuntimeError as e:
                    errors += 1
                    print(f"FEL: {e}", file=sys.stderr)

        print(f"\nKlart. {errors} fel.")
        return 1 if errors else 0
    finally:
        lb.logout()


if __name__ == "__main__":
    sys.exit(main())
