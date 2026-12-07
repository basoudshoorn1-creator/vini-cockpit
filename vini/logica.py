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
    b["_nr"] = b["code"].map(lambda c: uit_romeins(str(c).split()[-1]) if str(c).strip() else None)
    # Beginvoorraad eerst, dan oudste productie; bij gelijke datum de kortste THT, dan het laagste batchnummer
    b = b.sort_values(["sku", "is_beginvoorraad", "productiedatum", "_tht", "_nr", "id"],
                      ascending=[True, False, True, True, True, True], na_position="last").drop(columns=["_tht", "_nr"])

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


# ---------------------------------------------------------------------------
# Terugkerende webshopklanten
# ---------------------------------------------------------------------------


def webshop_klanten(regels: pd.DataFrame, vandaag: date | None = None) -> dict:
    """Herhaalaankopen op basis van de versleutelde klantcode. Lege dict als er geen codes zijn."""
    vandaag = vandaag or date.today()
    web = regels[(regels["kanaal"] == "webshop") & (regels.get("klant_id", "").astype(str) != "")]
    if web.empty:
        return {}
    orders = web.groupby(["klant_id", "order_id"], as_index=False).agg(
        datum=("datum", "min"), omzet=("omzet_excl", "sum"),
        pack=("omschrijving", lambda s: s.str.lower().str.contains("pack").any()))
    orders = orders.sort_values("datum")
    orders["nr"] = orders.groupby("klant_id").cumcount() + 1
    per = orders.groupby("klant_id").agg(eerste=("datum", "min"), orders=("order_id", "nunique"),
                                         omzet=("omzet", "sum"))
    eerste = orders[orders["nr"] == 1].set_index("klant_id")
    tweede = orders[orders["nr"] == 2].set_index("klant_id")
    dagen_tot_2e = (pd.to_datetime(tweede["datum"]) - pd.to_datetime(eerste.loc[tweede.index, "datum"])).dt.days
    per["eerste_pack"] = eerste["pack"]
    # Cohort: per maand van eerste bestelling, % dat binnen 90 dagen terugkwam (alleen cohorten van >90 dagen oud)
    per["maand"] = pd.to_datetime(per["eerste"]).dt.to_period("M").dt.to_timestamp()
    per["terug_90"] = per.index.map(lambda k: k in dagen_tot_2e.index and dagen_tot_2e[k] <= 90)
    oud = per[per["eerste"] <= vandaag - timedelta(days=90)]
    cohort = oud.groupby("maand").agg(nieuwe_klanten=("orders", "size"), terug_binnen_90=("terug_90", "mean"))
    pack = per.groupby("eerste_pack")["orders"].apply(lambda o: (o >= 2).mean()).to_dict()
    return {
        "klanten": len(per), "terugkerend": int((per["orders"] >= 2).sum()),
        "pct_terugkerend": float((per["orders"] >= 2).mean() * 100),
        "pct_orders_herhaal": float((orders["nr"] >= 2).mean() * 100),
        "omzet_herhaal_pct": float(orders.loc[orders["nr"] >= 2, "omzet"].sum() / orders["omzet"].sum() * 100)
        if orders["omzet"].sum() else 0.0,
        "dagen_tot_2e": float(dagen_tot_2e.median()) if len(dagen_tot_2e) else None,
        "orders_per_klant": float(per["orders"].mean()),
        "cohort": cohort.reset_index(),
        "verdeling": per["orders"].clip(upper=5).value_counts().sort_index(),
        "pack_terug": pack,
        "nieuw_per_maand": per.groupby("maand").size(),
        "orders": orders,
    }


# ---------------------------------------------------------------------------
# Retailer-gezondheid en proefflessen
# ---------------------------------------------------------------------------


