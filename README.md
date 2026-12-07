# debitering-parkering

Verktyg för Brf Svetsaren för att hålla användarlistan i [LibreBooking](https://boka.brfsvetsaren.se)
uppdaterad och för att skapa månadens debiteringsfil för laddning från Zaptec.

## Förutsättningar

- Python 3.10+
- `openpyxl` (för Excel-filerna): `pip install openpyxl`
- En fil `.env` i projektmappen (checkas **inte** in):

  ```
  LIBREBOOKING_USER=<admin-e-post>
  LIBREBOOKING_PASSWORD=<lösenord>
  ZAPTEC_USER=<zaptec-e-post>
  ZAPTEC_PASSWORD=<lösenord>
  # valfritt, standard är https://boka.brfsvetsaren.se
  # LIBREBOOKING_URL=https://boka.brfsvetsaren.se
  ```

- `medlemmar.xml` – medlemsförteckning exporterad som XML (innehåller personuppgifter
  och checkas **inte** in). Kan också laddas upp i webbgränssnittets Debitering-flik.

### Hämta medlemsförteckningen från HSB

1. Logga in på [hsb.se](https://www.hsb.se).
2. Gå till **Verktyg → Fastighetsrapporter** och välj rapporten **Medlemsförteckning**.
3. Kryssa i kolumnen **E-post** i listan till höger, så att e-postadresserna kommer med.
4. Klicka på **Uppdatera vy**.
5. Klicka på **Export**, välj **Data** och formatet **XML** och klicka på **Exportera**.
6. Spara filen som `medlemmar.xml` i projektmappen, eller ladda upp den i webbgränssnittet.

## Webbgränssnitt

```sh
python3 webapp.py              # öppna http://127.0.0.1:8000
python3 webapp.py --port 8080
```

Tre flikar:

- **Användare** – hämta (på knapptryck) och sök/filtrera bland LibreBooking-användare, ladda ner som CSV.
- **Synk** – förhandsgranska vad som skulle skapas/uppdateras från `medlemmar.xml`
  och genomför det med en knapp (kräver bekräftelse).
- **Debitering** – välj månad (och ev. pris per kWh), se förbrukning per lägenhet och
  ladda ner den ifyllda debiteringsfilen. Lägenhet kopplas via `medlemmar.xml`; kryssa i
  *Koppla även via LibreBooking* för att också använda LibreBooking. Om någon Zaptec-användare
  inte kan kopplas kan en ny medlemsförteckning (XML) laddas upp direkt i fliken.

Gränssnittet kontaktar aldrig LibreBooking automatiskt – bara när du klickar på
*Hämta från LibreBooking*, *Förhandsgranska* (Synk) eller har kryssat i rutan ovan.

Servern använder bara Pythons standardbibliotek (plus `openpyxl`) och lyssnar endast på
localhost, eftersom den loggar in med uppgifterna i `.env`. Använd `--host 0.0.0.0` bara
på ett betrott nät – gränssnittet har ingen egen inloggning.

## Skript

### `sync_users.py` – synka medlemmar till LibreBooking

Läser `medlemmar.xml` och skapar/uppdaterar användare i LibreBooking.

- En användare per unik e-postadress.
- Lägenhetsnummer = fjärde talet i objektsnumret (t.ex. `99-9105-1-28` → `28`) och
  sparas i användarattributet *Lägenhetsnummer*.
- Nya användare skapas som **inaktiva** och får inget mejl.
- Befintliga användare uppdateras om namn, telefon eller lägenhet skiljer sig; deras status ändras inte.
- Användare som finns i LibreBooking men inte i XML:en rapporteras men raderas inte.

```sh
python3 sync_users.py            # torrkörning, visar vad som skulle ändras
python3 sync_users.py --apply    # genomför ändringarna
```

Flaggor: `--xml <fil>`, `--no-update` (skapa bara nya), `--limit N` (för test).

### `list_users.py` – lista användare

Listar alla användare i LibreBooking (aktiva och inaktiva) med lägenhetsnummer.

```sh
python3 list_users.py              # tabell
python3 list_users.py --csv > users.csv
```

### `zaptec_billing.py` – debiteringsfil för laddning

Hämtar månadens laddsessioner från Zaptec, kopplar dem till lägenhet via användarens
e-post (LibreBooking först, `medlemmar.xml` som reserv) och fyller i `debiteringsmall.xlsx`.

```sh
python3 zaptec_billing.py                          # förra månaden
python3 zaptec_billing.py --month 2026-11
python3 zaptec_billing.py --price-ex-moms 2.50     # fyll även i pris per kWh
python3 zaptec_billing.py --no-librebooking        # koppla lägenhet bara via medlemmar.xml
```

Resultatet sparas som `debitering_laddning_ÅÅÅÅ-MM.xlsx`.

- IMD-typ `MV` (Motorvärmare/Laddstolpe), enhet kWh, Brfnr 9105.
- En rad per lägenhet. Mallen tillåter bara heltal i mätarställning, så raden blir
  *från 0 till månadens förbrukning avrundad till hela kWh*.
- Sessioner som inte kan kopplas till en lägenhet skrivs ut i terminalen och tas inte med i filen.
- Pris inkl moms räknas som exkl moms + 25 %.

## Personuppgifter

`.env`, `medlemmar.xml`, medlemsförteckningar och genererade debiteringsfiler är
undantagna i `.gitignore` och ska inte checkas in.

## Kubernetes

Manifest finns i `k8s/` (kustomize). Appen nås på <http://debitera.svetsaren.lan> via en Ingress.

Imagen byggs av GitHub Actions (`.github/workflows/image.yaml`) vid varje push till `main` och
publiceras som `ghcr.io/brfsvetsaren/debitering-parkering:latest`. Är paketet privat på GHCR
behöver klustret en image pull secret.

```sh
cp k8s/secret.env.example k8s/secret.env   # fyll i inloggningsuppgifterna (checkas inte in)
kubectl apply -k k8s/
```

- Namespace `debitering-parkering`, en replika (cache i minnet och en RWO-volym).
- Medlemsförteckningen sparas på en PersistentVolumeClaim (`/data`, styrs av `DATA_DIR`).
  Ladda upp den via webbgränssnittet efter första driftsättningen.
- Ingressen saknar `ingressClassName` och använder klustrets standardklass – sätt den i
  `k8s/ingress.yaml` om klustret inte har någon. Annoteringarna för större uppladdningar och
  långa synkar gäller ingress-nginx.
- `debitera.svetsaren.lan` måste peka på ingress-controllerns IP i er DNS (eller `/etc/hosts`).
- Gränssnittet har ingen egen inloggning: alla som når adressen kan se medlemsdata och köra synk.

Bygga lokalt: `podman build -t debitering-parkering .` (eller `docker build`).
