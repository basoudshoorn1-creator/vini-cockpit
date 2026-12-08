"""Verzonnen voorbeelddata, zodat je de cockpit kunt bekijken zonder koppelingen."""

from __future__ import annotations

import random
from datetime import date, timedelta

import pandas as pd

from .bronnen import KOLOMMEN
from .db import startdata

SMAKEN = {"VIN-S-001": "Spicy", "VIN-U-001": "Umami", "VIN-F-001": "Flower"}
WINKELS = [
    ("Demo Delicatessen Utrecht", 35), ("Demo Traiteur Leiden", 28), ("Demo Wijnhandel Haarlem", 50),
    ("Demo Boerderijwinkel Bilt", 40), ("Demo Kookwinkel Delft", 60), ("Demo Kaasboer Gouda", 30),
]
START = date(2026, 6, 1)


def demo_startdata() -> dict:
    d = startdata()
    for p in d["products"]:
        p["kostprijs"] = 2.5
    d["instellingen"] = [i for i in d["instellingen"] if i["sleutel"] != "startdatum_voorraad"] + [
        {"sleutel": "startdatum_voorraad", "waarde": START.isoformat()}
    ]
    batches, nr = [], 1
    for sku, naam in SMAKEN.items():
        batches.append({"id": nr, "code": f"START-{naam.upper()}", "sku": sku, "productiedatum": START.isoformat(),
                        "tht": None, "aantal": 100, "status": "vrijgegeven", "is_beginvoorraad": True,
                        "notitie": "Beginvoorraad (demo)"})
        nr += 1
    for i, (dag, sku, n, ph) in enumerate([
        (date(2026, 6, 20), "VIN-U-001", 200, 3.8), (date(2026, 7, 1), "VIN-F-001", 220, 3.7),
        (date(2026, 7, 10), "VIN-S-001", 200, 3.6), (date(2026, 9, 1), "VIN-U-001", 250, 3.8),
        (date(2026, 10, 1), "VIN-S-001", 250, 3.5), (date(2026, 10, 20), "VIN-F-001", 250, 3.7),
        (date(2026, 11, 20), "VIN-U-001", 120, 4.3),
    ]):
        status = "quarantaine" if ph > 4.0 else "vrijgegeven"
        batches.append({
            "id": nr, "code": f"B{i + 1:03d}", "sku": sku, "productiedatum": dag.isoformat(),
            "tht": (dag + timedelta(days=270)).isoformat(), "aantal": n, "ph": ph,
            "machine_gereinigd": True, "flessen_geinspecteerd": True, "afdichting_getest": True,
            "label_correct": True, "allergenen_vermeld": True, "uitvoerder": "Demo",
            "status": status, "is_beginvoorraad": False, "notitie": None,
        })
        nr += 1
    d["batches"] = batches
    d["voorraad_mutaties"] = [
        {"id": 1, "datum": "2026-09-02", "sku": "VIN-S-001", "batch_code": None, "aantal": -6,
         "reden": "proeffles", "notitie": "Proefronde Utrecht"},
        {"id": 2, "datum": "2026-10-18", "sku": "VIN-F-001", "batch_code": None, "aantal": -2,
         "reden": "breuk", "notitie": None},
    ]
    d["kanalen"].append({"contact_naam": "Demo Groothandel", "kanaal": "groothandel"})
    d["materialen"] = [
        {"id": 1, "naam": "Flessen 250 ml", "sku": None, "per_fles": 1, "voorraad": 600, "geteld_op": "2026-10-01",
         "levertijd_dagen": 12, "bestelgrootte": 1000},
        {"id": 2, "naam": "Doppen", "sku": None, "per_fles": 1, "voorraad": 450, "geteld_op": "2026-10-01",
         "levertijd_dagen": 12, "bestelgrootte": 1000},
        {"id": 3, "naam": "Sticker Spicy", "sku": "VIN-S-001", "per_fles": 1, "voorraad": 150, "geteld_op": "2026-10-01",
         "levertijd_dagen": 12, "bestelgrootte": 500},
        {"id": 4, "naam": "Dozen 3 flessen (webshop)", "sku": None, "per_fles": 1, "voorraad": 60, "geteld_op": "2026-10-01",
         "levertijd_dagen": 12, "bestelgrootte": 100, "verbruik": "webshop_3"},
        {"id": 5, "naam": "Dozen retailers (12 flessen)", "sku": None, "per_fles": 1, "voorraad": 40, "geteld_op": "2026-10-01",
         "levertijd_dagen": 12, "bestelgrootte": 50, "verbruik": "retailer_12"},
        {"id": 6, "naam": "Tape (rollen)", "sku": None, "per_fles": 0.02, "voorraad": 4, "geteld_op": "2026-10-01",
         "levertijd_dagen": 12, "bestelgrootte": 6, "verbruik": "pakket"},
        {"id": 7, "naam": "Kerstdoosjes", "sku": None, "per_fles": 1, "voorraad": 40, "geteld_op": "2026-10-01",
         "levertijd_dagen": 12, "bestelgrootte": 50, "verbruik": "handmatig"},
    ]
    return d


def demo_verkopen(vandaag: date | None = None) -> pd.DataFrame:
    vandaag = vandaag or date.today()
    rnd = random.Random(42)
    rijen = []
    # webshop: een paar orders per week, groeiend
    dag, nr = date(2026, 3, 1), 1000
    while dag <= vandaag:
        for _ in range(rnd.choice([0, 1, 1, 2, 3])):
            nr += 1
            kid = f"k-demo{min(rnd.randint(1, 90), rnd.randint(1, 90))}"
            for sku in rnd.sample(list(SMAKEN), rnd.choice([1, 1, 2, 3])):
                n = rnd.choice([1, 1, 2])
                rijen.append([dag, "webshop", "Webshopklant", f"#{nr}", f"Vini {SMAKEN[sku]} 250ml", sku,
                              n, n * 8.95 / 1.09, n * 8.95, kid])
        dag += timedelta(days=rnd.choice([1, 2, 3]))
    # retailers: om de zoveel weken een factuur
    fact = 1
    for winkel, ritme in WINKELS + [("Demo Groothandel", 45)]:
        dag = date(2026, 3, 1) + timedelta(days=rnd.randint(0, 60))
        prijs = 4.10 if "Groothandel" in winkel else 5.25
        einde = vandaag - timedelta(days=110 if winkel.endswith("Delft") else 0)  # Delft: tijd voor herbestelling
        while dag <= einde:
            fact += 1
            for sku in SMAKEN:
                n = rnd.choice([6, 6, 12]) * (4 if "Groothandel" in winkel else 1)
                rijen.append([dag, "factuur", winkel, f"2026-{fact:04d}", f"Vini {SMAKEN[sku]} 250ml", "",
                              n, n * prijs, n * prijs * 1.09, winkel])
            rijen.append([dag, "factuur", winkel, f"2026-{fact:04d}", "Verzendkosten", "", 1, 9.5, 9.5 * 1.21, winkel])
            dag += timedelta(days=int(ritme * rnd.uniform(0.8, 1.3)))
    return pd.DataFrame(rijen, columns=KOLOMMEN)