def retailer_gezondheid(flessen: pd.DataFrame, producten: pd.DataFrame, vandaag: date | None = None) -> pd.DataFrame:
    """Per winkel: doorverkoop (flessen/week), trend, verwachte volgende bestelling en een smaaktip."""
    vandaag = vandaag or date.today()
    b2b = flessen[flessen["kanaal"].isin(["retailer", "groothandel"])]
    if b2b.empty:
        return pd.DataFrame()
    mix_alle = b2b.groupby("sku")["aantal"].sum() / b2b["aantal"].sum()
    naam = dict(zip(producten["sku"], producten["naam"]))
    rijen = []
    for klant, g in b2b.groupby("klant"):
        orders = g.groupby("order_id").agg(datum=("datum", "min"), flessen=("aantal", "sum")).sort_values("datum")
        data = list(orders["datum"])
        # Doorverkoop: flessen van een order gedeeld door de tijd tot de volgende order
        fl, dt = list(orders["flessen"]), [(b - a).days for a, b in zip(data, data[1:])]
        snelheden = [f / d * 7 for f, d in zip(fl, dt) if d > 0]
        rotatie = sum(fl[:-1]) / (data[-1] - data[0]).days * 7 if len(data) > 1 and data[-1] > data[0] \
            else fl[0] / max((vandaag - data[0]).days / 7, 4)
        if len(snelheden) >= 3:
            nu, eerder = sum(snelheden[-2:]) / 2, sum(snelheden[:-2]) / len(snelheden[:-2])
            verschil = (nu - eerder) / eerder * 100
            trend = "📈 groeit" if verschil > 15 else "📉 krimpt" if verschil < -15 else "➡️ stabiel"
        else:
            verschil, trend = None, "🆕 te kort"
        intervallen = [(b - a).days for a, b in zip(data, data[1:]) if (b - a).days > 0]
        ritme = float(pd.Series(intervallen).median()) if intervallen else None
        verwacht = data[-1] + timedelta(days=round(ritme)) if ritme else None
        # Smaaktip: smaak die hier duidelijk minder loopt dan gemiddeld (of nooit besteld)
        mix = g.groupby("sku")["aantal"].sum() / g["aantal"].sum()
        tekort = {s: mix_alle[s] - mix.get(s, 0) for s in mix_alle.index}
        sku_tip, gat = max(tekort.items(), key=lambda kv: kv[1])
        if mix.get(sku_tip, 0) == 0:
            tip = f"Nog nooit {naam.get(sku_tip, sku_tip)} besteld: probeer een proeffles"
        elif gat > 0.12:
            tip = f"{naam.get(sku_tip, sku_tip)} loopt hier minder dan gemiddeld"
        else:
            tip = ""
        rijen.append({
            "klant": klant, "kanaal": g["kanaal"].iloc[0], "rotatie_week": rotatie, "trend": trend,
            "trend_pct": verschil, "laatste": data[-1], "verwacht": verwacht,
            "dagen_tot_verwacht": (verwacht - vandaag).days if verwacht else None,
            "gem_order": float(orders["flessen"].mean()), "orders": len(data), "tip": tip,
        })
    return pd.DataFrame(rijen)


def _naam_match(a: str, b: str) -> bool:
    a, b = str(a).strip().lower(), str(b).strip().lower()
    return bool(a and b) and (a in b or b in a)


