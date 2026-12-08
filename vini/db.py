"""Opslag: Supabase (via REST) of, zonder sleutel, een lokaal JSON-bestand.

Beide backends hebben dezelfde methodes: lees, voeg_toe, wijzig, verwijder.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import requests

TABELLEN = ["products", "batches", "voorraad_mutaties", "kanalen", "instellingen", "webshop_regels", "afwerking", "kosten", "materialen"]
SLEUTELS = {
    "products": "sku",
    "batches": "id",
    "voorraad_mutaties": "id",
    "kanalen": "contact_naam",
    "instellingen": "sleutel",
    "webshop_regels": "regel_id",
    "afwerking": "id",
    "kosten": "id",
    "materialen": "id",
}


def _json(o):
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    if hasattr(o, "item"):  # numpy-getallen
        return o.item()
    raise TypeError(type(o))


class SupabaseDB:
    naam = "Supabase"

    def __init__(self, url: str, sleutel: str):
        self.basis = url.rstrip("/") + "/rest/v1"
        self.opslag = url.rstrip("/") + "/storage/v1"
        self.headers = {"apikey": sleutel, "Content-Type": "application/json"}
        if not sleutel.startswith("sb_"):  # oude JWT-sleutels willen ook Bearer
            self.headers["Authorization"] = f"Bearer {sleutel}"

    def _check(self, r: requests.Response):
        if r.status_code >= 300:
            raise RuntimeError(f"Supabase {r.status_code}: {r.text[:300]}")
        return r

    def lees(self, tabel: str) -> list[dict]:
        rijen, start, stap = [], 0, 1000
        while True:
            h = {**self.headers, "Range": f"{start}-{start + stap - 1}"}
            r = requests.get(f"{self.basis}/{tabel}", headers=h, params={"select": "*"}, timeout=30)
            deel = self._check(r).json()
            rijen.extend(deel)
            if len(deel) < stap:
                return rijen
            start += stap

    def upsert_veel(self, tabel: str, rijen: list[dict]):
        h = {**self.headers, "Prefer": "resolution=merge-duplicates"}
        for i in range(0, len(rijen), 500):
            r = requests.post(f"{self.basis}/{tabel}", headers=h,
                              data=json.dumps(rijen[i:i + 500], default=_json), timeout=60)
            self._check(r)

    def voeg_toe(self, tabel: str, rij: dict) -> dict:
        h = {**self.headers, "Prefer": "return=representation"}
        r = requests.post(f"{self.basis}/{tabel}", headers=h, data=json.dumps(rij, default=_json), timeout=20)
        return self._check(r).json()[0]

    def wijzig(self, tabel: str, sleutel, velden: dict):
        k = SLEUTELS[tabel]
        r = requests.patch(
            f"{self.basis}/{tabel}", headers=self.headers, params={k: f"eq.{sleutel}"},
            data=json.dumps(velden, default=_json), timeout=20,
        )
        self._check(r)

    def upsert(self, tabel: str, rij: dict):
        h = {**self.headers, "Prefer": "resolution=merge-duplicates"}
        r = requests.post(f"{self.basis}/{tabel}", headers=h, data=json.dumps(rij, default=_json), timeout=20)
        self._check(r)

    def verwijder(self, tabel: str, sleutel):
        k = SLEUTELS[tabel]
        r = requests.delete(f"{self.basis}/{tabel}", headers=self.headers, params={k: f"eq.{sleutel}"}, timeout=20)
        self._check(r)

    # Foto's (pH-bewijs) in de privé-bucket 'batch-fotos'
    def bewaar_foto(self, pad: str, inhoud: bytes, soort: str = "image/jpeg"):
        h = {k: v for k, v in self.headers.items() if k != "Content-Type"}
        h.update({"Content-Type": soort, "x-upsert": "false"})
        if "Authorization" not in h:
            h["Authorization"] = f"Bearer {h['apikey']}"
        r = requests.post(f"{self.opslag}/object/batch-fotos/{pad}", headers=h, data=inhoud, timeout=60)
        self._check(r)

    def lees_foto(self, pad: str) -> bytes | None:
        h = {k: v for k, v in self.headers.items() if k != "Content-Type"}
        if "Authorization" not in h:
            h["Authorization"] = f"Bearer {h['apikey']}"
        r = requests.get(f"{self.opslag}/object/batch-fotos/{pad}", headers=h, timeout=60)
        return r.content if r.status_code == 200 else None


class LokaleDB:
    """Voor demo en testen zonder Supabase-sleutel."""

    naam = "lokaal bestand (demo)"

    def __init__(self, pad: Path, startdata: dict):
        self.pad = pad
        if not pad.exists():
            pad.parent.mkdir(parents=True, exist_ok=True)
            pad.write_text(json.dumps(startdata, default=_json, indent=1))

    def _laad(self) -> dict:
        return json.loads(self.pad.read_text())

    def _bewaar(self, data: dict):
        self.pad.write_text(json.dumps(data, default=_json, indent=1))

    def lees(self, tabel):
        return self._laad().get(tabel, [])

    def voeg_toe(self, tabel, rij):
        data = self._laad()
        rijen = data.setdefault(tabel, [])
        rij = json.loads(json.dumps(rij, default=_json))
        if SLEUTELS[tabel] == "id":
            rij["id"] = max([r["id"] for r in rijen], default=0) + 1
        rijen.append(rij)
        self._bewaar(data)
        return rij

    def wijzig(self, tabel, sleutel, velden):
        data = self._laad()
        k = SLEUTELS[tabel]
        for r in data.get(tabel, []):
            if str(r[k]) == str(sleutel):
                r.update(json.loads(json.dumps(velden, default=_json)))
        self._bewaar(data)

    def upsert(self, tabel, rij):
        k = SLEUTELS[tabel]
        if any(str(r[k]) == str(rij[k]) for r in self.lees(tabel)):
            self.wijzig(tabel, rij[k], rij)
        else:
            self.voeg_toe(tabel, rij)

    def upsert_veel(self, tabel, rijen):
        data = self._laad()
        k = SLEUTELS[tabel]
        bestaand = {str(r[k]): r for r in data.get(tabel, [])}
        for rij in json.loads(json.dumps(rijen, default=_json)):
            bestaand[str(rij[k])] = rij
        data[tabel] = list(bestaand.values())
        self._bewaar(data)

    def bewaar_foto(self, pad, inhoud, soort="image/jpeg"):
        doel = self.pad.parent / "fotos" / pad
        doel.parent.mkdir(parents=True, exist_ok=True)
        doel.write_bytes(inhoud)

    def lees_foto(self, pad):
        doel = self.pad.parent / "fotos" / pad
        return doel.read_bytes() if doel.exists() else None

    def verwijder(self, tabel, sleutel):
        data = self._laad()
        k = SLEUTELS[tabel]
        data[tabel] = [r for r in data.get(tabel, []) if str(r[k]) != str(sleutel)]
        self._bewaar(data)


def startdata() -> dict:
    """Lege begintoestand voor de lokale opslag (echte waarden staan in Supabase)."""
    return {
        "products": [
            {"sku": "VIN-S-001", "naam": "Spicy", "kostprijs": 0.0, "zoekwoorden": ["spicy", "jalapeno", "jalapeño"], "kleur": "#C4161C", "actief": True},
            {"sku": "VIN-U-001", "naam": "Umami", "kostprijs": 0.0, "zoekwoorden": ["umami", "shiitake"], "kleur": "#6B3A08", "actief": True},
            {"sku": "VIN-F-001", "naam": "Flower", "kostprijs": 0.0, "zoekwoorden": ["flower", "floral", "vlier", "elderflower"], "kleur": "#5B0A63", "actief": True},
        ],
        "batches": [
            {"id": i + 1, "code": c, "sku": s, "productiedatum": date.today().isoformat(), "tht": None, "aantal": n,
             "status": "vrijgegeven", "is_beginvoorraad": True, "notitie": "Beginvoorraad bij start cockpit"}
            for i, (c, s, n) in enumerate([
                ("START-SPICY", "VIN-S-001", 0), ("START-UMAMI", "VIN-U-001", 0), ("START-FLOWER", "VIN-F-001", 0),
            ])
        ],
        "voorraad_mutaties": [],
        "afwerking": [],
        "materialen": [],
        "kosten": [],
        "kanalen": [],
        "instellingen": [
            {"sleutel": "startdatum_voorraad", "waarde": date.today().isoformat()},
            {"sleutel": "shopify_fee_pct", "waarde": 1.9},
            {"sleutel": "shopify_fee_vast", "waarde": 0.25},
            {"sleutel": "verzendkosten_webshop", "waarde": 0},
            {"sleutel": "ph_max", "waarde": 4.0},
        ],
    }
