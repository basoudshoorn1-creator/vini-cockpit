"""Rekenwerk: smaak herkennen, kanaal bepalen, batches toewijzen (FIFO),
voorraad, verkoopsnelheid, herbestel-signalen en marges."""

from __future__ import annotations

import re
from datetime import date, timedelta

import pandas as pd

KANALEN = ["webshop", "retailer", "groothandel", "overig"]


# ---------------------------------------------------------------------------
# Verrijken van verkoopregels
# ---------------------------------------------------------------------------


def splits_bundels(df: pd.DataFrame, bundels: dict) -> pd.DataFrame:
    """Vervangt een bundelregel ('Big poppa pack of three') door één regel per smaak.

    bundels: {"zoekwoord": {"VIN-S-001": 1, ...}}. Omzet wordt naar aantal flessen verdeeld.
    """
    if not bundels or df.empty:
        return df
    uit = []
    for rij in df.to_dict("records"):
        tekst = str(rij["omschrijving"]).lower()
        inhoud = next((v for k, v in bundels.items() if k.lower() in tekst), None)
        if not inhoud:
            uit.append(rij)
            continue
        totaal = sum(inhoud.values())
        for sku, n in inhoud.items():
            deel = n / totaal
            uit.append({**rij, "sku_veld": sku, "omschrijving": f"{rij['omschrijving']} ({sku})",
                        "aantal": float(rij["aantal"]) * n, "omzet_excl": float(rij["omzet_excl"]) * deel,
                        "omzet_incl": float(rij["omzet_incl"]) * deel})
    return pd.DataFrame(uit, columns=df.columns)


def verrijk(verkopen: pd.DataFrame, producten: pd.DataFrame, kanalen: pd.DataFrame,
            batchcodes: list[str], bundels: dict | None = None) -> pd.DataFrame:
    df = verkopen.copy()
    df["aantal"] = pd.to_numeric(df["aantal"], errors="coerce").fillna(0)
    df = splits_bundels(df, bundels or {})
    df["datum"] = pd.to_datetime(df["datum"], errors="coerce").dt.date
    df = df.dropna(subset=["datum"])

    def sku_voor(rij) -> str | None:
        veld = str(rij["sku_veld"]).strip().upper()
        if veld and veld in set(producten["sku"]):
            return veld
        tekst = str(rij["omschrijving"]).lower()
        treffers = [p.sku for p in producten.itertuples() if any(w in tekst for w in p.zoekwoorden)]
        return treffers[0] if len(treffers) == 1 else None  # 0 of meerdere smaken: geen fles-regel

    df["sku"] = df.apply(sku_voor, axis=1)

    kaart = {str(k).strip().lower(): v for k, v in zip(kanalen["contact_naam"], kanalen["kanaal"])}

    def kanaal_voor(rij) -> str:
        if rij["bron"] == "webshop":
            return "webshop"
        naam = str(rij["klant"]).strip().lower()
        if naam in kaart:
            return kaart[naam]
        for k, v in kaart.items():  # "Groothandel B.V." matcht "groothandel"
            if k and k in naam:
                return v
        return "retailer"

    df["kanaal"] = df.apply(kanaal_voor, axis=1)

    patronen = [(c, re.compile(rf"(?<![\w-]){re.escape(c)}(?![\w-])", re.I)) for c in batchcodes]

    def batch_voor(tekst: str) -> str | None:
        for code, p in patronen:
            if p.search(str(tekst)):
                return code
        return None

    df["batch_hint"] = df["omschrijving"].map(batch_voor)
    return df


# ---------------------------------------------------------------------------
# Batches en voorraad
# ---------------------------------------------------------------------------


