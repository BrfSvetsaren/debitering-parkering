#!/usr/bin/env python3
"""Webbgränssnitt för parkeringsdebitering.

Startar en lokal webbserver (endast standardbiblioteket) med tre flikar:
  - Användare:  lista LibreBooking-användare med lägenhetsnummer
  - Synk:       förhandsgranska och genomför synk från medlemmar.xml
  - Debitering: hämta laddning från Zaptec och ladda ner debiteringsfilen

    python3 webapp.py                 # http://127.0.0.1:8000
    python3 webapp.py --port 8080

Servern lyssnar bara på localhost som standard, eftersom den använder
inloggningsuppgifterna i .env. Använd --host 0.0.0.0 bara på ett betrott nät.
"""
from __future__ import annotations

import argparse
import io
import json
import signal
import threading
import time
import traceback
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import list_users
import sync_users
import zaptec_billing
from sync_users import DATA_DIR, HERE, MEMBERS_XML, load_env

STATIC = HERE / "web"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


# --------------------------------------------------------------------------- state

class UserCache:
    """Användarhämtningen tar tid (ett API-anrop per användare), så den cachas."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.users: list[dict] | None = None
        self.rows: list[dict] | None = None
        self.fetched_at: float | None = None

    def get(self, refresh: bool = False) -> tuple[list[dict], list[dict], float]:
        with self.lock:
            if refresh or self.users is None:
                self.users, self.rows = list_users.fetch_users()
                self.fetched_at = time.time()
            return self.users, self.rows, self.fetched_at

    def peek(self) -> tuple[list[dict] | None, float | None]:
        """Cachade rader utan att hämta något."""
        with self.lock:
            return self.rows, self.fetched_at

    def invalidate(self) -> None:
        with self.lock:
            self.users = self.rows = self.fetched_at = None


CACHE = UserCache()
SYNC_LOCK = threading.Lock()


def member_dict(m: sync_users.Member) -> dict:
    return {"email": m.email, "name": f"{m.first_name} {m.last_name}", "phone": m.phone,
            "apartment": m.apartment}


def load_members(xml: Path | None = None) -> tuple[list[sync_users.Member], list[str]]:
    xml = xml or MEMBERS_XML
    if not xml.exists():
        raise RuntimeError(f"Hittar inte {xml.name} i projektmappen")
    return sync_users.read_members(xml)


def sync_plan() -> dict:
    members, warnings = load_members()
    users, _, _ = CACHE.get()
    lb = sync_users.connect()
    try:
        plan = sync_users.plan_sync(lb, members, users)
    finally:
        lb.logout()
    return {
        "member_count": len(members),
        "warnings": warnings,
        "regex": plan.apt_regex,
        "to_create": [member_dict(m) for m in plan.to_create],
        "to_update": [{**member_dict(m), "changes": c} for m, _, c in plan.to_update],
        "invalid": [member_dict(m) for m in plan.invalid],
        "not_in_xml": [{"name": f"{u.get('firstName', '')} {u.get('lastName', '')}".strip(),
                        "email": u.get("emailAddress", "")} for u in plan.not_in_xml],
    }


def sync_apply(create: bool, update: bool) -> dict:
    if not SYNC_LOCK.acquire(blocking=False):
        raise RuntimeError("En synk pågår redan")
    try:
        members, _ = load_members()
        lb = sync_users.connect()
        log, errors = [], 0
        try:
            # Planen räknas om på servern med färsk data – klienten styr bara vad som görs.
            plan = sync_users.plan_sync(lb, members)
            if create:
                for m in plan.to_create:
                    try:
                        uid = sync_users.create_member(lb, m, plan.apt_attr_id)
                        log.append({"ok": True, "text": f"Skapad (inaktiv): {m.email} – id {uid}"})
                    except RuntimeError as e:
                        errors += 1
                        log.append({"ok": False, "text": str(e)})
            if update:
                for m, u, _ in plan.to_update:
                    try:
                        sync_users.update_member(lb, m, u, plan.apt_attr_id)
                        log.append({"ok": True, "text": f"Uppdaterad: {m.email}"})
                    except RuntimeError as e:
                        errors += 1
                        log.append({"ok": False, "text": str(e)})
        finally:
            lb.logout()
            CACHE.invalidate()
        return {"errors": errors, "log": log}
    finally:
        SYNC_LOCK.release()


MAX_UPLOAD = 20 * 1024 * 1024
MEMBERS_LOCK = threading.Lock()


MEMBERS_META = DATA_DIR / "medlemmar.meta.json"


def members_info() -> dict:
    """Status för medlemmar.xml: när den laddades upp (eller ändrades) och hur många medlemmar."""
    target = MEMBERS_XML
    if not target.exists():
        return {"exists": False}
    mtime = target.stat().st_mtime
    info = {"exists": True, "updated_at": mtime, "source": "file", "filename": target.name}
    try:
        meta = json.loads(MEMBERS_META.read_text(encoding="utf-8"))
        # Metadata gäller bara om filen inte bytts ut för hand efter uppladdningen.
        if abs(meta.get("file_mtime", 0) - mtime) < 1:
            info.update(source="upload", updated_at=meta["uploaded_at"],
                        filename=meta.get("filename") or target.name)
    except (OSError, ValueError, KeyError):
        pass
    try:
        members, warnings = sync_users.read_members(target)
        info.update(member_count=len(members), warning_count=len(warnings))
    except Exception as e:  # noqa: BLE001
        info["error"] = f"Filen kan inte läsas: {e}"
    return info


def upload_members(data: bytes, filename: str = "") -> dict:
    """Validera en uppladdad medlems-XML och ersätt medlemmar.xml (gammal sparas som .bak)."""
    if not data.strip():
        raise RuntimeError("Filen är tom")
    target = MEMBERS_XML
    tmp = DATA_DIR / "medlemmar.xml.upload"
    with MEMBERS_LOCK:
        tmp.write_bytes(data)
        try:
            members, warnings = sync_users.read_members(tmp)
        except Exception as e:  # noqa: BLE001
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"Kunde inte läsa filen som medlemsförteckning: {e}") from None
        if not members:
            tmp.unlink(missing_ok=True)
            raise RuntimeError("Hittade inga medlemmar med e-post i filen "
                               "(väntade <hbo_medlemsfort_tbl>-rader)")
        if target.exists():
            target.replace(DATA_DIR / "medlemmar.xml.bak")
        tmp.replace(target)
        MEMBERS_META.write_text(json.dumps({
            "uploaded_at": time.time(), "filename": Path(filename).name[:200],
            "file_mtime": target.stat().st_mtime}, ensure_ascii=False), encoding="utf-8")
    _BILLING.clear()
    return {"member_count": len(members), "warnings": warnings, "info": members_info()}


_BILLING: dict[str, tuple[dict, float]] = {}
BILLING_TTL = 300  # sekunder – nedladdningen återanvänder förhandsgranskningen


def billing(month: str | None, use_librebooking: bool, cached: bool = False) -> dict:
    key = f"{month or ''}|{use_librebooking}"
    hit = _BILLING.get(key)
    if cached and hit and time.time() - hit[1] < BILLING_TTL:
        return hit[0]
    users = CACHE.get()[0] if use_librebooking else None
    b = zaptec_billing.compute_billing(month or None, users, use_librebooking)
    _BILLING[key] = (b, time.time())
    return b


# --------------------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "Parkeringsdebitering/1.0"

    def log_message(self, fmt: str, *args) -> None:
        print(f"{self.address_string()} {fmt % args}")

    # ---- svar
    def send_json(self, data, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, body: bytes, mime: str, filename: str | None = None) -> None:
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def fail(self, e: Exception) -> None:
        traceback.print_exc()
        self.send_json({"error": str(e) or e.__class__.__name__}, 500)

    # ---- routing
    def do_GET(self) -> None:
        url = urllib.parse.urlparse(self.path)
        q = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
        try:
            if url.path in ("/", "/index.html"):
                self.send_bytes((STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/api/members":
                self.send_json(members_info())
            elif url.path == "/api/users":
                # Utan fetch=1 returneras bara det som redan är hämtat – inget anrop till LibreBooking.
                if q.get("fetch") == "1":
                    _, rows, ts = CACHE.get(refresh=True)
                else:
                    rows, ts = CACHE.peek()
                self.send_json({"users": rows, "fetched_at": ts})
            elif url.path == "/api/sync/plan":
                self.send_json(sync_plan())
            elif url.path == "/api/billing":
                self.send_json(billing(q.get("month"), q.get("lb") == "1"))
            elif url.path == "/api/billing.xlsx":
                b = billing(q.get("month"), q.get("lb") == "1", cached=True)
                price = float(q["price"].replace(",", ".")) if q.get("price") else None
                buf = io.BytesIO()
                zaptec_billing.write_workbook(b, buf, price_ex_moms=price)
                self.send_bytes(buf.getvalue(), XLSX_MIME, f"debitering_laddning_{b['month']}.xlsx")
            else:
                self.send_json({"error": "Hittades inte"}, 404)
        except Exception as e:  # noqa: BLE001 – visa felet i gränssnittet
            self.fail(e)

    def do_POST(self) -> None:
        # Skydd mot att andra webbsidor skickar anrop hit: kräv en egen header
        # (tvingar CORS-preflight som servern inte besvarar) och samma origin.
        origin = self.headers.get("Origin")
        if self.headers.get("X-Requested-By") != "parkeringsdebitering" or (
                origin and urllib.parse.urlparse(origin).netloc != self.headers.get("Host")):
            self.send_json({"error": "Otillåten begäran"}, HTTPStatus.FORBIDDEN)
            return
        url = urllib.parse.urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_UPLOAD:
                self.send_json({"error": "Filen är för stor"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            raw = self.rfile.read(length)
            if url.path == "/api/members":
                name = urllib.parse.unquote(self.headers.get("X-Filename") or "")
                self.send_json(upload_members(raw, name))
                return
            body = json.loads(raw or b"{}")
            if url.path == "/api/sync/apply":
                self.send_json(sync_apply(bool(body.get("create")), bool(body.get("update"))))
            else:
                self.send_json({"error": "Hittades inte"}, 404)
        except Exception as e:  # noqa: BLE001
            self.fail(e)


def main() -> None:
    load_env(HERE / ".env")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Parkeringsdebitering körs på http://{args.host}:{args.port}  (Ctrl+C för att avsluta)")
    # Avsluta snyggt på SIGTERM (t.ex. när Kubernetes stoppar podden).
    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