def proefflessen_conversie(mutaties: pd.DataFrame, regels: pd.DataFrame, kostprijs: float) -> pd.DataFrame:
    """Per winkel die proefflessen kreeg: is het een klant geworden, hoe snel en wat leverde het op?"""
    if mutaties.empty or "relatie" not in mutaties:
        return pd.DataFrame()
    m = mutaties[(mutaties["reden"] == "proeffles") & mutaties["relatie"].fillna("").astype(str).str.strip().ne("")].copy()
    if m.empty:
        return pd.DataFrame()
    m["datum"] = pd.to_datetime(m["datum"]).dt.date
    b2b = regels[regels["kanaal"].isin(["retailer", "groothandel"])]
    klanten = b2b["klant"].unique()
    rijen = []
    for relatie, g in m.groupby(m["relatie"].str.strip()):
        sample = g["datum"].min()
        flessen = float(g["aantal"].abs().sum())
        match = [k for k in klanten if _naam_match(relatie, k)]
        na = b2b[b2b["klant"].isin(match) & (b2b["datum"] >= sample)]
        eerder = b2b[b2b["klant"].isin(match) & (b2b["datum"] < sample)]
        eerste = na["datum"].min() if not na.empty else None
        rijen.append({
            "relatie": relatie, "sample_datum": sample, "proefflessen": flessen, "kosten": flessen * kostprijs,
            "status": "🔁 bestaande klant" if not eerder.empty else ("✅ klant geworden" if eerste else "⏳ nog niet"),
            "eerste_order": eerste, "dagen_tot_order": (eerste - sample).days if eerste else None,
            "omzet_sindsdien": float(na["omzet_excl"].sum()), "klantnaam": ", ".join(match),
        })
    return pd.DataFrame(rijen).sort_values("sample_datum", ascending=False)


# ---------------------------------------------------------------------------
# Productieplanning
# ---------------------------------------------------------------------------


def productieplanning(voorraad: pd.Series, snelheid: pd.Series, producten: pd.DataFrame, batches: pd.DataFrame,
                      inst: dict, vandaag: date | None = None) -> pd.DataFrame:
    """Per smaak: wanneer is het op, wanneer moet je produceren en hoe groot mag de batch zijn (THT)."""
    vandaag = vandaag or date.today()
    buffer = float(inst.get("planning_buffer_weken", 2))
    doorloop = float(inst.get("planning_doorlooptijd_dagen", 7))
    dekking = float(inst.get("planning_dekking_weken", 12))
    b = batches.copy()
    b["houdbaar"] = (pd.to_datetime(b["tht"], errors="coerce") - pd.to_datetime(b["productiedatum"])).dt.days
    houdbaar_std = float(b.loc[~b["is_beginvoorraad"].astype(bool), "houdbaar"].median()) \
        if b.loc[~b["is_beginvoorraad"].astype(bool), "houdbaar"].notna().any() else 270.0
    rijen = []
    for p in producten.itertuples():
        v = float(voorraad.get(p.sku, 0))
        s = float(snelheid.get(p.sku, 0))
        if s <= 0:
            rijen.append({"sku": p.sku, "smaak": p.naam, "voorraad": v, "per_week": 0.0, "weken_voorraad": None,
                          "op_datum": None, "produceren_voor": None, "advies_batch": None, "max_batch_tht": None,
                          "status": "— geen verkopen in de laatste 8 weken"})
            continue
        weken = v / s
        op = vandaag + timedelta(weeks=weken)
        produceren = op - timedelta(weeks=buffer) - timedelta(days=doorloop)
        advies = s * dekking
        # Niet meer maken dan je ruim vóór de THT verkoopt (verkopen tot 60 dagen vóór THT)
        max_tht = s * max((houdbaar_std - 60) / 7 - weken, 0)
        dagen = (produceren - vandaag).days
        status = "🔴 nu produceren" if dagen <= 0 else "🟠 binnen 2 weken" if dagen <= 14 else "🟢 op schema"
        rijen.append({"sku": p.sku, "smaak": p.naam, "voorraad": v, "per_week": s, "weken_voorraad": weken,
                      "op_datum": op, "produceren_voor": produceren, "advies_batch": min(advies, max_tht) if max_tht else advies,
                      "max_batch_tht": max_tht, "status": status})
    return pd.DataFrame(rijen)


def voorraad_prognose(voorraad: pd.Series, snelheid: pd.Series, producten: pd.DataFrame, weken: int = 16,
                      vandaag: date | None = None) -> pd.DataFrame:
    vandaag = vandaag or date.today()
    rijen = []
    for p in producten.itertuples():
        v, s = float(voorraad.get(p.sku, 0)), float(snelheid.get(p.sku, 0))
        for w in range(weken + 1):
            rijen.append({"week": vandaag + timedelta(weeks=w), "smaak": p.naam, "flessen": max(v - s * w, 0)})
    return pd.DataFrame(rijen)