def verdeel_batches(flessen: pd.DataFrame, batches: pd.DataFrame, mutaties: pd.DataFrame,
                    startdatum: date) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Wijst alle uitgaande flessen sinds startdatum toe aan batches.

    Staat er een batchcode in de factuurregel, dan gaat het uit die batch;
    anders uit de oudste vrijgegeven batch van die smaak (FIFO).
    Geeft (batches met kolom 'resterend', toewijzingen per klant/batch) terug.
    """
    b = batches.copy()
    b["productiedatum"] = pd.to_datetime(b["productiedatum"]).dt.date
    b["resterend"] = b["aantal"].astype(float)
    b.loc[b["status"] != "vrijgegeven", "resterend"] = 0.0
    # Productie van vóór de startdatum zit al in de beginvoorraad (telling)
    b.loc[(~b["is_beginvoorraad"].astype(bool)) & (b["productiedatum"] < startdatum), "resterend"] = 0.0
    b["_tht"] = pd.to_datetime(b["tht"], errors="coerce")
    # Beginvoorraad eerst, dan oudste productie; bij gelijke datum de kortste THT eerst
    b = b.sort_values(["sku", "is_beginvoorraad", "productiedatum", "_tht", "id"],
                      ascending=[True, False, True, True, True], na_position="last").drop(columns="_tht")

    uit = flessen[(flessen["datum"] >= startdatum) & flessen["sku"].notna()][
        ["datum", "sku", "aantal", "klant", "kanaal", "order_id", "batch_hint"]
    ].copy()
    if not mutaties.empty:
        m = mutaties.copy()
        m["datum"] = pd.to_datetime(m["datum"]).dt.date
        m = m[m["datum"] >= startdatum]
        uit = pd.concat([uit, pd.DataFrame({
            "datum": m["datum"], "sku": m["sku"], "aantal": -m["aantal"].astype(float),
            "klant": m["reden"].str.capitalize() + m["notitie"].fillna("").map(lambda n: f" ({n})" if n else ""),
            "kanaal": "eigen mutatie", "order_id": "", "batch_hint": m["batch_code"],
        })], ignore_index=True)
    uit = uit.sort_values("datum", kind="stable")

    toewijzingen = []
    for rij in uit.itertuples():
        te_doen = float(rij.aantal)
        if te_doen < 0:  # positieve correctie: terug in opgegeven of nieuwste batch
            doel = b.index[b["code"] == rij.batch_hint] if rij.batch_hint else b.index[b["sku"] == rij.sku][-1:]
            if len(doel):
                b.loc[doel[0], "resterend"] -= te_doen
            continue
        if rij.batch_hint and rij.batch_hint in set(b["code"]):
            i = b.index[b["code"] == rij.batch_hint][0]
            b.loc[i, "resterend"] -= te_doen
            toewijzingen.append((rij, rij.batch_hint, te_doen, "factuur"))
            continue
        kandidaten = b[(b["sku"] == rij.sku) & (b["resterend"] > 0) & (b["productiedatum"] <= rij.datum)]
        for i in kandidaten.index:
            if te_doen <= 0:
                break
            neem = min(te_doen, b.loc[i, "resterend"])
            b.loc[i, "resterend"] -= neem
            te_doen -= neem
            toewijzingen.append((rij, b.loc[i, "code"], neem, "FIFO"))
        if te_doen > 0:
            toewijzingen.append((rij, "ONBEKEND", te_doen, "geen voorraad"))

    tw = pd.DataFrame([
        {"datum": r.datum, "sku": r.sku, "klant": r.klant, "kanaal": r.kanaal, "order_id": r.order_id,
         "batch": code, "aantal": n, "methode": methode}
        for r, code, n, methode in toewijzingen
    ], columns=["datum", "sku", "klant", "kanaal", "order_id", "batch", "aantal", "methode"])
    return b, tw


def voorraad_per_sku(b: pd.DataFrame) -> pd.Series:
    return b.groupby("sku")["resterend"].sum()


def verkoopsnelheid(flessen: pd.DataFrame, weken: int = 8, vandaag: date | None = None) -> pd.Series:
    """Gemiddeld aantal flessen per week per smaak over de laatste N weken."""
    vandaag = vandaag or date.today()
    vanaf = vandaag - timedelta(weeks=weken)
    recent = flessen[(flessen["datum"] >= vanaf) & flessen["sku"].notna()]
    return recent.groupby("sku")["aantal"].sum() / weken


# ---------------------------------------------------------------------------
# Retailers
# ---------------------------------------------------------------------------


def retailer_overzicht(flessen: pd.DataFrame, vandaag: date | None = None) -> pd.DataFrame:
    vandaag = vandaag or date.today()
    b2b = flessen[flessen["kanaal"].isin(["retailer", "groothandel"])]
    if b2b.empty:
        return pd.DataFrame()
    rijen = []
    for klant, g in b2b.groupby("klant"):
        orders = g.groupby("order_id").agg(datum=("datum", "min")).sort_values("datum")
        data = list(orders["datum"])
        intervallen = [(b - a).days for a, b in zip(data, data[1:]) if (b - a).days > 0]
        ritme = float(pd.Series(intervallen).median()) if intervallen else None
        sinds = (vandaag - data[-1]).days
        if ritme:
            signaal = "🔔 Herbestelling verwacht" if sinds > ritme * 1.2 else "✅ Op schema"
        else:
            signaal = "👋 Nog geen 2e bestelling" if sinds > 45 else "🆕 Nieuw"
        per_smaak = g[g["sku"].notna()].groupby("sku")["aantal"].sum()
        rijen.append({
            "klant": klant, "kanaal": g["kanaal"].iloc[0], "bestellingen": len(data),
            "flessen": g.loc[g["sku"].notna(), "aantal"].sum(), "omzet": g["omzet_excl"].sum(),
            "eerste": data[0], "laatste": data[-1], "dagen_sinds": sinds,
            "ritme_dagen": round(ritme) if ritme else None, "signaal": signaal,
            **{f"_{k}": v for k, v in per_smaak.items()},
        })
    return pd.DataFrame(rijen)


# ---------------------------------------------------------------------------
# Marges
# ---------------------------------------------------------------------------


def marges(regels: pd.DataFrame, producten: pd.DataFrame, inst: dict) -> pd.DataFrame:
    """Marge per kanaal. Omzet en kosten excl. btw."""
    kost = dict(zip(producten["sku"], producten["kostprijs"].astype(float)))
    fl = regels[regels["sku"].notna()].copy()
    fl["kostprijs"] = fl["sku"].map(kost) * fl["aantal"]

    uit = []
    for kanaal, g in fl.groupby("kanaal"):
        flessen = g["aantal"].sum()
        omzet = g["omzet_excl"].sum()
        kosten = g["kostprijs"].sum()
        fees = 0.0
        if kanaal == "webshop":
            web = regels[regels["kanaal"] == "webshop"]
            orders = web.groupby("order_id")["omzet_incl"].sum()
            orders = orders[orders > 0]  # weggegeven orders hebben geen betaalkosten
            fees = float(orders.sum() * inst.get("shopify_fee_pct", 0) / 100 + len(orders) * inst.get("shopify_fee_vast", 0))
            # Pakketkosten min wat de klant aan verzending betaalde. Afhaalorders kosten niets.
            verzend = web[web["omschrijving"] == "Verzending"]
            if not verzend.empty:
                fees += len(verzend) * float(inst.get("verzendkosten_webshop", 0)) - float(verzend["omzet_excl"].sum())
            else:  # oude data zonder verzendregels: elke order is een pakket
                fees += web["order_id"].nunique() * float(inst.get("verzendkosten_webshop", 0))
        marge = omzet - kosten - fees
        uit.append({
            "kanaal": kanaal, "flessen": flessen, "omzet": omzet, "kostprijs": kosten, "fees_verzending": fees,
            "marge": marge, "marge_pct": marge / omzet * 100 if omzet else 0,
            "prijs_per_fles": omzet / flessen if flessen else 0, "marge_per_fles": marge / flessen if flessen else 0,
        })
    return pd.DataFrame(uit)


# ---------------------------------------------------------------------------
# Kosten (inkoopfacturen)
# ---------------------------------------------------------------------------

# Kosten die direct in een fles gaan; de rest is overhead.
CATEGORIEEN_PRODUCT = ["Ingrediënten", "Flessen", "Doppen & sluitzegels", "Etiketten & stickers", "Dozen & verpakking"]
CATEGORIEEN_OVERIG = ["Verzending", "Marketing & sampling", "Software & abonnementen", "Overig"]
CATEGORIEEN = CATEGORIEEN_PRODUCT + CATEGORIEEN_OVERIG


def kostprijs_uit_inkoop(kosten: pd.DataFrame, batches: pd.DataFrame, flessen: pd.DataFrame,
                         vanaf: date, tot: date) -> dict:
    """Inkoop per fles in een periode: productkosten gedeeld door geproduceerde (of anders verkochte) flessen."""
    k = kosten[(kosten["datum"] >= vanaf) & (kosten["datum"] <= tot)]
    product = float(k.loc[k["categorie"].isin(CATEGORIEEN_PRODUCT), "bedrag_excl"].sum())
    overig = float(k.loc[~k["categorie"].isin(CATEGORIEEN_PRODUCT), "bedrag_excl"].sum())
    b = batches.copy()
    b["productiedatum"] = pd.to_datetime(b["productiedatum"]).dt.date
    geproduceerd = float(b[(~b["is_beginvoorraad"].astype(bool)) & (b["productiedatum"] >= vanaf)
                           & (b["productiedatum"] <= tot)]["aantal"].sum())
    verkocht = float(flessen[(flessen["datum"] >= vanaf) & (flessen["datum"] <= tot)
                             & flessen["sku"].notna()]["aantal"].sum())
    return {
        "product": product, "overig": overig, "geproduceerd": geproduceerd, "verkocht": verkocht,
        "per_geproduceerde_fles": product / geproduceerd if geproduceerd else None,
        "per_verkochte_fles": product / verkocht if verkocht else None,
    }


# ---------------------------------------------------------------------------
# Batchnummers (Romeins: I, II, III, …)
# ---------------------------------------------------------------------------

_ROMEINS = [(10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")]


def romeins(n: int) -> str:
    uit = ""
    for waarde, teken in _ROMEINS:
        while n >= waarde:
            uit, n = uit + teken, n - waarde
    return uit


def uit_romeins(tekst: str) -> int | None:
    t = str(tekst).strip().upper()
    for n in range(1, 40):
        if romeins(n) == t:
            return n
    return None


def batchcode(smaak: str, nummer: str) -> str:
    """'III' + Umami -> 'Umami III'. Codes moeten uniek zijn over alle smaken heen."""
    nummer = str(nummer).strip()
    return f"{smaak} {nummer.upper()}" if uit_romeins(nummer) else nummer


def hoogste_batchnummer(codes) -> int:
    return max([uit_romeins(str(c).split()[-1]) or 0 for c in codes if str(c).strip()], default=0)
