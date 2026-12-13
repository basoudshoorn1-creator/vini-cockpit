"""Verkoopdata ophalen uit Shopify (API of CSV-export) en Moneybird (API).

Alles komt terug als één regel per orderregel met vaste kolommen (KOLOMMEN).
"""

from __future__ import annotations

import hashlib
import io
import re
from datetime import date

import pandas as pd
import requests

BTW_VOEDING = 0.09
SHOPIFY_API_VERSIE = "2025-01"

KOLOMMEN = [
    "datum", "bron", "klant", "order_id", "omschrijving", "sku_veld",
    "aantal", "omzet_excl", "omzet_incl", "klant_id",
]


def klantcode(email: str) -> str:
    """Versleutelde, niet terug te rekenen klantcode uit een e-mailadres. Zo zien we terugkerende
    klanten zonder naam of e-mail op te slaan."""
    email = str(email or "").strip().lower()
    return "k-" + hashlib.sha256(f"vini-cockpit:{email}".encode()).hexdigest()[:12] if "@" in email else ""


def _leeg() -> pd.DataFrame:
    return pd.DataFrame(columns=KOLOMMEN)


# ---------------------------------------------------------------------------
# Shopify
# ---------------------------------------------------------------------------


def shopify_token(shop: str, token: str = "", client_id: str = "", client_secret: str = "") -> str:
    """Vaste admin-token, of een token via client credentials (Dev Dashboard-app)."""
    if token:
        return token
    r = requests.post(
        f"https://{shop}.myshopify.com/admin/oauth/access_token",
        data={"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret},
        timeout=20,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Shopify-token ophalen mislukt ({r.status_code}): {r.text[:200]}")
    return r.json()["access_token"]


def shopify_api(shop: str, token: str, sinds: date) -> pd.DataFrame:
    url = f"https://{shop}.myshopify.com/admin/api/{SHOPIFY_API_VERSIE}/orders.json"
    params = {
        "status": "any",
        "limit": 250,
        "created_at_min": f"{sinds.isoformat()}T00:00:00Z",
        "fields": "id,name,created_at,cancelled_at,financial_status,customer,billing_address,line_items,taxes_included",
    }
    headers = {"X-Shopify-Access-Token": token}
    rijen = []
    while url:
        r = requests.get(url, headers=headers, params=params, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"Shopify {r.status_code}: {r.text[:200]}")
        for o in r.json().get("orders", []):
            if o.get("cancelled_at") or o.get("financial_status") in ("voided", "refunded", "pending"):
                continue
            kid = klantcode(o.get("email") or (o.get("customer") or {}).get("email"))
            for li in o.get("line_items", []):
                bruto = float(li["price"]) * li["quantity"]
                korting = sum(float(d["amount"]) for d in li.get("discount_allocations", []))
                btw = sum(float(t["price"]) for t in li.get("tax_lines", []))
                incl = bruto - korting if o.get("taxes_included", True) else bruto - korting + btw
                rijen.append({
                    "datum": o["created_at"][:10], "bron": "webshop", "klant": "Webshopklant", "klant_id": kid,
                    "order_id": o["name"], "omschrijving": li.get("title", ""),
                    "sku_veld": li.get("sku") or "", "aantal": li["quantity"],
                    "omzet_excl": incl - btw, "omzet_incl": incl,
                })
        # paginering via Link-header
        volgende = re.search(r'<([^>]+)>;\s*rel="next"', r.headers.get("Link", ""))
        url, params = (volgende.group(1), None) if volgende else (None, None)
    return pd.DataFrame(rijen, columns=KOLOMMEN) if rijen else _leeg()


def shopify_csv(bestand) -> pd.DataFrame:
    """Shopify admin -> Bestellingen -> Exporteren (CSV)."""
    if hasattr(bestand, "read"):
        inhoud = bestand.read()
        inhoud = inhoud.decode("utf-8-sig") if isinstance(inhoud, bytes) else inhoud
    else:
        with open(bestand, encoding="utf-8-sig") as f:
            inhoud = f.read()
    eerste_regel = inhoud.split("\n", 1)[0]
    scheiding = ";" if eerste_regel.count(";") > eerste_regel.count(",") else ","
    df = pd.read_csv(io.StringIO(inhoud), dtype=str, sep=scheiding).fillna("")
    df.columns = [c.strip() for c in df.columns]
    nodig = {"Name", "Created at", "Lineitem quantity", "Lineitem name", "Lineitem price"}
    if not nodig <= set(df.columns):
        ontbreekt = ", ".join(sorted(nodig - set(df.columns)))
        raise RuntimeError(f"Dit lijkt geen Shopify-orderexport (kolommen ontbreken: {ontbreekt}).")
    # Orderkolommen staan alleen op de eerste regel van elke order
    for kol in ["Created at", "Financial Status", "Cancelled at", "Email", "Subtotal", "Taxes", "Total",
                "Discount Code", "Shipping Method"]:
        if kol in df.columns:
            df[kol] = df[kol].replace("", pd.NA).groupby(df["Name"]).transform("first").fillna("")
    if "Cancelled at" in df.columns:
        df = df[df["Cancelled at"] == ""]
    if "Financial Status" in df.columns:
        df = df[~df["Financial Status"].isin(["voided", "refunded", "pending"])]
    df = df.copy()

    def getal(kol, standaard="0"):
        reeks = df[kol] if kol in df.columns else pd.Series(standaard, index=df.index)
        return pd.to_numeric(reeks.str.replace(",", ".", regex=False), errors="coerce").fillna(0)

    aantal = getal("Lineitem quantity")
    bruto = aantal * getal("Lineitem price") - getal("Lineitem discount")
    # Kortingen op orderniveau (kortingscodes, weggegeven orders) zitten in 'Subtotal':
    # verdeel dat naar rato over de orderregels. Verzendkorting telt zo niet mee.
    if "Subtotal" in df.columns:
        bruto_order = bruto.groupby(df["Name"]).transform("sum")
        factor = (getal("Subtotal") / bruto_order.where(bruto_order != 0)).fillna(1).clip(0, 1)
        incl = bruto * factor
    else:
        incl = bruto
    # Webshopprijzen zijn incl. 9% btw (voeding). De kolom 'Taxes' staat in Shopify op 0, dus die negeren we.
    excl = incl / (1 + BTW_VOEDING)
    regel_id = df["Name"] + "-" + df.groupby("Name").cumcount().add(1).astype(str)
    # Geen namen opslaan: alleen een versleutelde klantcode (voor terugkerende klanten)
    klant_id = df["Email"].map(klantcode) if "Email" in df.columns else ""
    regels = pd.DataFrame({
        "regel_id": regel_id,
        "datum": df["Created at"].str[:10],
        "bron": "webshop",
        "klant": "Webshopklant",
        "klant_id": klant_id,
        "order_id": df["Name"],
        "omschrijving": df["Lineitem name"],
        "sku_veld": df["Lineitem sku"] if "Lineitem sku" in df.columns else "",
        "aantal": aantal,
        "omzet_excl": excl,
        "omzet_incl": incl,
    })

    # Eén extra regel per order voor de verzending: wat de klant betaalde (Total − Subtotal − Taxes),
    # of 'Afhalen' bij een afhaalcode / afhaalmethode. Daarmee rekent Marges de pakketkosten.
    if {"Total", "Subtotal"} <= set(df.columns):
        eerste = df.drop_duplicates("Name").copy()
        tot = pd.to_numeric(eerste["Total"].str.replace(",", "."), errors="coerce").fillna(0)
        sub_ = pd.to_numeric(eerste["Subtotal"].str.replace(",", "."), errors="coerce").fillna(0)
        tax = pd.to_numeric(eerste.get("Taxes", pd.Series("0", index=eerste.index)).str.replace(",", "."),
                            errors="coerce").fillna(0)
        betaald = (tot - sub_ - tax).clip(lower=0)
        tekst = (eerste.get("Discount Code", "") + " " + eerste.get("Shipping Method", "")).str.lower()
        afhalen = tekst.str.contains("pick|afhal|ophal", regex=True)
        regels = pd.concat([regels, pd.DataFrame({
            "regel_id": eerste["Name"] + "-verzending",
            "datum": eerste["Created at"].str[:10],
            "bron": "webshop",
            "klant": "Webshopklant",
            "klant_id": "",
            "order_id": eerste["Name"],
            "omschrijving": afhalen.map({True: "Afhalen", False: "Verzending"}),
            "sku_veld": "",
            "aantal": 1,
            "omzet_excl": betaald / (1 + BTW_VOEDING),
            "omzet_incl": betaald,
        })], ignore_index=True)
    return regels[["regel_id", *KOLOMMEN]].round({"omzet_excl": 2, "omzet_incl": 2})


# ---------------------------------------------------------------------------
# Moneybird
# ---------------------------------------------------------------------------

MB = "https://moneybird.com/api/v2"


def _getal(x) -> float:
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(x or "0"))
    return float(m.group(0).replace(",", ".")) if m else 0.0


def moneybird_api(token: str, administratie_id: str = "", concepten: bool = False) -> pd.DataFrame:
    h = {"Authorization": f"Bearer {token}"}
    if not administratie_id:
        r = requests.get(f"{MB}/administrations.json", headers=h, timeout=20)
        if r.status_code != 200:
            raise RuntimeError(f"Moneybird {r.status_code}: {r.text[:200]}")
        administraties = r.json()
        if not administraties:
            raise RuntimeError("Geen Moneybird-administratie gevonden.")
        administratie_id = administraties[0]["id"]

    rijen, pagina = [], 1
    while True:
        r = requests.get(
            f"{MB}/{administratie_id}/sales_invoices.json", headers=h,
            params={"filter": f"period:20240101..{date.today():%Y%m%d},state:all", "per_page": 100, "page": pagina},
            timeout=30,
        )
        if r.status_code != 200:
            raise RuntimeError(f"Moneybird {r.status_code}: {r.text[:200]}")
        facturen = r.json()
        for f in facturen:
            if f.get("state") == "draft" and not concepten:
                continue
            concept = f.get("state") == "draft"
            # Concept: telt op de aanmaakdatum (de flessen zijn dan meestal al geleverd).
            datum = (f.get("created_at") or "")[:10] if concept else f.get("invoice_date")
            c = f.get("contact") or {}
            klant = c.get("company_name") or " ".join(
                x for x in [c.get("firstname"), c.get("lastname")] if x
            ) or "Onbekend"
            incl_btw = bool(f.get("prices_are_incl_tax"))
            for d in f.get("details", []):
                aantal = _getal(d.get("amount"))
                excl = d.get("total_price_excl_tax_with_discount")
                if excl is None:
                    bedrag = _getal(d.get("price")) * aantal
                    excl = bedrag / (1 + BTW_VOEDING) if incl_btw else bedrag
                excl = float(excl)
                rijen.append({
                    "datum": datum, "bron": "factuur", "klant": klant,
                    "order_id": f"concept-{f.get('id')}" if concept else f.get("invoice_id"),
                    "omschrijving": d.get("description") or "", "sku_veld": "",
                    "aantal": aantal, "omzet_excl": excl, "omzet_incl": excl * (1 + BTW_VOEDING),
                    "klant_id": klant, "mb_id": str(f.get("id") or ""),
                })
        if len(facturen) < 100:
            break
        pagina += 1
    return pd.DataFrame(rijen, columns=[*KOLOMMEN, "mb_id"]) if rijen else _leeg()