# ---------------------------------------------------------------------------
# Kostprijs per batch
# ---------------------------------------------------------------------------


def kosten_per_batch(kosten: pd.DataFrame, batches: pd.DataFrame) -> pd.DataFrame:
    """Kosten die aan een batch gekoppeld zijn, plus een aandeel van de algemene productkosten
    (verpakking etc. zonder batch) naar rato van het aantal flessen in dezelfde periode."""
    b = batches[~batches["is_beginvoorraad"].astype(bool)].copy()
    if b.empty:
        return pd.DataFrame()
    b["productiedatum"] = pd.to_datetime(b["productiedatum"]).dt.date
    k = kosten[kosten["categorie"].isin(CATEGORIEEN_PRODUCT)].copy()
    if "batch_code" not in k:
        k["batch_code"] = None
    k["batch_code"] = k["batch_code"].fillna("").astype(str)
    direct = k[k["batch_code"] != ""].groupby("batch_code")["bedrag_excl"].sum()
    algemeen = k[k["batch_code"] == ""]
    # Algemene productkosten van de laatste 12 maanden, per geproduceerde fles in die periode
    if not algemeen.empty:
        vanaf = max(algemeen["datum"].min(), b["productiedatum"].min())
        flessen = b[b["productiedatum"] >= vanaf]["aantal"].sum()
        alg_per_fles = float(algemeen[algemeen["datum"] >= vanaf]["bedrag_excl"].sum() / flessen) if flessen else 0.0
    else:
        alg_per_fles = 0.0
    b["direct"] = b["code"].map(direct).fillna(0.0)
    b["direct_per_fles"] = b["direct"] / b["aantal"].where(b["aantal"] > 0)
    b["algemeen_per_fles"] = alg_per_fles
    b["kostprijs_per_fles"] = b["direct_per_fles"].fillna(0) + alg_per_fles
    b["liters"] = pd.to_numeric(b.get("liters"), errors="coerce")
    b["flessen_per_liter"] = b["aantal"] / b["liters"].where(b["liters"] > 0)
    return b.sort_values("productiedatum", ascending=False)


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------

MAATSTAVEN = ["Omzet (€)", "Flessen", "Orders", "Nieuwe klanten"]
PERIODES = ["maand", "kwartaal", "jaar"]


def periode_grenzen(periode: str, vandaag: date) -> tuple[date, date]:
    if periode == "maand":
        start = vandaag.replace(day=1)
        eind = (start + timedelta(days=32)).replace(day=1)
    elif periode == "kwartaal":
        m = (vandaag.month - 1) // 3 * 3 + 1
        start = date(vandaag.year, m, 1)
        eind = date(vandaag.year + (m == 10), (m + 2) % 12 + 1, 1)
    else:
        start, eind = date(vandaag.year, 1, 1), date(vandaag.year + 1, 1, 1)
    return start, eind


def target_voortgang(regels: pd.DataFrame, targets: list[dict], vandaag: date | None = None) -> pd.DataFrame:
    vandaag = vandaag or date.today()
    rijen = []
    for t in targets:
        kanaal, maat, periode, doel = t.get("kanaal"), t.get("maatstaf"), t.get("periode", "maand"), float(t.get("doel") or 0)
        if not doel or maat not in MAATSTAVEN:
            continue
        start, eind = periode_grenzen(periode, vandaag)
        r = regels if kanaal in (None, "", "alle") else regels[regels["kanaal"] == kanaal]
        nu = r[(r["datum"] >= start) & (r["datum"] < eind)]
        if maat == "Omzet (€)":
            waarde = float(nu["omzet_excl"].sum())
        elif maat == "Flessen":
            waarde = float(nu.loc[nu["sku"].notna(), "aantal"].sum())
        elif maat == "Orders":
            waarde = float(nu["order_id"].nunique())
        else:  # nieuwe klanten: eerste order valt in deze periode
            sleutel = r["klant_id"].where(r["klant_id"].astype(str) != "", r["klant"]) if "klant_id" in r else r["klant"]
            eerste = r.assign(_k=sleutel)
            eerste = eerste[eerste["_k"].astype(str).ne("Webshopklant") & eerste["_k"].astype(str).ne("")]
            eerste = eerste.groupby("_k")["datum"].min()
            waarde = float(((eerste >= start) & (eerste < eind)).sum())
        verstreken = ((vandaag - start).days + 1) / (eind - start).days
        rijen.append({"kanaal": kanaal or "alle", "maatstaf": maat, "periode": periode, "doel": doel, "waarde": waarde,
                      "pct": waarde / doel * 100, "verwacht_pct": verstreken * 100,
                      "prognose": waarde / verstreken if verstreken else waarde})
    return pd.DataFrame(rijen)


# ---------------------------------------------------------------------------
# Verpakkingsmaterialen (flessen, doppen, stickers)
# ---------------------------------------------------------------------------


VERBRUIK = {
    "productie": "Per fles bij productie",
    "retailer_12": "Retailerdoos (per 12 flessen)",
    "webshop_1": "Webshopdoos 1 fles",
    "webshop_2": "Webshopdoos 2 flessen",
    "webshop_3": "Webshopdoos 3 flessen",
    "pakket": "Per pakket (tape e.d.)",
    "handmatig": "Handmatig afboeken",
}


def verpakkingen(regels: pd.DataFrame, vanaf: date, tot: date) -> dict:
    """Hoeveel dozen en pakketten de orders in een periode gebruikten.
    Webshop: per order 3-dozen, en de rest in een 1- of 2-doos (4 flessen = 3 + 1). Afhaalorders niet.
    Retailers/groothandel: 1 doos per 12 flessen per factuur, naar boven afgerond."""
    r = regels[(regels["datum"] > vanaf) & (regels["datum"] <= tot)]
    uit = {"webshop_1": 0, "webshop_2": 0, "webshop_3": 0, "retailer_12": 0, "pakket": 0}
    web = r[r["kanaal"] == "webshop"]
    if not web.empty:
        afhaal = set(web.loc[web["omschrijving"] == "Afhalen", "order_id"])
        n = web[web["sku"].notna() & ~web["order_id"].isin(afhaal)].groupby("order_id")["aantal"].sum()
        n = n[n > 0].round().astype(int)
        uit["webshop_3"] = int((n // 3).sum())
        uit["webshop_1"] = int((n % 3 == 1).sum())
        uit["webshop_2"] = int((n % 3 == 2).sum())
        uit["pakket"] += len(n)
    b2b = r[r["kanaal"].isin(["retailer", "groothandel"]) & r["sku"].notna()]
    if not b2b.empty:
        per_order = b2b.groupby("order_id")["aantal"].sum()
        dozen = int(sum(-(-int(round(x)) // 12) for x in per_order if x > 0))
        uit["retailer_12"] = dozen
        uit["pakket"] += dozen
    return uit


def materialen_status(materialen: pd.DataFrame, batches: pd.DataFrame, snelheid: pd.Series,
                      planning: pd.DataFrame | None, marge_weken: float, regels: pd.DataFrame | None = None,
                      vandaag: date | None = None) -> pd.DataFrame:
    """Huidige voorraad per materiaal (telling − verbruik sindsdien), verbruik per week en de uiterste
    besteldatum: levertijd + veiligheidsmarge. Productiematerialen gaan af per gelogde batch,
    dozen en tape per order (uit Shopify en Moneybird)."""
    vandaag = vandaag or date.today()
    if materialen.empty:
        return pd.DataFrame()
    b = batches[~batches["is_beginvoorraad"].astype(bool)].copy()
    b["productiedatum"] = pd.to_datetime(b["productiedatum"]).dt.date
    advies = dict(zip(planning["sku"], planning["advies_batch"].fillna(0))) if planning is not None and not planning.empty else {}
    # Voor materialen van alle smaken: de eerstvolgende batch (smaken worden op verschillende momenten gemaakt)
    eerstvolgende = 0.0
    if planning is not None and not planning.empty and planning["produceren_voor"].notna().any():
        eerstvolgende = float(planning.loc[planning["produceren_voor"].dropna().sort_values().index[0], "advies_batch"] or 0)
    regels = regels if regels is not None else pd.DataFrame(columns=["datum", "kanaal", "sku", "order_id", "aantal", "omschrijving"])
    recent = verpakkingen(regels, vandaag - timedelta(weeks=8), vandaag) if not regels.empty else {}
    rijen = []
    for m in materialen.itertuples():
        soort = getattr(m, "verbruik", None) or "productie"
        sku = m.sku if isinstance(m.sku, str) and m.sku else None
        per = float(m.per_fles or 1)
        geteld = pd.to_datetime(m.geteld_op).date()
        nodig_batch = 0.0
        if soort == "productie":
            sinds = b[(b["productiedatum"] > geteld) & ((b["sku"] == sku) if sku else True)]
            gebruikt = float(sinds["aantal"].sum()) * per
            per_week = (float(snelheid.get(sku, 0)) if sku else float(snelheid.sum())) * per
            nodig_batch = (advies.get(sku, 0) if sku else eerstvolgende) * per
        elif soort == "handmatig":
            gebruikt, per_week = 0.0, 0.0
        else:
            gebruikt = verpakkingen(regels, geteld, vandaag).get(soort, 0) * per if not regels.empty else 0.0
            per_week = recent.get(soort, 0) * per / 8
        voorraad = float(m.voorraad or 0) - gebruikt
        levertijd = int(m.levertijd_dagen or 12)
        bestelpunt = per_week * (levertijd / 7 + marge_weken)
        besteld = float(getattr(m, "besteld_aantal", 0) or 0)
        besteld = besteld if besteld == besteld else 0.0  # NaN
        besteld_op = pd.to_datetime(getattr(m, "besteld_op", None), errors="coerce")
        verwacht = (besteld_op.date() + timedelta(days=levertijd)) if besteld and pd.notna(besteld_op) else None
        if per_week > 0:
            weken = voorraad / per_week
            # Met een lopende bestelling: is voorraad + bestelling genoeg tot na de volgende levertijd?
            weken_incl = (voorraad + besteld) / per_week
            bestel_voor = vandaag + timedelta(weeks=max(weken_incl - marge_weken, 0)) - timedelta(days=levertijd)
        else:
            weken, bestel_voor = None, None
        if besteld and verwacht and verwacht < vandaag:
            status = f"⚠️ levering te laat (verwacht {verwacht:%d-%m})"
        elif bestel_voor and bestel_voor <= vandaag:
            status = "🔴 nu bestellen" + (" (ook met bestelling te weinig)" if besteld else "")
        elif besteld:
            status = f"📦 besteld · verwacht {verwacht:%d-%m}" if verwacht else "📦 besteld"
        elif voorraad < nodig_batch:
            status = "🟠 te weinig voor volgende batch"
        elif bestel_voor and bestel_voor <= vandaag + timedelta(days=14):
            status = "🟠 binnenkort bestellen"
        elif soort == "handmatig":
            status = "✋ handmatig"
        elif per_week == 0:
            status = "— geen verbruik"
        else:
            status = "🟢 genoeg"
        rijen.append({"id": m.id, "naam": m.naam, "voorraad": voorraad, "per_week": per_week, "weken": weken,
                      "bestelpunt": bestelpunt, "bestel_voor": bestel_voor, "nodig_volgende_batch": nodig_batch,
                      "bestelgrootte": m.bestelgrootte, "besteld": besteld or None,
                      "besteld_op": besteld_op.date() if besteld and pd.notna(besteld_op) else None, "verwacht": verwacht,
                      "status": status})
    return pd.DataFrame(rijen)
