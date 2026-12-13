"""Vini Cockpit: voorraad, batches (HACCP), sales per kanaal, marges, retailers en terugroepen."""

from __future__ import annotations

import io
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import plotly.express as px
import streamlit as st

from vini import bronnen, logica
from vini.db import LokaleDB, SupabaseDB
from vini.demo import demo_startdata, demo_verkopen

ASSETS = Path(__file__).parent / "assets"
st.set_page_config(page_title="Vini Cockpit", page_icon=str(ASSETS / "icoon.png"), layout="wide")
st.logo(str(ASSETS / "logo.png"), icon_image=str(ASSETS / "icoon.png"), size="large")

KANAAL_KLEUR = {"webshop": "#C4161C", "retailer": "#5B0A63", "groothandel": "#6B3A08", "zakelijk": "#2F6B4F",
                "overig": "#888780", "eigen mutatie": "#B5A642"}
MAANDEN = ["jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]


def geheim(naam: str) -> str:
    try:
        return str(st.secrets.get(naam, "") or "")
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Toegang
# ---------------------------------------------------------------------------

if geheim("APP_WACHTWOORD") and not st.session_state.get("binnen"):
    st.image(str(ASSETS / "logo.png"), width=160)
    st.title("Cockpit")
    ww = st.text_input("Wachtwoord", type="password")
    if ww:
        if ww == geheim("APP_WACHTWOORD"):
            st.session_state["binnen"] = True
            st.rerun()
        st.error("Onjuist wachtwoord.")
    st.stop()

# ---------------------------------------------------------------------------
# Opslag en data
# ---------------------------------------------------------------------------

if geheim("SUPABASE_SECRET_KEY"):
    db = SupabaseDB(geheim("SUPABASE_URL"), geheim("SUPABASE_SECRET_KEY"))
    DEMO = False
else:
    db = LokaleDB(Path(__file__).parent / ".lokaal" / "demo.json", demo_startdata())
    DEMO = True


@st.cache_data(ttl=60, show_spinner=False)
def tabellen(_db_naam: str, versie: int) -> dict[str, pd.DataFrame]:
    return {t: pd.DataFrame(db.lees(t)) for t in ["products", "batches", "voorraad_mutaties", "kanalen", "instellingen", "afwerking", "kosten", "materialen"]}


def ververs():
    st.session_state["db_versie"] = st.session_state.get("db_versie", 0) + 1


T = tabellen(db.naam, st.session_state.get("db_versie", 0))
producten = T["products"]
producten["zoekwoorden"] = producten["zoekwoorden"].map(lambda z: [w.lower() for w in (z or [])])
NAAM = dict(zip(producten["sku"], producten["naam"]))
SKU_KLEUR = {NAAM[s]: k for s, k in zip(producten["sku"], producten["kleur"])}
batches = T["batches"]
for kol in ["tht", "ph", "uitvoerder", "corrigerende_maatregel", "notitie", "historie", "vastgelegd_op", "ph_foto"]:
    if kol not in batches:
        batches[kol] = None
mutaties = T["voorraad_mutaties"]
if mutaties.empty:
    mutaties = pd.DataFrame(columns=["id", "datum", "sku", "batch_code", "aantal", "reden", "notitie", "relatie"])
if "relatie" not in mutaties:
    mutaties["relatie"] = None
kanalen = T["kanalen"] if not T["kanalen"].empty else pd.DataFrame(columns=["contact_naam", "kanaal"])
AFWERKING = T["afwerking"] if not T["afwerking"].empty else pd.DataFrame(
    columns=["id", "datum", "sku", "batch_code", "aantal", "redenen", "notitie", "afgerond", "afgerond_op"])
OPEN_AFWERKING = AFWERKING[~AFWERKING["afgerond"].astype(bool) & (AFWERKING["aantal"] > 0)] if not AFWERKING.empty else AFWERKING
KOSTEN = T["kosten"] if not T["kosten"].empty else pd.DataFrame(
    columns=["id", "datum", "leverancier", "categorie", "omschrijving", "factuurnummer", "bedrag_excl", "btw_pct", "notitie",
             "batch_code"])
if "batch_code" not in KOSTEN:
    KOSTEN["batch_code"] = None
KOSTEN["datum"] = pd.to_datetime(KOSTEN["datum"]).dt.date
KOSTEN["bedrag_excl"] = pd.to_numeric(KOSTEN["bedrag_excl"]).fillna(0.0)
MATERIALEN = T["materialen"] if not T["materialen"].empty else pd.DataFrame(
    columns=["id", "naam", "sku", "per_fles", "voorraad", "geteld_op", "levertijd_dagen", "bestelgrootte", "verbruik",
             "besteld_aantal", "besteld_op"])
for _kol in ["besteld_aantal", "besteld_op"]:
    if _kol not in MATERIALEN:
        MATERIALEN[_kol] = None
if "verbruik" not in MATERIALEN:
    MATERIALEN["verbruik"] = "productie"
MATERIALEN["verbruik"] = MATERIALEN["verbruik"].fillna("productie")
REDENEN = ["Sticker voorkant", "Etiket achterkant", "Dop", "Olie", "Sluitzegel", "THT-stempel", "Batchcode", "Verpakking", "Anders"]


def onaf_per_sku() -> pd.Series:
    return OPEN_AFWERKING.groupby("sku")["aantal"].sum() if not OPEN_AFWERKING.empty else pd.Series(dtype=float)


def afspraak_voor(klant: str) -> float | None:
    """Afgesproken prijs per fles (excl. btw) voor een klant; een deel van de naam is genoeg."""
    naam = str(klant).lower()
    for deel, prijs in (INST.get("prijsafspraken") or {}).items():
        if deel and deel.lower() in naam:
            return float(prijs)
    return None


def prijs_per_factuur() -> pd.DataFrame:
    """Gemiddelde prijs per fles per B2B-factuur, naast de afgesproken prijs."""
    b2b = FLESSEN[FLESSEN["kanaal"].isin(["retailer", "groothandel", "zakelijk"])]
    if b2b.empty:
        return pd.DataFrame(columns=["order_id", "klant", "datum", "flessen", "prijs", "afspraak", "verschil"])
    pf = b2b.groupby(["order_id", "klant"], as_index=False).agg(
        datum=("datum", "min"), flessen=("aantal", "sum"), omzet=("omzet_excl", "sum"))
    pf["prijs"] = pf["omzet"] / pf["flessen"].where(pf["flessen"] != 0)
    pf["afspraak"] = pf["klant"].map(afspraak_voor)
    pf["verschil"] = pf["prijs"] - pf["afspraak"]
    return pf


def redenen_per_sku(sku: str) -> str:
    r = OPEN_AFWERKING[OPEN_AFWERKING["sku"] == sku]["redenen"]
    return ", ".join(dict.fromkeys(x.lower() for lijst in r for x in (lijst or [])))
INST = dict(zip(T["instellingen"]["sleutel"], T["instellingen"]["waarde"]))
STARTDATUM = date.fromisoformat(str(INST.get("startdatum_voorraad", date.today().isoformat())))
PH_MAX = float(INST.get("ph_max", 4.0))


@st.cache_data(ttl=900, show_spinner="Verkopen ophalen…")
def haal_verkopen(demo: bool, versie: int, concepten: bool) -> tuple[pd.DataFrame, list[str]]:
    webshop = pd.DataFrame(db.lees("webshop_regels"))
    if demo and webshop.empty and not (geheim("SHOPIFY_SHOP") or geheim("MONEYBIRD_TOKEN")):
        return demo_verkopen(), ["Demo-data"]
    delen, meldingen = [], []
    if not webshop.empty and not geheim("SHOPIFY_SHOP"):
        webshop["bron"] = "webshop"
        if "klant_id" not in webshop:
            webshop["klant_id"] = ""
        webshop["klant_id"] = webshop["klant_id"].fillna("")
        delen.append(webshop[bronnen.KOLOMMEN])
        meldingen.append(f"Shopify: {webshop['order_id'].nunique()} orders uit exports, "
                         f"t/m {pd.to_datetime(webshop['datum']).max():%d-%m-%Y}")
    elif geheim("SHOPIFY_SHOP"):
        try:
            token = bronnen.shopify_token(geheim("SHOPIFY_SHOP"), geheim("SHOPIFY_TOKEN"),
                                          geheim("SHOPIFY_CLIENT_ID"), geheim("SHOPIFY_CLIENT_SECRET"))
            delen.append(bronnen.shopify_api(geheim("SHOPIFY_SHOP"), token, date(2025, 1, 1)))
            meldingen.append("Shopify: gekoppeld")
        except Exception as e:  # noqa: BLE001
            meldingen.append(f"⚠️ Shopify: {e}")
    if geheim("MONEYBIRD_TOKEN"):
        try:
            mb = bronnen.moneybird_api(geheim("MONEYBIRD_TOKEN"), geheim("MONEYBIRD_ADMINISTRATIE_ID"), concepten)
            delen.append(mb)
            n_concept = mb.loc[mb["order_id"].astype(str).str.startswith("concept-"), "order_id"].nunique()
            meldingen.append(f"Moneybird: {mb['order_id'].nunique()} facturen"
                             + (f", waarvan {n_concept} concept" if n_concept else ""))
        except Exception as e:  # noqa: BLE001
            meldingen.append(f"⚠️ Moneybird: {e}")
    delen = [d for d in delen if not d.empty]
    return (pd.concat(delen, ignore_index=True) if delen else pd.DataFrame(columns=bronnen.KOLOMMEN)), meldingen


with st.sidebar:
    if DEMO:
        st.warning("Demo-modus: verzonnen data, opgeslagen in een lokaal bestand.", icon="🧪")
    csv = st.file_uploader("Shopify-export toevoegen", type="csv",
                           help="Shopify → Bestellingen → Exporteren → CSV. Wordt bewaard; overlappende orders "
                                "worden bijgewerkt, niet dubbel geteld.")
    if csv is not None and st.session_state.get("laatste_upload") != (csv.name, csv.size):
        try:
            nieuw = bronnen.shopify_csv(io.BytesIO(csv.getvalue()))
            bekend = {r["order_id"] for r in db.lees("webshop_regels")}
            db.upsert_veel("webshop_regels", nieuw.drop(columns=["bron"]).to_dict("records"))
            n_nieuw = len(set(nieuw["order_id"]) - bekend)
            st.session_state["laatste_upload"] = (csv.name, csv.size)
            st.success(f"{nieuw['order_id'].nunique()} orders ingelezen, waarvan {n_nieuw} nieuw.")
            ververs()
            haal_verkopen.clear()
        except Exception as e:  # noqa: BLE001
            st.error(f"Kon export niet inlezen: {e}")
    if st.button("↻ Verkopen opnieuw ophalen", use_container_width=True):
        haal_verkopen.clear()

ruw, MELDINGEN = haal_verkopen(DEMO, st.session_state.get("db_versie", 0), bool(INST.get("concepten_meetellen", False)))
with st.sidebar:
    for m in MELDINGEN:
        st.caption(m)
    web = ruw[ruw["bron"] == "webshop"]
    if not geheim("SHOPIFY_SHOP") and not web.empty and "Demo-data" not in MELDINGEN:
        laatste = pd.to_datetime(web["datum"]).max().date()
        if (date.today() - laatste).days > 35:
            st.warning(f"Laatste webshoporder in de cockpit is van {laatste:%d-%m-%Y}. Tijd voor een nieuwe export.",
                       icon="📥")

REGELS = logica.verrijk(ruw, producten, kanalen, list(batches["code"]), INST.get("bundels") or {})
FLESSEN = REGELS[REGELS["sku"].notna()].copy()
# Facturen die je al zelf van de voorraad hebt gehaald (bijv. vóór een telling): niet nog eens afboeken
NEGEER = {str(x) for x in (INST.get("voorraad_negeer_facturen") or [])}
_voor_voorraad = (FLESSEN[~FLESSEN["mb_id"].astype(str).isin(NEGEER)] if NEGEER and "mb_id" in FLESSEN
                  else FLESSEN)
FLESSEN["smaak"] = FLESSEN["sku"].map(NAAM)
B, TOEWIJZING = logica.verdeel_batches(_voor_voorraad, batches, mutaties, STARTDATUM)
VOORRAAD = logica.voorraad_per_sku(B)
SNELHEID = logica.verkoopsnelheid(FLESSEN)


def materiaal_status() -> pd.DataFrame:
    plan = logica.productieplanning(VOORRAAD, SNELHEID, producten, batches, INST)
    return logica.materialen_status(MATERIALEN, batches, SNELHEID, plan, float(INST.get("materiaal_marge_weken", 3)),
                                    REGELS)


def euro(x: float) -> str:
    return f"€ {x:,.0f}".replace(",", ".")


def maand_label(d: date) -> str:
    return f"{MAANDEN[d.month - 1]} {str(d.year)[2:]}"


def staaf_per_periode(df: pd.DataFrame, waarde: str, kleur: str, kleuren: dict | None, ylabel: str,
                      per: str = "maand", titel: str | None = None, euro_totaal: bool = False, hoogte: int = 340):
    """Gestapelde staafgrafiek per maand of week, met nette labels (geen datum-as), lege periodes als 0
    en het totaal boven elke staaf. df heeft een kolom 'p' met de eerste dag van de periode."""
    if df.empty:
        return px.bar(title=titel)
    stap = (lambda d: (d.replace(day=28) + timedelta(days=4)).replace(day=1)) if per == "maand" \
        else (lambda d: d + timedelta(days=7))
    perioden, d = [], min(df["p"])
    while d <= max(df["p"]):
        perioden.append(d)
        d = stap(d)
    label = maand_label if per == "maand" else (lambda d: f"wk {d.isocalendar()[1]}")
    df = df.assign(periode=df["p"].map(label))
    volgorde = [label(x) for x in perioden]
    fig = px.bar(df, x="periode", y=waarde, color=kleur, color_discrete_map=kleuren, title=titel,
                 category_orders={"periode": volgorde}, labels={waarde: ylabel, "periode": ""})
    fig.update_xaxes(type="category", categoryorder="array", categoryarray=volgorde)
    totaal = df.groupby("periode")[waarde].sum()
    for x in volgorde:
        t = float(totaal.get(x, 0))
        fig.add_annotation(x=x, y=t, text=(euro(t) if euro_totaal else f"{t:.0f}"), showarrow=False, yshift=10,
                           font=dict(size=11))
    fig.update_layout(legend_title_text="", height=hoogte, margin=dict(t=40 if titel else 20, b=10))
    return fig


# ---------------------------------------------------------------------------
# Pagina's
# ---------------------------------------------------------------------------


def pagina_overzicht():
    st.title("Overzicht")
    vandaag = date.today()
    maand_start = vandaag.replace(day=1)
    vorige_start = (maand_start - timedelta(days=1)).replace(day=1)
    deze = REGELS[REGELS["datum"] >= maand_start]
    vorige = REGELS[(REGELS["datum"] >= vorige_start) & (REGELS["datum"] < maand_start)]
    # zelfde periode vorige maand, voor eerlijke vergelijking
    vorige_tot_nu = vorige[vorige["datum"] <= vorige_start + (vandaag - maand_start)]

    k = st.columns(4)
    k[0].metric("Omzet deze maand (excl. btw)", euro(deze["omzet_excl"].sum()),
                f"{euro(deze['omzet_excl'].sum() - vorige_tot_nu['omzet_excl'].sum())} t.o.v. vorige maand")
    k[1].metric("Flessen deze maand", int(deze.loc[deze["sku"].notna(), "aantal"].sum()))
    onaf_tot = int(onaf_per_sku().sum())
    k[2].metric("Flessen op voorraad", int(VOORRAAD.sum()),
                f"{int(VOORRAAD.sum()) - onaf_tot} klaar · {onaf_tot} bijna klaar" if onaf_tot else None,
                delta_color="off")
    actief = FLESSEN[(FLESSEN["kanaal"].isin(["retailer", "groothandel"])) & (FLESSEN["datum"] >= vandaag - timedelta(days=90))]
    k[3].metric("Actieve verkooppunten (90 d)", actief["klant"].nunique())

    tv = logica.target_voortgang(REGELS, INST.get("targets") or [])
    if not tv.empty:
        st.subheader("🎯 Targets")
        cols = st.columns(min(len(tv), 4))
        for i, t in enumerate(tv.itertuples()):
            fmt = euro if t.maatstaf == "Omzet (€)" else (lambda x: f"{x:.0f}")
            naam = t.maatstaf.replace(" (€)", "")
            with cols[i % len(cols)]:
                lidwoord = "deze" if t.periode == "maand" else "dit"
                st.markdown(f"**{naam} {'' if t.kanaal == 'alle' else t.kanaal} {lidwoord} {t.periode}**")
                st.progress(min(t.pct / 100, 1.0), text=f"{fmt(t.waarde)} van {fmt(t.doel)} ({t.pct:.0f}%)")
                if t.pct >= 100:
                    st.caption("🎉 Gehaald")
                elif t.prognose >= t.doel * 0.95:
                    st.caption(f"✅ Op koers · prognose {fmt(t.prognose)}")
                else:
                    st.caption(f"⚠️ Achter · prognose {fmt(t.prognose)} ({t.verwacht_pct:.0f}% van de {t.periode} voorbij)")

    st.subheader("Voorraad")
    cols = st.columns(len(producten))
    for col, p in zip(cols, producten.itertuples()):
        op = float(VOORRAAD.get(p.sku, 0))
        per_week = float(SNELHEID.get(p.sku, 0))
        weken = op / per_week if per_week else None
        with col:
            st.markdown(f"<div style='border-left:6px solid {p.kleur};padding-left:10px'>"
                        f"<b>{p.naam}</b><br><span style='font-size:2rem;font-weight:700'>{op:.0f}</span> flessen"
                        "</div>", unsafe_allow_html=True)
            onaf = float(onaf_per_sku().get(p.sku, 0))
            if onaf:
                st.markdown(f"✅ **{max(op - onaf, 0):.0f}** klaar · 🛠️ **{onaf:.0f}** bijna klaar  \n"
                            f"<span style='opacity:.7'>mist: {redenen_per_sku(p.sku)}</span>", unsafe_allow_html=True)
            if weken is None:
                st.caption("Nog geen verkopen in de laatste 8 weken")
            elif weken < 3:
                st.error(f"Nog ~{weken:.1f} weken ({per_week:.0f}/week). Tijd om te produceren.", icon="🚨")
            elif weken < 6:
                st.warning(f"Nog ~{weken:.0f} weken ({per_week:.0f}/week)", icon="⏳")
            else:
                st.success(f"Nog ~{weken:.0f} weken ({per_week:.0f}/week)", icon="✅")

    meldingen = []
    ms = materiaal_status()
    for r in (ms[ms["status"].str.startswith("⚠️")].itertuples() if not ms.empty else []):
        meldingen.append(f"📦 **{r.naam}**: {r.status.removeprefix('⚠️ ')}, {r.besteld:.0f} besteld. Even navragen bij de leverancier?")
    for r in (ms[ms["status"].str.startswith(("🔴", "🟠"))].itertuples() if not ms.empty else []):
        wanneer = "nu" if r.bestel_voor is None or r.bestel_voor <= vandaag else f"vóór {r.bestel_voor:%d-%m}"
        meldingen.append(f"📦 **{r.naam}** bestellen ({wanneer}): nog ~{r.voorraad:.0f}, genoeg voor "
                         + (f"~{r.weken:.0f} weken" if r.weken is not None else "—")
                         + (" · niet genoeg voor de volgende batch" if "batch" in r.status else "") + ".")
    for r in B.itertuples():
        if r.status == "quarantaine":
            meldingen.append(f"🧪 Batch **{r.code}** ({NAAM[r.sku]}) staat in quarantaine.")
        if r.tht and r.resterend > 0:
            dagen = (date.fromisoformat(str(r.tht)) - vandaag).days
            if dagen < 0:
                meldingen.append(f"⛔ Batch **{r.code}** ({NAAM[r.sku]}) is over THT, nog {r.resterend:.0f} flessen.")
            elif dagen < 90:
                meldingen.append(f"📅 Batch **{r.code}** ({NAAM[r.sku]}) THT over {dagen} dagen, nog {r.resterend:.0f} flessen.")
    tekort = TOEWIJZING[TOEWIJZING["batch"] == "ONBEKEND"].groupby("sku")["aantal"].sum()
    for sku, n in tekort.items():
        meldingen.append(f"🚨 Je komt **{n:.0f} flessen {NAAM[sku]}** tekort voor je orders. "
                         "Produceer bij, of voer een batch in die nog ontbreekt (Productie).")
    pf = prijs_per_factuur()
    for r in pf[pf["verschil"].abs() > 0.05].itertuples():
        soort = "concept" if str(r.order_id).startswith("concept-") else f"factuur {r.order_id}"
        meldingen.append(f"💶 {soort.capitalize()} aan **{r.klant}**: € {r.prijs:.2f} per fles, "
                         f"afgesproken is € {r.afspraak:.2f}. Klopt dat?")
    ro = logica.retailer_overzicht(FLESSEN)
    if not ro.empty:
        for r in ro[ro["signaal"].str.startswith("🔔")].itertuples():
            meldingen.append(f"🔔 **{r.klant}** bestelt normaal elke ~{r.ritme_dagen} dagen; laatste was {r.dagen_sinds} dagen geleden.")
    if meldingen:
        st.subheader("Aandacht")
        for m in meldingen:
            st.markdown(m)

    st.subheader("Omzet per maand")
    per_maand = REGELS.assign(p=REGELS["datum"].map(lambda d: d.replace(day=1)))
    per_maand = per_maand.groupby(["p", "kanaal"], as_index=False)["omzet_excl"].sum()
    per_maand = per_maand[per_maand["p"] >= vandaag.replace(day=1) - timedelta(days=365)]
    st.plotly_chart(staaf_per_periode(per_maand, "omzet_excl", "kanaal", KANAAL_KLEUR, "Omzet excl. btw (€)",
                                      euro_totaal=True, hoogte=360), use_container_width=True)
    st.caption("Lopende maand is nog niet compleet. Webshop loopt tot je laatste Shopify-export.")


SKU_WISSEL = ["n.v.t. (zelfde smaak als vorige run)", "Ja, protocol A uitgevoerd", "Nee"]
CORRIGEERBAAR = {  # veld: (label, soort)
    "aantal": ("Aantal flessen", "getal"), "tht": ("THT", "datum"), "productiedatum": ("Productiedatum", "datum"),
    "ph": ("pH-waarde", "ph"), "uitvoerder": ("Uitvoerder", "tekst"), "grondstoffen": ("Grondstoffen & lotnummers", "tekst"),
    "corrigerende_maatregel": ("Corrigerende maatregel", "tekst"), "notitie": ("Notitie", "tekst"),
    "ph_meter_gekalibreerd": ("pH-meter gekalibreerd", "janee"), "machine_gereinigd": ("Gereinigd vóór productie", "janee"),
    "reiniging_na": ("Gereinigd na productie", "janee"), "sku_wissel": ("SKU-wissel (protocol A)", "wissel"),
    "flessen_geinspecteerd": ("Flessen geïnspecteerd", "janee"), "afdichting_getest": ("Afdichting getest", "janee"),
    "label_correct": ("Label correct", "janee"), "allergenen_vermeld": ("Allergenen vermeld", "janee"),
}


def _historie(rij) -> list:
    h = rij.get("historie") if hasattr(rij, "get") else None
    return list(h) if isinstance(h, list) else []


def _nu() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _foto_opslaan(code: str, bestand) -> str:
    ext = (bestand.name.rsplit(".", 1)[-1] if "." in bestand.name else "jpg").lower()
    pad = f"{code.replace(' ', '-').lower()}/{datetime.now():%Y%m%d-%H%M%S}.{ext}"
    db.bewaar_foto(pad, bestand.getvalue(), bestand.type or "image/jpeg")
    return pad


def pagina_productie():
    st.title("Productie & batchlog")
    st.caption("Een batch = één bottelrun. Mise en place is geen batch: pas bij het bottelen log je hem hier, en dan "
               "staat hij meteen in de voorraad. Na opslaan staat de registratie vast (met datum en naam). Wijzigen "
               "kan daarna alleen via een correctie met reden, die zichtbaar blijft. Zo is de log bruikbaar voor de NVWA "
               "(2 jaar bewaren).")

    volgende = {s_: logica.romeins(logica.hoogste_batchnummer(batches.loc[batches["sku"] == s_, "code"]) + 1)
                for s_ in producten["sku"]}
    st.subheader("Nieuwe batch (bottelen)")
    met_foto = st.toggle("pH-foto toevoegen (optioneel)", key="batch_met_foto",
                         help="Kan ook later, in de batchlog hieronder.")
    with st.form("nieuwe_batch", clear_on_submit=True):
        c = st.columns(4)
        sku = c[0].selectbox("Smaak", producten["sku"], format_func=NAAM.get)
        nummer = c[1].text_input("Batchnummer (zoals op de fles)", placeholder="leeg = volgende van deze smaak",
                                 help="Romeins: I, II, III, IV, … Elke smaak heeft zijn eigen nummering. Volgende: "
                                      + ", ".join(f"{NAAM[k]} {v}" for k, v in volgende.items()))
        productiedatum = c[2].date_input("Botteldatum", value=date.today(), format="DD-MM-YYYY")
        tht = c[3].date_input("THT", value=None, format="DD-MM-YYYY",
                              help="Leeg = 12 maanden na botteldatum (productspecificatie).")
        c = st.columns(4)
        aantal = c[0].number_input("Aantal flessen gebotteld", min_value=0, step=1, value=0)
        ph = c[1].number_input(f"pH-waarde (CCP 1, max {PH_MAX})", min_value=0.0, max_value=14.0, step=0.01,
                               value=0.0, format="%.2f")
        kalibratie = c[2].checkbox("pH-meter vandaag gekalibreerd", help="CCP 1: meten met een gekalibreerde meter.")
        uitvoerder = c[3].text_input("Uitvoerder (geldt als paraaf)")
        foto = st.file_uploader("Foto van de pH-meter (optioneel)", type=["jpg", "jpeg", "png", "heic", "webp"],
                                help="Op je telefoon kun je direct een foto maken.") if met_foto else None

        st.markdown("**Hygiëne en controles (CCP 2–5)**")
        c = st.columns(3)
        gereinigd = c[0].checkbox("Machine gereinigd vóór productie")
        reiniging_na = c[1].checkbox("Machine gereinigd na productie")
        sku_wissel = c[2].selectbox("Andere smaak dan vorige run? (CCP 5)", SKU_WISSEL)
        c = st.columns(4)
        geinspecteerd = c[0].checkbox("Flessen geïnspecteerd")
        afdichting = c[1].checkbox("Afdichting getest")
        label = c[2].checkbox("Label correct")
        allergenen = c[3].checkbox("Allergenen vermeld")
        grondstoffen = st.text_input("Grondstoffen & lotnummers (traceerbaarheid)",
                                     placeholder="bijv. olijfolie – leverancier X – lot 2411A; azijn – lot …")
        maatregel = st.text_input("Corrigerende maatregel (indien nodig)")

        st.markdown("**Klaar voor verkoop?**")
        c = st.columns([1, 2])
        niet_klaar = c[0].number_input("Aantal nog niet klaar", min_value=0, step=1, value=0,
                                       help="0 = alle flessen zijn helemaal klaar.")
        mist = c[1].multiselect("Wat mist er nog", REDENEN,
                                help="Ontbreekt de dop, dan hoeft afdichting nog niet afgevinkt; ontbreekt een etiket, "
                                     "dan label en allergenen nog niet.")
        opslaan = st.form_submit_button("Batch vastleggen", type="primary")

    if opslaan:
        fouten = []
        code = logica.batchcode(NAAM[sku], nummer.strip().upper() or volgende[sku]).strip()
        if code in set(batches["code"]):
            fouten.append(f"Batchcode {code} bestaat al.")
        if not logica.uit_romeins(code.split()[-1] if code else ""):
            fouten.append(f"Batchnummer '{nummer}' snap ik niet. Gebruik een getal of Romeins nummer (bijv. 4 of IV).")
        if aantal <= 0:
            fouten.append("Vul het aantal flessen in.")
        if ph <= 0:
            fouten.append("Vul de gemeten pH in.")
        if not uitvoerder.strip():
            fouten.append("Vul de uitvoerder in (die geldt als paraaf).")
        onaf = int(niet_klaar)
        if onaf > aantal:
            fouten.append("'Aantal nog niet klaar' is meer dan het aantal flessen.")
        if onaf and not mist:
            fouten.append("Kies wat er nog mist.")
        if mist and not onaf:
            fouten.append("Je koos wat er mist: vul ook in hoeveel flessen nog niet klaar zijn.")
        if fouten:
            for f in fouten:
                st.error(f)
        else:
            etiket_mist = onaf > 0 and bool({"Sticker voorkant", "Etiket achterkant"} & set(mist))
            dop_mist = onaf > 0 and "Dop" in mist
            checks_ok = all([kalibratie, gereinigd, geinspecteerd, afdichting or dop_mist,
                             label or etiket_mist, allergenen or etiket_mist, sku_wissel != "Nee"])
            status = "vrijgegeven" if ph <= PH_MAX and checks_ok else "quarantaine"
            fotopad = None
            if foto is not None:
                try:
                    fotopad = _foto_opslaan(code, foto)
                except Exception as e:
                    st.warning(f"Foto uploaden lukte niet ({e}). De batch wordt wel opgeslagen; voeg de foto later toe.")
            db.voeg_toe("batches", {
                "code": code, "sku": sku, "productiedatum": productiedatum,
                "tht": tht or (pd.Timestamp(productiedatum) + pd.DateOffset(months=12)).date(),
                "aantal": int(aantal), "ph": ph, "ph_meter_gekalibreerd": kalibratie, "ph_foto": fotopad,
                "machine_gereinigd": gereinigd, "reiniging_na": reiniging_na, "sku_wissel": sku_wissel,
                "flessen_geinspecteerd": geinspecteerd, "afdichting_getest": afdichting, "label_correct": label,
                "allergenen_vermeld": allergenen, "grondstoffen": grondstoffen.strip() or None,
                "corrigerende_maatregel": maatregel or None, "uitvoerder": uitvoerder.strip(),
                "status": status, "is_beginvoorraad": False,
                "vastgelegd_op": _nu(), "vastgelegd_door": uitvoerder.strip(), "historie": [],
            })
            if onaf:
                db.voeg_toe("afwerking", {"datum": productiedatum, "sku": sku, "batch_code": code,
                                          "aantal": onaf, "redenen": mist, "afgerond": False})
            ververs()
            if status == "quarantaine":
                redenen = ([f"pH {ph} > {PH_MAX}"] if ph > PH_MAX else []) + (
                    ["niet alle controles afgevinkt"] if not checks_ok else [])
                st.session_state["flash"] = ("warning", f"Batch {code} vastgelegd in **quarantaine** "
                                                        f"({', '.join(redenen)}). Telt niet mee als voorraad tot je hem vrijgeeft.")
            else:
                st.session_state["flash"] = ("success", f"Batch {code} vastgelegd: {aantal} flessen {NAAM[sku]} erbij"
                                                        + (f", waarvan {onaf} bijna klaar." if onaf else ".")
                                                        + ("" if fotopad else " Geen pH-foto (optioneel, kan later in de batchlog)."))
            st.rerun()

    if "flash" in st.session_state:
        soort, tekst = st.session_state.pop("flash")
        getattr(st, soort)(tekst)

    st.subheader("Batchlog")
    log = B[~B["is_beginvoorraad"].astype(bool)].copy()
    if log.empty:
        st.info("Nog geen gebottelde batches vastgelegd. De voorraad van vóór de cockpit staat bij Voorraad (telling).")
        return
    for kol in ["vastgelegd_op", "vastgelegd_door", "ph_foto", "historie", "grondstoffen", "reiniging_na",
                "sku_wissel", "ph_meter_gekalibreerd"]:
        if kol not in log:
            log[kol] = None
    log["smaak"] = log["sku"].map(NAAM)
    log = log.sort_values(["productiedatum", "code"], ascending=False)
    log["slot"] = pd.to_datetime(log["vastgelegd_op"], errors="coerce", utc=True).dt.tz_convert("Europe/Amsterdam") \
        .dt.strftime("🔒 %d-%m-%Y %H:%M").fillna("—")
    log["foto"] = log["ph_foto"].map(lambda p: "📷" if isinstance(p, str) and p else "—")
    log["corr"] = log["historie"].map(lambda h: len(h) if isinstance(h, list) else 0)
    st.dataframe(log[["code", "smaak", "productiedatum", "tht", "aantal", "resterend", "ph", "foto", "status",
                      "uitvoerder", "slot", "corr"]],
                 hide_index=True, use_container_width=True, column_config={
                     "code": "Batch", "smaak": "Smaak", "productiedatum": "Gebotteld", "tht": "THT",
                     "aantal": "Gebotteld (fl)", "resterend": st.column_config.NumberColumn("Nog op voorraad", format="%d"),
                     "ph": st.column_config.NumberColumn("pH", format="%.2f"), "foto": "pH-foto",
                     "status": "Status", "uitvoerder": "Uitvoerder", "slot": "Vastgelegd",
                     "corr": st.column_config.NumberColumn("Correcties", format="%d")})

    keuze = st.selectbox("Batch bekijken of corrigeren", log["code"])
    rij = batches[batches["code"] == keuze].iloc[0]
    hist = _historie(rij)

    def janee(v):
        return "✓" if v is True else ("✗" if v is False else "—")

    c = st.columns([3, 2])
    with c[0]:
        st.markdown(
            f"**{keuze}** · gebotteld {pd.to_datetime(rij['productiedatum']):%d-%m-%Y} · THT "
            f"{pd.to_datetime(rij['tht']):%d-%m-%Y} · {int(rij['aantal'])} flessen · status **{rij['status']}**\n\n"
            f"pH **{rij['ph']}** (meter gekalibreerd {janee(rij.get('ph_meter_gekalibreerd'))}) · "
            f"gereinigd vóór {janee(rij.get('machine_gereinigd'))} / na {janee(rij.get('reiniging_na'))} · "
            f"SKU-wissel: {rij.get('sku_wissel') or '—'}\n\n"
            f"Flessen {janee(rij.get('flessen_geinspecteerd'))} · afdichting {janee(rij.get('afdichting_getest'))} · "
            f"label {janee(rij.get('label_correct'))} · allergenen {janee(rij.get('allergenen_vermeld'))}\n\n"
            f"Grondstoffen: {rij.get('grondstoffen') or '—'}\n\n"
            f"Corrigerende maatregel: {rij.get('corrigerende_maatregel') or '—'} · Uitvoerder: {rij.get('uitvoerder') or '—'}")
        if pd.notna(rij.get("vastgelegd_op")):
            st.caption(f"🔒 Vastgelegd op {pd.to_datetime(rij['vastgelegd_op']).tz_convert('Europe/Amsterdam'):%d-%m-%Y %H:%M} "
                       f"door {rij.get('vastgelegd_door') or '—'}. Elke wijziging wordt daarnaast automatisch in de "
                       "database-audittrail bewaard.")
        if hist:
            st.markdown("**Correcties**")
            st.dataframe(pd.DataFrame(hist).rename(columns={"tijd": "Wanneer", "door": "Door", "veld": "Veld",
                                                            "oud": "Was", "nieuw": "Werd", "reden": "Reden"}),
                         hide_index=True, use_container_width=True)
    with c[1]:
        pad = rij.get("ph_foto")
        if isinstance(pad, str) and pad:
            inhoud = db.lees_foto(pad)
            if inhoud:
                st.image(inhoud, caption="pH-meting", use_container_width=True)
            else:
                st.warning("Foto niet gevonden in de opslag.")
        else:
            st.info("Nog geen pH-foto bij deze batch.")
            with st.form(f"foto_{keuze}", clear_on_submit=True):
                nf = st.file_uploader("pH-foto toevoegen", type=["jpg", "jpeg", "png", "heic", "webp"])
                door = st.text_input("Door")
                if st.form_submit_button("Foto toevoegen") and nf is not None:
                    if not door.strip():
                        st.error("Vul in wie de foto toevoegt.")
                    else:
                        p = _foto_opslaan(keuze, nf)
                        db.wijzig("batches", int(rij["id"]), {"ph_foto": p, "historie": hist + [{
                            "tijd": _nu(), "door": door.strip(), "veld": "ph_foto", "oud": None, "nieuw": p,
                            "reden": "pH-foto achteraf toegevoegd"}]})
                        ververs()
                        st.rerun()

    with st.expander("✏️ Correctie of statuswijziging vastleggen"):
        st.caption("De oorspronkelijke waarde blijft zichtbaar in de correctiehistorie.")
        c = st.columns(3)
        opties = ["status"] + list(CORRIGEERBAAR)
        veld = c[0].selectbox("Wat wijzig je", opties,
                              format_func=lambda v: "Status" if v == "status" else CORRIGEERBAAR[v][0], key="corr_veld")
        soort = "status" if veld == "status" else CORRIGEERBAAR[veld][1]
        oud = rij.get(veld)
        kw = f"corr_w_{keuze}_{veld}"  # eigen sleutel per veld: geen oude waarde van een ander veld meenemen
        if soort == "status":
            nieuw = c[1].selectbox("Nieuwe status", ["vrijgegeven", "quarantaine", "vernietigd"], key=kw)
        elif soort == "getal":
            nieuw = int(c[1].number_input("Nieuwe waarde", min_value=0, step=1, value=int(oud or 0), key=kw))
        elif soort == "ph":
            nieuw = float(c[1].number_input("Nieuwe waarde", min_value=0.0, max_value=14.0, step=0.01,
                                            value=float(oud or 0), format="%.2f", key=kw))
        elif soort == "datum":
            nieuw = c[1].date_input("Nieuwe datum", value=pd.to_datetime(oud).date() if pd.notna(oud) else date.today(),
                                    format="DD-MM-YYYY", key=kw)
        elif soort == "janee":
            nieuw = c[1].selectbox("Nieuwe waarde", ["Ja", "Nee"], index=1 if oud is True else 0, key=kw) == "Ja"
        elif soort == "wissel":
            nieuw = c[1].selectbox("Nieuwe waarde", SKU_WISSEL, key=kw)
        else:
            nieuw = c[1].text_input("Nieuwe waarde", value="" if oud is None or pd.isna(oud) else str(oud), key=kw)
        door = c[2].text_input("Door", key="corr_door")
        reden = st.text_input("Reden van de wijziging", key="corr_reden",
                              placeholder="bijv. tikfout aantal, batch vrijgegeven na hermeting pH 3,6")
        if st.button("Wijziging vastleggen", type="primary"):
            if not reden.strip() or not door.strip():
                st.error("Vul in wie het wijzigt en waarom.")
            elif str(nieuw) == str(oud):
                st.error("De nieuwe waarde is gelijk aan de huidige. Er is niets gewijzigd.")
            else:
                def _txt(v):
                    if v is None or (not isinstance(v, (list, dict)) and pd.isna(v)):
                        return None
                    return v.isoformat() if isinstance(v, date) else v
                db.wijzig("batches", int(rij["id"]), {veld: nieuw, "historie": hist + [{
                    "tijd": _nu(), "door": door.strip(), "veld": veld, "oud": _txt(oud), "nieuw": _txt(nieuw),
                    "reden": reden.strip()}]})
                ververs()
                st.session_state["flash"] = ("success", f"Wijziging op {keuze} vastgelegd.")
                st.rerun()

    # Export in de vorm van het HACCP-batchlog
    export = pd.DataFrame({
        "Batch #": log["code"], "Botteldatum": log["productiedatum"], "SKU": log["sku"], "Smaak": log["smaak"],
        "Aantal flessen": log["aantal"], "THT": log["tht"],
        "Gereinigd vóór?": log.get("machine_gereinigd"), "Gereinigd na?": log["reiniging_na"],
        "SKU-wissel (protocol A)": log["sku_wissel"], "pH-meter gekalibreerd?": log["ph_meter_gekalibreerd"],
        "pH-waarde": log["ph"], f"pH ≤ {PH_MAX}?": log["ph"].map(lambda v: "✓" if pd.notna(v) and v <= PH_MAX else "✗"),
        "pH-foto": log["ph_foto"].map(lambda p: "ja" if isinstance(p, str) and p else "nee"),
        "Flessen geïnspecteerd?": log.get("flessen_geinspecteerd"), "Afdichting getest?": log.get("afdichting_getest"),
        "Label correct?": log.get("label_correct"), "Allergenen vermeld?": log.get("allergenen_vermeld"),
        "Grondstoffen & lotnummers": log["grondstoffen"],
        "Corrigerende maatregel": log["corrigerende_maatregel"], "Uitvoerder / paraaf": log["uitvoerder"],
        "Status": log["status"], "Vastgelegd op": log["slot"].str.replace("🔒 ", ""),
        "Aantal correcties": log["corr"],
    }).replace({True: "✓", False: "✗"})
    correcties = pd.DataFrame([{"Batch #": r.code, **h} for r in log.itertuples()
                               for h in (r.historie if isinstance(r.historie, list) else [])],
                              columns=["Batch #", "tijd", "door", "veld", "oud", "nieuw", "reden"])
    buf = io.BytesIO()
    with pd.ExcelWriter(buf) as xl:
        export.to_excel(xl, index=False, sheet_name="Batch Log")
        correcties.to_excel(xl, index=False, sheet_name="Correcties")
    c = st.columns(2)
    c[0].download_button("⬇️ Batchlog als Excel (voor NVWA/Eurofins)", buf.getvalue(),
                         file_name=f"vini-batchlog-{date.today().isoformat()}.xlsx")
    met_foto = log[log["foto"] == "📷"]
    if not met_foto.empty and c[1].button(f"📷 pH-foto's ophalen als ZIP ({len(met_foto)})"):
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as z:
            for r in met_foto.itertuples():
                inhoud = db.lees_foto(r.ph_foto)
                if inhoud:
                    z.writestr(f"{r.code.replace(' ', '-')}_{r.ph_foto.rsplit('/', 1)[-1]}", inhoud)
        st.download_button("⬇️ Download ZIP", zbuf.getvalue(), file_name=f"vini-ph-fotos-{date.today().isoformat()}.zip")


def pagina_voorraad():
    st.title("Voorraad & batches")
    st.caption(f"Voorraad vanaf {STARTDATUM.strftime('%d-%m-%Y')}: beginvoorraad + productie − verkopen − eigen mutaties. "
               "Verkopen gaan uit de batch die op de factuur staat, anders uit de oudste batch (FIFO).")
    if "flash" in st.session_state:
        soort, tekst = st.session_state.pop("flash")
        getattr(st, soort)(tekst)

    onaf_batch = OPEN_AFWERKING.groupby("batch_code")["aantal"].sum() if not OPEN_AFWERKING.empty else pd.Series(dtype=float)
    per_batch = B[(B["status"] != "vernietigd") & ((B["resterend"] > 0) | (B["status"] == "quarantaine"))].copy()
    if per_batch.empty:
        st.info("Nog geen voorraad. Begin met de voorraadtelling hieronder.")
    else:
        per_batch["smaak"] = per_batch["sku"].map(NAAM)
        per_batch["soort"] = per_batch["is_beginvoorraad"].map({True: "telling", False: "productie"})
        per_batch["tht"] = pd.to_datetime(per_batch["tht"], errors="coerce").dt.date
        per_batch["bijna"] = per_batch["code"].map(onaf_batch).fillna(0).clip(upper=per_batch["resterend"])
        per_batch["klaar"] = per_batch["resterend"] - per_batch["bijna"]
        st.dataframe(per_batch.sort_values(["smaak", "productiedatum", "code"])[
                         ["smaak", "code", "soort", "tht", "klaar", "bijna", "resterend", "status"]],
                     hide_index=True, use_container_width=True, column_config={
                         "smaak": "Smaak", "code": "Batch", "soort": "Bron",
                         "tht": st.column_config.DateColumn("THT", format="DD-MM-YYYY"),
                         "klaar": st.column_config.NumberColumn("Klaar", format="%d"),
                         "bijna": st.column_config.NumberColumn("Bijna klaar", format="%d"),
                         "resterend": st.column_config.NumberColumn("Totaal op voorraad", format="%d"),
                         "status": "Status"})
        st.caption("Aanpassen gaat via de voorraadtelling hieronder (startpunt) of via Productie & batchlog (nieuwe batches, "
                   "correcties). Zo blijft elke wijziging herleidbaar.")

    geteld = batches[batches["is_beginvoorraad"].astype(bool) & (batches["aantal"] > 0)]
    with st.expander("📋 Voorraadtelling (startpunt)", expanded=geteld.empty):
        st.caption("Vul per batch in hoeveel flessen klaar zijn en hoeveel bijna klaar, en wat er nog mist. "
                   "Dit vervangt de vorige telling. De telling is de stand **aan het eind van de teldag**: "
                   "verkopen en facturen van die dag zelf tellen niet meer mee, alleen wat daarna komt.")
        teldatum = st.date_input("Teldatum", date.today(), format="DD-MM-YYYY", key="teldatum")
        if geteld.empty:
            rijen = pd.DataFrame({"smaak": list(producten["naam"]), "batch": None, "tht": None, "klaar": 0,
                                  "bijna_klaar": 0, "mist": [[] for _ in range(len(producten))]})
        else:
            open_per = OPEN_AFWERKING.groupby("batch_code") if not OPEN_AFWERKING.empty else None
            def _mist(code):
                if open_per is None or code not in open_per.groups:
                    return []
                return list(dict.fromkeys(x for lijst in open_per.get_group(code)["redenen"] for x in (lijst or [])))
            rijen = pd.DataFrame({
                "smaak": geteld["sku"].map(NAAM), "batch": geteld["code"].str.split().str[-1].map(lambda x: x if logica.uit_romeins(x) else None),
                "tht": pd.to_datetime(geteld["tht"]).dt.date,
                "klaar": geteld["aantal"] - geteld["code"].map(onaf_batch).fillna(0),
                "bijna_klaar": geteld["code"].map(onaf_batch).fillna(0),
                "mist": geteld["code"].map(_mist)})
        nummers = [logica.romeins(n) for n in range(1, 13)]
        telling = st.data_editor(rijen.reset_index(drop=True), num_rows="dynamic", hide_index=True,
                                 use_container_width=True, key="telling", column_config={
                                     "smaak": st.column_config.SelectboxColumn("Smaak", options=list(producten["naam"]), required=True),
                                     "batch": st.column_config.SelectboxColumn("Batch", options=nummers, required=True),
                                     "tht": st.column_config.DateColumn("THT", format="DD-MM-YYYY"),
                                     "klaar": st.column_config.NumberColumn("Klaar", min_value=0, step=1, default=0),
                                     "bijna_klaar": st.column_config.NumberColumn("Bijna klaar", min_value=0, step=1, default=0),
                                     "mist": st.column_config.MultiselectColumn("Wat mist er (bij bijna klaar)", options=REDENEN)})
        st.caption("Twee batches van één smaak? Eén regel per batch (+ onderaan). Verkopen gaan eerst uit de kortste THT, "
                   "zonder THT uit het laagste batchnummer. Afgewerkte flessen meld je daarna bij 🛠️ Bijna klaar.")
        if st.button("Telling opslaan", type="primary"):
            t = telling.dropna(subset=["smaak", "batch"]).copy()
            t = t[t["batch"].astype(str).str.strip() != ""]
            t["klaar"] = t["klaar"].fillna(0).astype(int)
            t["bijna_klaar"] = t["bijna_klaar"].fillna(0).astype(int)
            dubbel = t.duplicated(["smaak", "batch"]).any()
            ontbreekt = sorted(set(producten["naam"]) - set(t["smaak"]))
            productie_na = set(batches.loc[~batches["is_beginvoorraad"].astype(bool) & (pd.to_datetime(
                batches["productiedatum"]).dt.date > teldatum), "code"])
            botst = [logica.batchcode(r.smaak, r.batch) for r in t.itertuples()
                     if logica.batchcode(r.smaak, r.batch) in productie_na]
            if t.empty or dubbel:
                st.error("Vul per regel smaak en batch in, en gebruik elke combinatie maar één keer.")
            elif botst:
                st.error(f"{', '.join(botst)} is ná de teldatum geproduceerd en staat al in de batchlog. "
                         "Laat die uit de telling, of kies een latere teldatum.")
            elif ontbreekt and not st.session_state.get("telling_toch"):
                st.session_state["telling_toch"] = True
                st.warning(f"Geen telling voor {', '.join(ontbreekt)}. Die smaak telt dan als 0 flessen. "
                           "Klik nog een keer op Telling opslaan als dat klopt.")
            else:
                st.session_state.pop("telling_toch", None)
                sku_van = {v: k for k, v in NAAM.items()}
                productie_codes = set(batches.loc[~batches["is_beginvoorraad"].astype(bool), "code"])
                codes = set()
                for r in t.itertuples():
                    code = logica.batchcode(r.smaak, r.batch)
                    codes.add(code)
                    totaal = int(r.klaar) + int(r.bijna_klaar)
                    velden = {"sku": sku_van[r.smaak], "aantal": totaal, "productiedatum": teldatum,
                              "tht": r.tht if pd.notna(r.tht) else None, "status": "vrijgegeven",
                              "is_beginvoorraad": True, "notitie": f"Voorraadtelling {teldatum:%d-%m-%Y}"}
                    hit = batches[batches["code"] == code]
                    if hit.empty:
                        db.voeg_toe("batches", {"code": code, **velden})
                    elif bool(hit.iloc[0]["is_beginvoorraad"]):
                        db.wijzig("batches", int(hit.iloc[0]["id"]), velden)
                    elif totaal:  # gelogde productie van vóór de teldatum telt als 0: getelde flessen als correctie erbij
                        db.voeg_toe("voorraad_mutaties", {"datum": teldatum, "sku": velden["sku"], "batch_code": code,
                                                          "aantal": totaal, "reden": "correctie",
                                                          "notitie": f"Voorraadtelling {teldatum:%d-%m-%Y}"})
                # 'Bijna klaar' van de vorige telling vervangen door deze telling
                weg = set()
                for r in (OPEN_AFWERKING.itertuples() if not OPEN_AFWERKING.empty else []):
                    if r.batch_code not in productie_codes or r.batch_code in codes:
                        db.verwijder("afwerking", int(r.id))
                        weg.add(int(r.id))
                # Vorige telling en START-batches die niet meer geteld zijn: weg (wijzigingen staan in de audittrail).
                # Wordt er nog naar verwezen (mutaties, afgeronde afwerking), dan op 0 zetten.
                verwezen = set(mutaties["batch_code"].dropna()) | (
                    set(AFWERKING.loc[~AFWERKING["id"].isin(weg), "batch_code"].dropna()) if not AFWERKING.empty else set())
                for r in batches[batches["is_beginvoorraad"].astype(bool)].itertuples():
                    if r.code not in codes:
                        if r.code in verwezen:
                            db.wijzig("batches", int(r.id), {"aantal": 0})
                        else:
                            db.verwijder("batches", int(r.id))
                for r in t[t["bijna_klaar"] > 0].itertuples():
                    db.voeg_toe("afwerking", {"datum": teldatum, "sku": sku_van[r.smaak],
                                              "batch_code": logica.batchcode(r.smaak, r.batch),
                                              "aantal": int(r.bijna_klaar), "redenen": list(r.mist or []) or ["Anders"],
                                              "afgerond": False, "notitie": f"Voorraadtelling {teldatum:%d-%m-%Y}"})
                db.upsert("instellingen", {"sleutel": "startdatum_voorraad", "waarde": teldatum.isoformat()})
                ververs()
                st.session_state["flash"] = ("success", f"Telling opgeslagen: {int(t['klaar'].sum())} klaar en "
                                                        f"{int(t['bijna_klaar'].sum())} bijna klaar. Verkopen tellen vanaf "
                                                        f"{teldatum + timedelta(days=1):%d-%m-%Y}.")
                st.rerun()
    if (TOEWIJZING["batch"] == "ONBEKEND").any():
        st.warning("Er zijn verkopen waarvoor geen voorraad was. Voer de ontbrekende batch in onder Productie, "
                   "of corrigeer de voorraad hieronder.")

    st.subheader("🛠️ Bijna klaar")
    st.caption("Flessen die gevuld zijn maar nog niet verkoopklaar (sticker, dop, …). Ze tellen mee in de voorraad, "
               "maar staan apart als 'bijna klaar'. Klaar? Vul in hoeveel en klik op Afgewerkt.")
    if OPEN_AFWERKING.empty:
        st.success("Alles is verkoopklaar.", icon="✅")
    else:
        for r in OPEN_AFWERKING.sort_values("datum").itertuples():
            c = st.columns([3, 4, 2, 2])
            c[0].markdown(f"**{int(r.aantal)}× {NAAM.get(r.sku, r.sku)}**"
                          + (f"  \n<span style='opacity:.7'>batch {r.batch_code}</span>" if r.batch_code else ""),
                          unsafe_allow_html=True)
            c[1].markdown("mist: " + ", ".join(x.lower() for x in (r.redenen or [])) +
                          (f"  \n<span style='opacity:.7'>{r.notitie}</span>" if r.notitie else ""), unsafe_allow_html=True)
            n = c[2].number_input("Aantal afgewerkt", 1, int(r.aantal), int(r.aantal), key=f"af_n_{r.id}",
                                  label_visibility="collapsed")
            if c[3].button("Afgewerkt ✓", key=f"af_{r.id}"):
                rest = int(r.aantal) - int(n)
                db.wijzig("afwerking", int(r.id), {"aantal": rest} if rest > 0 else
                          {"aantal": 0, "afgerond": True, "afgerond_op": date.today()})
                ververs()
                st.rerun()

    with st.form("afwerking_nieuw", clear_on_submit=True):
        st.markdown("**Flessen als 'bijna klaar' markeren**")
        c = st.columns([2, 1, 2, 4])
        sku = c[0].selectbox("Smaak", producten["sku"], format_func=NAAM.get, key="af_sku")
        aantal = c[1].number_input("Aantal", min_value=1, step=1, value=1, key="af_aantal")
        batch = c[2].selectbox("Batch (optioneel)", [""] + list(batches.loc[batches["sku"] == sku, "code"]), key="af_batch")
        redenen = c[3].multiselect("Wat mist er nog?", REDENEN, default=["Sticker voorkant"])
        notitie = st.text_input("Notitie (optioneel)", key="af_notitie", placeholder="bijv. doppen besteld, komen vrijdag")
        if st.form_submit_button("Opslaan", type="primary"):
            if not redenen:
                st.error("Kies minstens één reden.")
            else:
                db.voeg_toe("afwerking", {"datum": date.today(), "sku": sku, "batch_code": batch or None,
                                          "aantal": int(aantal), "redenen": redenen, "notitie": notitie or None,
                                          "afgerond": False})
                ververs()
                st.rerun()

    st.subheader("Flessen eruit (of erbij) zonder factuur")
    st.caption("Proefflessen voor winkels, breuk, eigen gebruik, verkoop op een markt, of een telcorrectie.")
    with st.form("mutatie", clear_on_submit=True):
        c = st.columns([2, 2, 1, 2, 3])
        sku = c[0].selectbox("Smaak", producten["sku"], format_func=NAAM.get)
        reden = c[1].selectbox("Reden", ["proeffles", "breuk", "eigen gebruik", "event-verkoop", "correctie", "overig"])
        aantal = c[2].number_input("Aantal", step=1, value=1)
        batch = c[3].selectbox("Batch (optioneel)", [""] + list(batches.loc[batches["sku"] == sku, "code"]))
        notitie = c[4].text_input("Notitie", placeholder="bijv. proefronde Utrecht")
        relatie = st.text_input("Voor welke winkel? (bij proefflessen)", placeholder="bijv. Groenhart",
                                help="Zo zie je bij Retailers welke proefflessen tot een klant leidden.")
        st.caption("Bij 'correctie': positief = flessen erbij, negatief = flessen eraf. Bij andere redenen gaan ze er altijd af.")
        if st.form_submit_button("Opslaan", type="primary"):
            n = int(aantal) if reden == "correctie" else -abs(int(aantal))
            if n == 0:
                st.error("Aantal mag niet 0 zijn.")
            else:
                db.voeg_toe("voorraad_mutaties", {"datum": date.today(), "sku": sku, "batch_code": batch or None,
                                                  "aantal": n, "reden": reden, "notitie": notitie or None,
                                                  "relatie": relatie.strip() or None})
                ververs()
                st.rerun()

    if not mutaties.empty:
        m = mutaties.copy()
        m["smaak"] = m["sku"].map(NAAM)
        st.dataframe(m.sort_values("datum", ascending=False)[["datum", "smaak", "aantal", "reden", "batch_code", "notitie"]],
                     hide_index=True, use_container_width=True)
        tot = m[m["reden"] == "proeffles"]["aantal"].abs().sum()
        if tot:
            st.caption(f"Totaal weggegeven als proeffles: {tot:.0f} flessen (≈ {euro(tot * 3)} kostprijs).")


def pagina_sales():
    st.title("Sales")
    if REGELS.empty:
        st.info("Nog geen verkoopdata. Koppel Shopify en Moneybird (zie Instellingen).")
        return
    eerste = min(REGELS["datum"])
    c = st.columns([3, 2])
    periode = c[0].date_input("Periode", value=(max(eerste, date.today() - timedelta(days=365)), date.today()),
                              format="DD-MM-YYYY")
    if len(periode) != 2:
        st.stop()
    van, tot = periode
    groep = c[1].radio("Per", ["maand", "week"], horizontal=True)
    r = REGELS[(REGELS["datum"] >= van) & (REGELS["datum"] <= tot)]
    f = r[r["sku"].notna()].copy()
    f["smaak"] = f["sku"].map(NAAM)

    k = st.columns(4)
    k[0].metric("Omzet (excl. btw)", euro(r["omzet_excl"].sum()))
    k[1].metric("Flessen", int(f["aantal"].sum()))
    k[2].metric("Gem. prijs per fles", f"€ {f['omzet_excl'].sum() / max(f['aantal'].sum(), 1):.2f}")
    k[3].metric("Bestellingen", r["order_id"].nunique())

    def periode_van(d: date) -> date:
        return d.replace(day=1) if groep == "maand" else d - timedelta(days=d.weekday())

    c1, c2 = st.columns(2)
    per_kanaal = f.assign(p=f["datum"].map(periode_van)).groupby(["p", "kanaal"], as_index=False)["aantal"].sum()
    c1.plotly_chart(staaf_per_periode(per_kanaal, "aantal", "kanaal", KANAAL_KLEUR, "Flessen", per=groep,
                                      titel="Flessen per kanaal"), use_container_width=True)
    per_smaak = f.assign(p=f["datum"].map(periode_van)).groupby(["p", "smaak"], as_index=False)["aantal"].sum()
    c2.plotly_chart(staaf_per_periode(per_smaak, "aantal", "smaak", SKU_KLEUR, "Flessen", per=groep,
                                      titel="Flessen per smaak"), use_container_width=True)

    st.subheader("Per kanaal")
    tabel = f.pivot_table(index="kanaal", columns="smaak", values="aantal", aggfunc="sum", fill_value=0)
    tabel["Totaal flessen"] = tabel.sum(axis=1)
    tabel["Omzet"] = r.groupby("kanaal")["omzet_excl"].sum()
    tabel["Aandeel omzet"] = tabel["Omzet"] / tabel["Omzet"].sum() * 100
    st.dataframe(tabel, use_container_width=True, column_config={
        "Omzet": st.column_config.NumberColumn(format="€ %.0f"),
        "Aandeel omzet": st.column_config.ProgressColumn(format="%.0f%%", min_value=0, max_value=100)})

    niet = r[r["sku"].isna() & (r["omzet_excl"] != 0) & ~r["omschrijving"].isin(["Verzending", "Afhalen"])]
    if not niet.empty:
        with st.expander(f"{len(niet)} factuur-/orderregels zonder smaak (verzendkosten, proefpakketten, …)"):
            st.dataframe(niet[["datum", "klant", "omschrijving", "aantal", "omzet_excl"]], hide_index=True, use_container_width=True)
            st.caption("Staat hier een fles tussen? Voeg een zoekwoord toe bij Instellingen → Producten.")

    st.subheader("🔁 Terugkerende webshopklanten")
    wk = logica.webshop_klanten(REGELS)
    if not wk:
        st.info("Hiervoor heeft de cockpit de kolom **Email** uit de Shopify-export nodig. Upload de export gewoon "
                "volledig: de cockpit maakt van elk e-mailadres een versleutelde code en bewaart géén namen of e-mailadressen. "
                "Zo zie je wie terugkomt, zonder persoonsgegevens op te slaan.")
        return
    k = st.columns(4)
    k[0].metric("Webshopklanten", wk["klanten"])
    k[1].metric("Bestelt vaker dan 1×", f"{wk['pct_terugkerend']:.0f}%", f"{wk['terugkerend']} klanten", delta_color="off")
    k[2].metric("Tijd tot 2e bestelling", f"{wk['dagen_tot_2e']:.0f} dagen" if wk["dagen_tot_2e"] else "—",
                help="Mediaan: de helft van de terugkerende klanten bestelt binnen zoveel dagen opnieuw.")
    k[3].metric("Omzet uit herhaalorders", f"{wk['omzet_herhaal_pct']:.0f}%")
    c1, c2 = st.columns(2)
    vd = wk["verdeling"].rename(index={5: "5+"}).reset_index()
    vd.columns = ["orders", "klanten"]
    vd["orders"] = vd["orders"].astype(str)
    fig = px.bar(vd, x="orders", y="klanten", title="Aantal bestellingen per klant",
                 labels={"orders": "Bestellingen", "klanten": "Klanten"}, color_discrete_sequence=["#5B0A63"])
    fig.update_layout(height=300)
    c1.plotly_chart(fig, use_container_width=True)
    nm = wk["nieuw_per_maand"].reset_index()
    nm.columns = ["maand", "nieuwe klanten"]
    fig = px.bar(nm, x="maand", y="nieuwe klanten", title="Nieuwe klanten per maand", labels={"maand": ""},
                 color_discrete_sequence=["#C4161C"])
    fig.update_layout(height=300)
    c2.plotly_chart(fig, use_container_width=True)
    if not wk["cohort"].empty:
        st.dataframe(wk["cohort"], hide_index=True, use_container_width=True, column_config={
            "maand": st.column_config.DateColumn("Eerste bestelling in", format="MMM YYYY"),
            "nieuwe_klanten": "Nieuwe klanten",
            "terug_binnen_90": st.column_config.ProgressColumn("Binnen 90 dagen terug", format="percent",
                                                               min_value=0, max_value=1)})
        st.caption("Per maand van eerste bestelling: welk deel binnen 90 dagen opnieuw bestelde. "
                   "Stijgt dit na je socials-push, dan trek je de goede klanten aan.")
    if len(wk["pack_terug"]) == 2:
        st.caption(f"Eerste order een pack: {wk['pack_terug'][True] * 100:.0f}% komt terug · "
                   f"losse flessen: {wk['pack_terug'][False] * 100:.0f}%.")


def pagina_retailers():
    st.title("Retailers")
    ro = logica.retailer_overzicht(FLESSEN)
    if ro.empty:
        st.info("Nog geen verkopen aan retailers gevonden.")
        return
    k = st.columns(4)
    k[0].metric("Verkooppunten", len(ro))
    k[1].metric("Herbestelling verwacht", int(ro["signaal"].str.startswith("🔔").sum()))
    k[2].metric("Nog geen 2e bestelling", int(ro["signaal"].str.startswith("👋").sum()))
    nieuw = ro[ro["eerste"] >= date.today() - timedelta(days=90)]
    k[3].metric("Nieuw (90 dagen)", len(nieuw))

    gz = logica.retailer_gezondheid(FLESSEN, producten)
    ro = ro.merge(gz[["klant", "rotatie_week", "trend", "verwacht", "dagen_tot_verwacht", "gem_order", "tip"]],
                  on="klant", how="left")

    st.subheader("📞 Deze week benaderen")
    bel = ro[(ro["dagen_tot_verwacht"].notna() & (ro["dagen_tot_verwacht"] <= 7)) | ro["signaal"].str.startswith("👋")]
    if bel.empty:
        st.caption("Niemand die deze week een herbestelling nodig heeft.")
    else:
        for r in bel.sort_values("dagen_tot_verwacht", na_position="last").itertuples():
            wanneer = ("nog geen 2e bestelling" if pd.isna(r.dagen_tot_verwacht) else
                       f"{-r.dagen_tot_verwacht:.0f} dagen over tijd" if r.dagen_tot_verwacht < 0 else
                       "vandaag" if r.dagen_tot_verwacht == 0 else "morgen" if r.dagen_tot_verwacht == 1 else
                       f"over {r.dagen_tot_verwacht:.0f} dagen")
            st.markdown(f"**{r.klant}** · {wanneer} · bestelt meestal ~{r.gem_order:.0f} flessen"
                        + (f"  \n💡 {r.tip}" if r.tip else ""))

    st.subheader("Alle verkooppunten")
    filter_ = st.segmented_control("Toon", ["Alle", "🔔 Herbestelling verwacht", "👋 Nog geen 2e bestelling", "🆕 Nieuw"],
                                   default="Alle")
    zicht = ro if filter_ in (None, "Alle") else ro[ro["signaal"] == filter_]
    smaakkolommen = {f"_{s}": NAAM[s] for s in producten["sku"] if f"_{s}" in zicht}
    zicht = zicht.rename(columns=smaakkolommen).sort_values(["signaal", "dagen_sinds"], ascending=[True, False])
    st.dataframe(zicht[["klant", "kanaal", "signaal", "trend", "rotatie_week", "laatste", "verwacht", "ritme_dagen",
                        "bestellingen", "flessen", *smaakkolommen.values(), "omzet", "tip"]],
                 hide_index=True, use_container_width=True, column_config={
                     "klant": "Klant", "kanaal": "Kanaal", "signaal": "Status", "trend": "Trend",
                     "rotatie_week": st.column_config.NumberColumn("Verkoopt/week", format="%.1f",
                                                                   help="Flessen per week die de winkel doorverkoopt "
                                                                        "(order ÷ tijd tot de volgende order)"),
                     "laatste": "Laatste bestelling", "verwacht": "Volgende verwacht",
                     "ritme_dagen": "Bestelt elke … dagen", "bestellingen": "Orders",
                     "flessen": "Flessen", "omzet": st.column_config.NumberColumn("Omzet", format="€ %.0f"),
                     "tip": "Tip"})
    st.caption("Trend: doorverkoop van de laatste 2 orders t.o.v. de orders daarvoor (vanaf 4 orders).")

    st.subheader("🧪 Proefflessen → klant")
    pc = logica.proefflessen_conversie(mutaties, REGELS, float(producten["kostprijs"].astype(float).mean()))
    if pc.empty:
        st.caption("Geef je proefflessen weg? Registreer ze bij Voorraad → 'Flessen eruit', met reden *proeffles* en de "
                   "naam van de winkel. Dan zie je hier welke winkels klant werden.")
    else:
        nieuw_ = pc[pc["status"] != "🔁 bestaande klant"]
        k = st.columns(4)
        k[0].metric("Winkels met proefflessen", len(nieuw_))
        k[1].metric("Klant geworden", f"{(nieuw_['status'] == '✅ klant geworden').mean() * 100:.0f}%" if len(nieuw_) else "—")
        dagen = nieuw_["dagen_tot_order"].dropna()
        k[2].metric("Dagen tot eerste order", f"{dagen.median():.0f}" if len(dagen) else "—")
        k[3].metric("Kosten per nieuwe klant",
                    euro(nieuw_["kosten"].sum() / max((nieuw_["status"] == "✅ klant geworden").sum(), 1)))
        st.dataframe(pc.drop(columns=["klantnaam"]), hide_index=True, use_container_width=True, column_config={
            "relatie": "Winkel", "sample_datum": "Proeffles gegeven", "proefflessen": "Flessen",
            "kosten": st.column_config.NumberColumn("Kostprijs", format="€ %.2f"), "status": "Status",
            "eerste_order": "Eerste order", "dagen_tot_order": "Na … dagen",
            "omzet_sindsdien": st.column_config.NumberColumn("Omzet sindsdien", format="€ %.0f")})
        st.caption("De cockpit koppelt op naam: 'Groenhart' matcht de Moneybird-klant 'Groenhart Delicatessen'.")

    st.subheader("Laatste bestellingen")
    b2b = REGELS[REGELS["kanaal"].isin(["retailer", "groothandel"])]
    laatste = b2b.groupby(["order_id", "klant"], as_index=False).agg(
        datum=("datum", "min"), flessen=("aantal", lambda s: s[b2b.loc[s.index, "sku"].notna()].sum()),
        omzet=("omzet_excl", "sum")).sort_values("datum", ascending=False).head(15)
    st.dataframe(laatste[["datum", "klant", "order_id", "flessen", "omzet"]], hide_index=True, use_container_width=True,
                 column_config={"omzet": st.column_config.NumberColumn("Omzet", format="€ %.2f"), "order_id": "Factuur"})


def pagina_marges():
    st.title("Marges")
    st.caption("Per fles: prijs (excl. btw) − kostprijs − betaalkosten/verzending. Kostprijs en fees pas je aan bij Instellingen.")
    jaar = st.radio("Periode", ["Laatste 12 maanden", "Dit jaar", "Alles"], horizontal=True)
    vanaf = {"Laatste 12 maanden": date.today() - timedelta(days=365), "Dit jaar": date(date.today().year, 1, 1),
             "Alles": date(2000, 1, 1)}[jaar]
    m = logica.marges(REGELS[REGELS["datum"] >= vanaf], producten, INST)
    if m.empty:
        st.info("Nog geen verkopen in deze periode.")
        return
    overhead = float(KOSTEN.loc[(KOSTEN["datum"] >= vanaf) & ~KOSTEN["categorie"].isin(logica.CATEGORIEEN_PRODUCT + ["Verzending"]),
                                "bedrag_excl"].sum()) if not KOSTEN.empty else 0.0
    k = st.columns(4)
    k[0].metric("Omzet", euro(m["omzet"].sum()))
    k[1].metric("Brutomarge", euro(m["marge"].sum()))
    k[2].metric("Marge %", f"{m['marge'].sum() / m['omzet'].sum() * 100:.0f}%")
    k[3].metric("Na overige kosten", euro(m["marge"].sum() - overhead),
                help=f"Brutomarge min overhead uit Kosten ({euro(overhead)}): marketing, software, overig. "
                     "Productkosten zitten al in de kostprijs per fles, verzending al in de pakketkosten.")

    fig = px.bar(m, x="kanaal", y=["kostprijs", "fees_verzending", "marge"],
                 color_discrete_map={"kostprijs": "#D8CFC4", "fees_verzending": "#B5A642", "marge": "#5B0A63"},
                 labels={"value": "€", "kanaal": "", "variable": ""}, title="Waar de omzet heen gaat")
    fig.update_layout(height=340, legend_title_text="")
    st.plotly_chart(fig, use_container_width=True)

    st.dataframe(m, hide_index=True, use_container_width=True, column_config={
        "kanaal": "Kanaal", "flessen": st.column_config.NumberColumn("Flessen", format="%d"),
        "omzet": st.column_config.NumberColumn("Omzet", format="€ %.0f"),
        "kostprijs": st.column_config.NumberColumn("Kostprijs", format="€ %.0f"),
        "fees_verzending": st.column_config.NumberColumn("Fees/verzending", format="€ %.0f"),
        "marge": st.column_config.NumberColumn("Marge", format="€ %.0f"),
        "marge_pct": st.column_config.NumberColumn("Marge %", format="%.0f%%"),
        "prijs_per_fles": st.column_config.NumberColumn("Prijs/fles", format="€ %.2f"),
        "marge_per_fles": st.column_config.NumberColumn("Marge/fles", format="€ %.2f")})

    st.subheader("Per klant")
    kost = dict(zip(producten["sku"], producten["kostprijs"].astype(float)))
    pk = FLESSEN[(FLESSEN["datum"] >= vanaf) & FLESSEN["kanaal"].isin(["retailer", "groothandel", "zakelijk"])].copy()
    if not pk.empty:
        pk["kost"] = pk["sku"].map(kost) * pk["aantal"]
        pk = pk.groupby(["klant", "kanaal"], as_index=False).agg(
            flessen=("aantal", "sum"), omzet=("omzet_excl", "sum"), kost=("kost", "sum"))
        pk["prijs_per_fles"] = pk["omzet"] / pk["flessen"]
        pk["afspraak"] = pk["klant"].map(afspraak_voor)
        pk["marge_per_fles"] = (pk["omzet"] - pk["kost"]) / pk["flessen"]
        pk["marge"] = pk["omzet"] - pk["kost"]
        st.dataframe(pk.drop(columns="kost").sort_values("marge", ascending=False), hide_index=True,
                     use_container_width=True, column_config={
                         "klant": "Klant", "kanaal": "Kanaal", "flessen": st.column_config.NumberColumn("Flessen", format="%d"),
                         "omzet": st.column_config.NumberColumn("Omzet", format="€ %.0f"),
                         "prijs_per_fles": st.column_config.NumberColumn("Gefactureerd/fles", format="€ %.2f"),
                         "afspraak": st.column_config.NumberColumn("Afgesproken/fles", format="€ %.2f"),
                         "marge_per_fles": st.column_config.NumberColumn("Marge/fles", format="€ %.2f"),
                         "marge": st.column_config.NumberColumn("Marge", format="€ %.0f")})
        st.caption("Gefactureerd = gemiddelde over alle facturen in de periode. Prijsafspraken pas je aan bij Instellingen.")

    st.subheader("Wat als de kostprijs daalt?")
    huidig = round(float(producten["kostprijs"].astype(float).mean()), 2)
    st.caption(f"Rekent dezelfde verkopen opnieuw door met een andere kostprijs (nu € {huidig:.2f}).".replace(".", ",", 1)
               + " Prijs, fees en verzending blijven gelijk; de cijfers bovenaan veranderen niet.")
    nieuw = st.slider("Kostprijs per fles", 0.5, max(5.0, huidig + 1), huidig, 0.05, format="€ %.2f")
    sim = m.copy()
    sim["marge_per_fles_nieuw"] = sim["prijs_per_fles"] - nieuw - sim["fees_verzending"] / sim["flessen"].clip(lower=1)
    sim["extra_marge"] = (sim["marge_per_fles_nieuw"] - sim["marge_per_fles"]) * sim["flessen"]
    st.dataframe(sim[["kanaal", "marge_per_fles", "marge_per_fles_nieuw", "extra_marge"]], hide_index=True,
                 use_container_width=True, column_config={
                     "marge_per_fles": st.column_config.NumberColumn("Marge/fles nu", format="€ %.2f"),
                     "marge_per_fles_nieuw": st.column_config.NumberColumn("Marge/fles nieuw", format="€ %.2f"),
                     "extra_marge": st.column_config.NumberColumn("Extra marge over periode", format="€ %.0f")})


def pagina_kosten():
    st.title("Kosten")
    st.caption("Inkoopfacturen en andere kosten, excl. btw. Productkosten (ingrediënten, flessen, doppen, etiketten, dozen) "
               "bepalen je echte kostprijs per fles; de rest is overhead. DHL-labels (via de Shopify-rekening) zet je onder "
               "Verzending: die tellen niet mee in 'Na overige kosten', want Marges rekent al pakketkosten per order. "
               "Shopify Payments-fees niet invoeren: die zitten al in de fee-instelling.")

    with st.form("kosten_toevoegen", clear_on_submit=True):
        st.markdown("**➕ Inkoopfactuur toevoegen**")
        c = st.columns(3)
        datum = c[0].date_input("Factuurdatum", date.today(), format="DD-MM-YYYY")
        leverancier = c[1].text_input("Leverancier")
        categorie = c[2].selectbox("Categorie", logica.CATEGORIEEN)
        c = st.columns(3)
        bedrag = c[0].number_input("Bedrag excl. btw (€)", min_value=0.0, step=1.0, format="%.2f")
        btw = c[1].selectbox("Btw", [21, 9, 0], format_func=lambda x: f"{x}%")
        factuurnummer = c[2].text_input("Factuurnummer (optioneel)")
        c = st.columns([3, 2])
        omschrijving = c[0].text_input("Omschrijving", placeholder="bijv. 500 flessen 250 ml, 1000 doppen")
        prod_codes = list(batches.loc[~batches["is_beginvoorraad"].astype(bool), "code"])
        voor_batch = c[1].selectbox("Voor batch (optioneel)", [""] + prod_codes,
                                    help="Ingrediënten voor één batch? Kies hem, dan zie je de kostprijs per batch. "
                                         "Leeg = algemeen (verdeeld over alle flessen).")
        if st.form_submit_button("Opslaan", type="primary"):
            if bedrag <= 0:
                st.error("Vul een bedrag in.")
            else:
                db.voeg_toe("kosten", {"datum": datum, "leverancier": leverancier.strip(), "categorie": categorie,
                                       "bedrag_excl": round(bedrag, 2), "btw_pct": btw,
                                       "factuurnummer": factuurnummer.strip(), "omschrijving": omschrijving.strip(),
                                       "batch_code": voor_batch or None})
                ververs()
                st.success(f"Opgeslagen: {euro(bedrag)} bij {leverancier or 'onbekende leverancier'}.")
                st.rerun()

    if KOSTEN.empty:
        st.info("Nog geen kosten ingevoerd.")
        return

    periode = st.radio("Periode", ["Laatste 12 maanden", "Dit jaar", "Alles"], horizontal=True, key="kosten_periode")
    vanaf = {"Laatste 12 maanden": date.today() - timedelta(days=365), "Dit jaar": date(date.today().year, 1, 1),
             "Alles": date(2000, 1, 1)}[periode]
    r = logica.kostprijs_uit_inkoop(KOSTEN, batches, FLESSEN, vanaf, date.today())
    k = st.columns(4)
    k[0].metric("Productkosten", euro(r["product"]))
    k[1].metric("Overige kosten", euro(r["overig"]))
    per_fles = r["per_geproduceerde_fles"] or r["per_verkochte_fles"]
    k[2].metric("Inkoop per fles", f"€ {per_fles:.2f}".replace(".", ",") if per_fles else "—",
                help="Productkosten gedeeld door geproduceerde flessen (batches in de periode). "
                     "Zijn er nog geen batches gelogd, dan gedeeld door verkochte flessen.")
    k[3].metric("Huidige kostprijs (instelling)", f"€ {producten['kostprijs'].astype(float).mean():.2f}".replace(".", ","))
    if r["per_geproduceerde_fles"] is None and r["verkocht"]:
        st.caption(f"Nog geen productiebatches in deze periode, dus gedeeld door {r['verkocht']:.0f} verkochte flessen. "
                   "Dat is een benadering: voorraad die je inkoopt maar nog niet verkocht hebt, telt nu mee.")
    if per_fles and st.button(f"Gebruik € {per_fles:.2f} als kostprijs voor alle smaken".replace(".", ",")):
        for sku in producten["sku"]:
            db.wijzig("products", sku, {"kostprijs": round(per_fles, 2)})
        ververs()
        st.rerun()

    per = KOSTEN[KOSTEN["datum"] >= vanaf].copy()
    if not per.empty:
        per["p"] = per["datum"].map(lambda d: d.replace(day=1))
        st.plotly_chart(staaf_per_periode(per.groupby(["p", "categorie"], as_index=False)["bedrag_excl"].sum(),
                                          "bedrag_excl", "categorie", None, "€ excl. btw", titel="Kosten per maand",
                                          euro_totaal=True), use_container_width=True)
        st.dataframe(per.groupby("categorie", as_index=False)["bedrag_excl"].sum().sort_values("bedrag_excl", ascending=False),
                     hide_index=True, use_container_width=True, column_config={
                         "categorie": "Categorie", "bedrag_excl": st.column_config.NumberColumn("Totaal excl. btw", format="€ %.2f")})

    st.subheader("Alle kosten")
    st.caption("Pas cellen aan of vink 'Verwijderen' aan en klik op Opslaan.")
    tabel = KOSTEN.sort_values("datum", ascending=False)[
        ["id", "datum", "leverancier", "categorie", "omschrijving", "factuurnummer", "bedrag_excl", "btw_pct",
         "batch_code"]].copy()
    tabel["batch_code"] = tabel["batch_code"].fillna("")
    tabel["verwijderen"] = False
    bewerkt = st.data_editor(tabel, hide_index=True, use_container_width=True, disabled=["id"], key="kosten_editor",
                             column_config={
                                 "id": None, "datum": st.column_config.DateColumn("Datum", format="DD-MM-YYYY"),
                                 "leverancier": "Leverancier",
                                 "categorie": st.column_config.SelectboxColumn("Categorie", options=logica.CATEGORIEEN),
                                 "omschrijving": "Omschrijving", "factuurnummer": "Factuurnr.",
                                 "bedrag_excl": st.column_config.NumberColumn("Excl. btw", format="€ %.2f", min_value=0),
                                 "btw_pct": st.column_config.NumberColumn("Btw %", format="%d%%"),
                                 "batch_code": st.column_config.SelectboxColumn(
                                     "Batch", options=[""] + list(batches.loc[~batches["is_beginvoorraad"].astype(bool), "code"])),
                                 "verwijderen": st.column_config.CheckboxColumn("Verwijderen")})
    if st.button("Opslaan", key="kosten_opslaan"):
        oud = tabel.set_index("id")
        for rij in bewerkt.to_dict("records"):
            if rij["verwijderen"]:
                db.verwijder("kosten", rij["id"])
                continue
            velden = {k: rij[k] for k in ["datum", "leverancier", "categorie", "omschrijving", "factuurnummer",
                                          "bedrag_excl", "btw_pct", "batch_code"]}
            velden["batch_code"] = velden["batch_code"] or None
            if any(str(velden[k]) != str(oud.loc[rij["id"], k]) for k in velden):
                db.wijzig("kosten", rij["id"], velden)
        ververs()
        st.rerun()
    st.download_button("⬇️ Download kosten (CSV)", KOSTEN.to_csv(index=False, sep=";").encode(), file_name="kosten.csv")

    st.subheader("Kostprijs per batch")
    kb = logica.kosten_per_batch(KOSTEN, batches)
    if kb.empty:
        st.caption("Verschijnt zodra je productiebatches logt (Productie & batchlog).")
    else:
        kb["smaak"] = kb["sku"].map(NAAM)
        st.dataframe(kb[["code", "smaak", "productiedatum", "aantal", "direct", "direct_per_fles", "algemeen_per_fles",
                         "kostprijs_per_fles"]], hide_index=True, use_container_width=True,
                     column_config={
                         "code": "Batch", "smaak": "Smaak", "productiedatum": "Geproduceerd", "aantal": "Flessen",
                         "direct": st.column_config.NumberColumn("Kosten voor deze batch", format="€ %.2f"),
                         "direct_per_fles": st.column_config.NumberColumn("Batch/fles", format="€ %.2f"),
                         "algemeen_per_fles": st.column_config.NumberColumn("+ Algemeen/fles", format="€ %.2f",
                                                                            help="Productkosten zonder batch (flessen, doppen, "
                                                                                 "etiketten), verdeeld over alle geproduceerde flessen"),
                         "kostprijs_per_fles": st.column_config.NumberColumn("Kostprijs/fles", format="€ %.2f")})
        st.caption("Koppel ingrediënten-facturen aan een batch (formulier hierboven) om de verschillen tussen batches te zien.")


def pagina_planning():
    st.title("Productieplanning")
    st.caption("Op basis van de verkoopsnelheid (laatste 8 weken) en je voorraad: wanneer is elke smaak op, wanneer moet je "
               "produceren, en hoeveel kun je maken zonder dat het over de THT gaat.")
    with st.expander("⚙️ Uitgangspunten"):
        c = st.columns(3)
        buffer = c[0].number_input("Buffer (weken voorraad die er altijd moet zijn)", 0.0, 12.0,
                                   float(INST.get("planning_buffer_weken", 2)), 0.5)
        doorloop = c[1].number_input("Doorlooptijd productie (dagen, incl. stickeren)", 0, 60,
                                     int(INST.get("planning_doorlooptijd_dagen", 7)))
        dekking = c[2].number_input("Batch moet … weken verkoop dekken", 2, 52, int(INST.get("planning_dekking_weken", 12)))
        mat_marge = st.number_input("Veiligheidsmarge verpakkingsmateriaal (weken voorraad bij levering)", 0.0, 12.0,
                                    float(INST.get("materiaal_marge_weken", 3)), 0.5)
        if st.button("Opslaan", key="planning_opslaan"):
            for k_, v_ in [("planning_buffer_weken", buffer), ("planning_doorlooptijd_dagen", doorloop),
                           ("planning_dekking_weken", dekking), ("materiaal_marge_weken", mat_marge)]:
                db.upsert("instellingen", {"sleutel": k_, "waarde": v_})
            ververs()
            st.rerun()
    pl = logica.productieplanning(VOORRAAD, SNELHEID, producten, batches, INST)
    cols = st.columns(len(pl))
    for col, r in zip(cols, pl.itertuples()):
        with col:
            st.markdown(f"**{r.smaak}** · {r.status}")
            if r.per_week:
                st.metric("Op voorraad", f"{r.voorraad:.0f} flessen")
                st.markdown(f"Genoeg voor **~{r.weken_voorraad:.1f} weken** ({r.per_week:.0f}/week)  \nOp rond **{r.op_datum:%d-%m}**  \n"
                            + ("Produceren: **zo snel mogelijk**  \n" if r.produceren_voor <= date.today()
                               else f"Produceren vóór **{r.produceren_voor:%d-%m-%Y}**  \n")
                            + f"Advies: batch van **~{r.advies_batch:.0f} flessen**")
                if r.max_batch_tht is not None and r.max_batch_tht < r.per_week * float(INST.get("planning_dekking_weken", 12)):
                    st.caption(f"Begrensd door THT: meer dan ~{r.max_batch_tht:.0f} verkoop je niet op tijd.")
            else:
                st.caption(r.status)
    gz = logica.retailer_gezondheid(FLESSEN, producten)
    if not gz.empty:
        komend = gz[gz["dagen_tot_verwacht"].notna() & (gz["dagen_tot_verwacht"] <= 28)]
        if not komend.empty:
            st.info(f"De komende 4 weken verwacht je {len(komend)} herbestellingen van winkels, samen ~"
                    f"{komend['gem_order'].sum():.0f} flessen ({', '.join(komend['klant'])}).", icon="🏪")
    st.caption("Zit er een grote order of event aan te komen? Dan gaat het sneller dan de prognose.")

    st.subheader("📦 Verpakkingsmaterialen")
    marge = float(INST.get("materiaal_marge_weken", 3))
    st.caption(f"Bestel uiterlijk zo dat de levering binnen is terwijl je nog {marge:.0f} weken voorraad hebt "
               "(veiligheidsmarge, aan te passen bij ⚙️ Uitgangspunten bovenaan). Elke productiebatch die je logt, gaat "
               "automatisch van de voorraad af; dozen en tape gaan af per order (webshop uit de Shopify-export, retailers "
               "uit Moneybird). Upload je de Shopify-export maandelijks, dan loopt het webshopverbruik tot dan achter.")
    ms = materiaal_status()
    if not ms.empty:
        st.dataframe(ms[["naam", "status", "bestel_voor", "voorraad", "besteld", "besteld_op", "verwacht", "weken", "per_week", "bestelpunt",
                         "nodig_volgende_batch", "bestelgrootte"]], hide_index=True, use_container_width=True, column_config={
            "naam": "Materiaal", "voorraad": st.column_config.NumberColumn("Op voorraad (nu)", format="%d"),
            "per_week": st.column_config.NumberColumn("Verbruik/week", format="%.0f"),
            "weken": st.column_config.NumberColumn("Genoeg voor (weken)", format="%.1f"),
            "bestelpunt": st.column_config.NumberColumn("Bestellen bij", format="%d",
                                                        help="Verbruik tijdens levertijd + veiligheidsmarge"),
            "bestel_voor": st.column_config.DateColumn("Bestellen vóór", format="DD-MM-YYYY"),
            "besteld": st.column_config.NumberColumn("Besteld", format="%d"),
            "besteld_op": st.column_config.DateColumn("Besteld op", format="DD-MM-YYYY"),
            "verwacht": st.column_config.DateColumn("Verwachte levering", format="DD-MM-YYYY"),
            "nodig_volgende_batch": st.column_config.NumberColumn("Nodig voor volgende batch", format="%d"),
            "bestelgrootte": st.column_config.NumberColumn("Gebruikelijke bestelling", format="%d"),
            "status": "Status"})
        c = st.columns([3, 2, 2, 2, 1])
        welk = c[0].selectbox("Materiaal", MATERIALEN["naam"], key="mat_ontv")
        richting = c[1].radio("Soort", ["Besteld", "Levering ontvangen", "Afboeken"], key="mat_richting",
                              label_visibility="collapsed",
                              help="Besteld: stopt de bestelreminder tot de levering. Levering ontvangen: telt het op "
                                   "en sluit de bestelling. Afboeken: bijv. kerstdoosjes gebruikt, of iets kapot.")
        n_ontv = c[2].number_input("Aantal", min_value=0, step=10, key="mat_n")
        besteld_op = c[3].date_input("Besteld op", date.today(), format="DD-MM-YYYY", key="mat_datum",
                                     disabled=richting != "Besteld", help="Alleen bij 'Besteld'. De verwachte levering "
                                                                         "is deze datum + de levertijd.")
        c[4].write("")
        if c[4].button("Boeken", key="mat_bij") and n_ontv:
            rij = MATERIALEN[MATERIALEN["naam"] == welk].iloc[0]
            if richting == "Besteld":
                db.wijzig("materialen", int(rij["id"]), {"besteld_aantal": n_ontv, "besteld_op": besteld_op})
            elif richting == "Levering ontvangen":
                db.wijzig("materialen", int(rij["id"]), {"voorraad": float(rij["voorraad"] or 0) + n_ontv,
                                                         "besteld_aantal": None, "besteld_op": None})
            else:
                db.wijzig("materialen", int(rij["id"]), {"voorraad": float(rij["voorraad"] or 0) - n_ontv})
            ververs()
            st.rerun()

    with st.expander("✏️ Materialen en telling" + (" (begin hier)" if MATERIALEN.empty else "")):
        st.caption("Eén regel per materiaal. 'Verbruik' bepaalt wanneer het van de voorraad afgaat. 'Smaak' alleen bij "
                   "smaakgebonden stickers. 'Per stuk': hoeveel er per fles/doos/pakket opgaat (tape: bijv. 0,02 rol per "
                   "pakket = 50 pakketten per rol). Na een nieuwe telling: pas 'Telling' en 'Geteld op' aan.")
        sku_van = {v: k for k, v in NAAM.items()}
        bew = MATERIALEN.copy()
        if bew.empty:
            def rij_(naam, verbruik="productie", sku=None, per=1.0):
                return {"naam": naam, "sku": sku, "per_fles": per, "voorraad": 0, "geteld_op": date.today(),
                        "levertijd_dagen": 12, "bestelgrootte": None, "verbruik": verbruik}
            bew = pd.DataFrame([
                rij_("Flessen"), rij_("Doppen"), *[rij_(f"Sticker {n}", sku=s_) for s_, n in NAAM.items()],
                rij_("Dozen retailers (12 flessen)", "retailer_12"), rij_("Dozen 1 fles (webshop)", "webshop_1"),
                rij_("Dozen 2 flessen (webshop)", "webshop_2"), rij_("Dozen 3 flessen (webshop)", "webshop_3"),
                rij_("Kerstdoosjes", "handmatig"), rij_("Tape (rollen)", "pakket", per=0.02)])
            bew["id"] = None
        bew["smaak"] = bew["sku"].map(lambda x: NAAM.get(x, "") if isinstance(x, str) else "")
        bew["geteld_op"] = pd.to_datetime(bew["geteld_op"]).dt.date
        bew["verwijderen"] = False
        bew["verbruik"] = bew["verbruik"].map(lambda v: logica.VERBRUIK.get(v, logica.VERBRUIK["productie"]))
        tab = st.data_editor(bew[["id", "naam", "verbruik", "smaak", "per_fles", "voorraad", "geteld_op", "levertijd_dagen",
                                  "bestelgrootte", "verwijderen"]], num_rows="dynamic", hide_index=True,
                             use_container_width=True, key="mat_editor", disabled=["id"], column_config={
                                 "id": None, "naam": st.column_config.TextColumn("Materiaal", required=True),
                                 "verbruik": st.column_config.SelectboxColumn("Verbruik", options=list(logica.VERBRUIK.values()),
                                                                              default=logica.VERBRUIK["productie"]),
                                 "smaak": st.column_config.SelectboxColumn("Smaak", options=["", *NAAM.values()]),
                                 "per_fles": st.column_config.NumberColumn("Per stuk", min_value=0.0, step=0.01, default=1),
                                 "voorraad": st.column_config.NumberColumn("Telling", min_value=0, step=1, default=0),
                                 "geteld_op": st.column_config.DateColumn("Geteld op", format="DD-MM-YYYY",
                                                                          default=date.today()),
                                 "levertijd_dagen": st.column_config.NumberColumn("Levertijd (dagen)", min_value=0, default=12),
                                 "bestelgrootte": st.column_config.NumberColumn("Gebruikelijke bestelling", min_value=0),
                                 "verwijderen": st.column_config.CheckboxColumn("Verwijderen")})
        if st.button("Materialen opslaan"):
            for r in tab.to_dict("records"):
                if not str(r.get("naam") or "").strip():
                    continue
                verbruik_van = {v: k for k, v in logica.VERBRUIK.items()}
                velden = {"naam": str(r["naam"]).strip(), "sku": sku_van.get(r.get("smaak") or "") or None,
                          "verbruik": verbruik_van.get(r.get("verbruik"), "productie"),
                          "per_fles": float(r.get("per_fles") or 1), "voorraad": float(r.get("voorraad") or 0),
                          "geteld_op": r.get("geteld_op") or date.today(),
                          "levertijd_dagen": int(r.get("levertijd_dagen") or 12),
                          "bestelgrootte": float(r["bestelgrootte"]) if pd.notna(r.get("bestelgrootte")) else None}
                if pd.isna(r.get("id")) or r.get("id") is None:
                    if not r.get("verwijderen"):
                        db.voeg_toe("materialen", velden)
                elif r.get("verwijderen"):
                    db.verwijder("materialen", int(r["id"]))
                else:
                    db.wijzig("materialen", int(r["id"]), velden)
            ververs()
            st.rerun()


def pagina_terugroepen():
    st.title("Terugroepen")
    st.caption("Kies een batch en zie wie er flessen uit kreeg. De cockpit rekent met FIFO (oudste batch eerst). "
               "Dat is een schatting, dus gebruik bij een echte terugroepactie de ruime lijst.")
    if B.empty:
        st.info("Nog geen batches.")
        return
    opties = B.sort_values("productiedatum", ascending=False)
    uitgeleverd = set(TOEWIJZING["batch"])
    standaard = next((i for i, c in enumerate(opties["code"]) if c in uitgeleverd), 0)
    code = st.selectbox("Batch", opties["code"], index=standaard,
                        format_func=lambda c: f"{c} · {NAAM[opties.set_index('code').loc[c, 'sku']]} · "
                                              f"{opties.set_index('code').loc[c, 'productiedatum']}")
    b = opties.set_index("code").loc[code]
    tw = TOEWIJZING[TOEWIJZING["batch"] == code]
    k = st.columns(4)
    k[0].metric("Geproduceerd", int(b["aantal"]))
    k[1].metric("Uitgeleverd", int(tw["aantal"].sum()))
    k[2].metric("Nog bij jou", int(b["resterend"]))
    marge = k[3].number_input("Marge (dagen)", 0, 120, 30,
                              help="De ruime lijst neemt iedereen mee die deze smaak kreeg vanaf de productiedatum "
                                   "tot dit aantal dagen nadat de batch (volgens FIFO) op was.")

    # Smal: FIFO-toewijzing. Ruim: alle leveringen van die smaak in het tijdvenster van de batch.
    begin = b["productiedatum"]
    eind = date.today() if b["resterend"] > 0 or tw.empty else max(tw["datum"]) + timedelta(days=int(marge))
    ruim = TOEWIJZING[(TOEWIJZING["sku"] == b["sku"]) & (TOEWIJZING["datum"] >= begin) & (TOEWIJZING["datum"] <= eind)
                      & (TOEWIJZING["kanaal"] != "eigen mutatie")]
    if ruim.empty:
        st.success("Uit deze batch is (volgens de cockpit) nog niets uitgeleverd.")
        return

    st.markdown(f"**Tijdvenster:** {begin.strftime('%d-%m-%Y')} t/m {eind.strftime('%d-%m-%Y')}")
    smal_klanten = set(tw["klant"])
    per_klant = ruim.groupby(["kanaal", "klant"], as_index=False).agg(
        flessen_smaak=("aantal", "sum"), eerste=("datum", "min"), laatste=("datum", "max"),
        facturen=("order_id", lambda s: ", ".join(sorted({str(x) for x in s if x}))))
    per_klant["uit_deze_batch_fifo"] = per_klant["klant"].map(tw.groupby("klant")["aantal"].sum()).fillna(0)
    per_klant["zekerheid"] = per_klant["klant"].map(lambda kl: "Waarschijnlijk (FIFO)" if kl in smal_klanten else "Mogelijk")
    alleen_fifo = st.toggle("Alleen klanten volgens FIFO tonen (smalle lijst)", value=False)
    if alleen_fifo:
        per_klant = per_klant[per_klant["klant"].isin(smal_klanten)]
    st.dataframe(per_klant.sort_values(["zekerheid", "flessen_smaak"], ascending=[False, False]), hide_index=True,
                 use_container_width=True, column_config={
                     "kanaal": "Kanaal", "klant": "Klant", "flessen_smaak": "Flessen van deze smaak in venster",
                     "uit_deze_batch_fifo": st.column_config.NumberColumn("Waarvan uit deze batch (FIFO)", format="%d"),
                     "eerste": "Eerste levering", "laatste": "Laatste levering", "facturen": "Facturen/orders",
                     "zekerheid": "Zekerheid"})
    st.caption(f"{len(per_klant)} klanten. Bij een echte terugroepactie: benader de hele ruime lijst.")
    st.download_button("⬇️ Download terugroeplijst (CSV)", per_klant.to_csv(index=False, sep=";").encode(),
                       file_name=f"terugroeplijst-{code}.csv")


def pagina_instellingen():
    st.title("Instellingen")

    st.subheader("Koppelingen")
    status = {
        "Opslag": f"✅ {db.naam}" if not DEMO else "🧪 Demo: lokaal bestand. Vul SUPABASE_SECRET_KEY in voor echte opslag.",
        "Shopify": "✅ API-koppeling" if geheim("SHOPIFY_SHOP") else "📥 via maandelijkse CSV-export (sidebar)",
        "Moneybird": "✅ ingesteld" if geheim("MONEYBIRD_TOKEN") else "— niet ingesteld",
    }
    for k, v in status.items():
        st.markdown(f"**{k}:** {v}")
    for m in MELDINGEN:
        st.caption(m)

    st.subheader("Producten")
    st.caption("Kostprijs per fles en de woorden waarmee de cockpit een smaak herkent in Shopify en Moneybird.")
    p = producten[["sku", "naam", "kostprijs", "zoekwoorden"]].copy()
    p["zoekwoorden"] = p["zoekwoorden"].map(", ".join)
    bewerkt = st.data_editor(p, hide_index=True, disabled=["sku"], use_container_width=True, column_config={
        "kostprijs": st.column_config.NumberColumn("Kostprijs (€)", format="€ %.2f", min_value=0.0, step=0.05)})
    if st.button("Producten opslaan"):
        for r in bewerkt.itertuples():
            db.wijzig("products", r.sku, {"naam": r.naam, "kostprijs": float(r.kostprijs),
                                          "zoekwoorden": [w.strip().lower() for w in r.zoekwoorden.split(",") if w.strip()]})
        ververs()
        st.rerun()

    st.subheader("Kanalen")
    st.caption("Moneybird-klanten zijn standaard 'retailer'. Zet hier groothandels, zakelijke klanten (geen winkel, bv. relatiegeschenken) en overige klanten. "
               "Een deel van de naam is genoeg ('Groothandel' matcht 'Groothandel B.V.').")
    k = st.data_editor(kanalen, hide_index=True, num_rows="dynamic", use_container_width=True, column_config={
        "contact_naam": "Klantnaam (of deel ervan)",
        "kanaal": st.column_config.SelectboxColumn("Kanaal", options=["retailer", "groothandel", "zakelijk", "overig"], required=True)})
    if st.button("Kanalen opslaan"):
        oud = set(kanalen["contact_naam"])
        nieuw = {r.contact_naam for r in k.itertuples() if r.contact_naam}
        for naam in oud - nieuw:
            db.verwijder("kanalen", naam)
        for r in k.itertuples():
            if r.contact_naam:
                db.upsert("kanalen", {"contact_naam": r.contact_naam, "kanaal": r.kanaal or "retailer"})
        ververs()
        st.rerun()

    st.subheader("Prijsafspraken")
    st.caption("Afgesproken prijs per fles (excl. btw) per klant. Een deel van de naam is genoeg. "
               "Wijkt een factuur meer dan 5 cent af, dan meldt het Overzicht dat.")
    pa = pd.DataFrame([{"klant": k, "prijs": float(v)} for k, v in (INST.get("prijsafspraken") or {}).items()],
                      columns=["klant", "prijs"])
    pa_bew = st.data_editor(pa, hide_index=True, num_rows="dynamic", use_container_width=True, key="prijs_editor",
                            column_config={"klant": "Klant (of deel van de naam)",
                                           "prijs": st.column_config.NumberColumn("Prijs/fles excl. btw", format="€ %.2f",
                                                                                  min_value=0.0, step=0.05)})
    if st.button("Prijsafspraken opslaan"):
        nieuw = {str(r["klant"]).strip().lower(): float(r["prijs"]) for r in pa_bew.to_dict("records")
                 if str(r.get("klant") or "").strip() and pd.notna(r.get("prijs"))}
        db.upsert("instellingen", {"sleutel": "prijsafspraken", "waarde": nieuw})
        ververs()
        st.rerun()

    st.subheader("Bundels")
    st.caption("Producten die uit meerdere flessen bestaan. Per bundel: een woord uit de productnaam en hoeveel flessen "
               "van elke smaak erin zitten.")
    bundels = INST.get("bundels") or {}
    rijen = [{"zoekwoord": k, **{NAAM[s]: v.get(s, 0) for s in producten["sku"]}} for k, v in bundels.items()]
    bt = st.data_editor(pd.DataFrame(rijen, columns=["zoekwoord", *[NAAM[s] for s in producten["sku"]]]),
                        hide_index=True, num_rows="dynamic", use_container_width=True, key="bundels_editor")
    if st.button("Bundels opslaan"):
        nieuw = {}
        for r in bt.to_dict("records"):
            if str(r.get("zoekwoord") or "").strip():
                nieuw[r["zoekwoord"].strip().lower()] = {s: int(r.get(NAAM[s]) or 0) for s in producten["sku"]
                                                         if int(r.get(NAAM[s]) or 0) > 0}
        db.upsert("instellingen", {"sleutel": "bundels", "waarde": nieuw})
        ververs()
        st.rerun()

    st.subheader("Targets")
    st.caption("Doelen per kanaal. De voortgang staat bovenaan het Overzicht.")
    tg = pd.DataFrame(INST.get("targets") or [], columns=["kanaal", "maatstaf", "periode", "doel"])
    tg_bew = st.data_editor(tg, hide_index=True, num_rows="dynamic", use_container_width=True, key="targets_editor",
                            column_config={
                                "kanaal": st.column_config.SelectboxColumn("Kanaal", options=["alle", *logica.KANALEN[:4]],
                                                                           required=True, default="alle"),
                                "maatstaf": st.column_config.SelectboxColumn("Wat", options=logica.MAATSTAVEN, required=True),
                                "periode": st.column_config.SelectboxColumn("Per", options=logica.PERIODES, required=True,
                                                                            default="maand"),
                                "doel": st.column_config.NumberColumn("Doel", min_value=0, required=True)})
    if st.button("Targets opslaan"):
        nieuw = [{k: (float(r[k]) if k == "doel" else r[k]) for k in ["kanaal", "maatstaf", "periode", "doel"]}
                 for r in tg_bew.to_dict("records") if r.get("maatstaf") and pd.notna(r.get("doel"))]
        db.upsert("instellingen", {"sleutel": "targets", "waarde": nieuw})
        ververs()
        st.rerun()

    st.subheader("Kosten, drempels en facturen")
    c = st.columns(4)
    fee_pct = c[0].number_input("Shopify-fee (%)", value=float(INST.get("shopify_fee_pct", 1.9)), step=0.1)
    fee_vast = c[1].number_input("Shopify-fee per order (€)", value=float(INST.get("shopify_fee_vast", 0.25)), step=0.05)
    verzend = c[2].number_input("Pakketkosten per webshoporder (€)", value=float(INST.get("verzendkosten_webshop", 0)),
                                step=0.05, help="Wat een pakket jou kost. Wat de klant aan verzending betaalt, "
                                                "haalt de cockpit uit de Shopify-export en trekt hij ervan af. "
                                                "Afhaalorders tellen niet mee.")
    ph_max = c[3].number_input("Max. pH", value=PH_MAX, step=0.1)
    concepten = st.toggle("Conceptfacturen uit Moneybird meetellen", value=bool(INST.get("concepten_meetellen", False)),
                          help="Aan: een order telt mee (voorraad en sales) zodra je de conceptfactuur maakt.")
    mbf = (REGELS[(REGELS["bron"] == "factuur")].dropna(subset=["mb_id"]) if "mb_id" in REGELS
           else pd.DataFrame(columns=["mb_id", "order_id"]))
    opties = {}
    for (mid, oid), g in mbf.groupby(["mb_id", "order_id"]):
        soort = "concept" if str(oid).startswith("concept-") else f"factuur {oid}"
        opties[str(mid)] = f"{g['klant'].iloc[0]} · {soort} · {g['datum'].min():%d-%m-%Y} · {g.loc[g['sku'].notna(), 'aantal'].sum():.0f} fl."
    negeer = st.multiselect("Facturen niet van de voorraad afboeken", list(opties) + [x for x in NEGEER if x not in opties],
                            default=sorted(NEGEER), format_func=lambda x: opties.get(x, f"conceptfactuur (Moneybird-id {x})"),
                            help="Voor een factuur waarvan je de flessen al zelf van de voorraad hebt gehaald "
                                 "(bijv. vóór je telde). Telt nog wel mee in sales en marges.")
    if st.button("Kosten opslaan"):
        for sleutel, waarde in [("shopify_fee_pct", fee_pct), ("shopify_fee_vast", fee_vast),
                                ("verzendkosten_webshop", verzend), ("ph_max", ph_max),
                                ("concepten_meetellen", concepten), ("voorraad_negeer_facturen", negeer)]:
            db.upsert("instellingen", {"sleutel": sleutel, "waarde": waarde})
        ververs()
        st.rerun()


pg = st.navigation([
    st.Page(pagina_overzicht, title="Overzicht", icon="🏠", default=True),
    st.Page(pagina_planning, title="Planning", icon="📅", url_path="planning"),
    st.Page(pagina_productie, title="Productie & batchlog", icon="🧪", url_path="productie"),
    st.Page(pagina_voorraad, title="Voorraad", icon="📦", url_path="voorraad"),
    st.Page(pagina_sales, title="Sales", icon="📈", url_path="sales"),
    st.Page(pagina_retailers, title="Retailers", icon="🏪", url_path="retailers"),
    st.Page(pagina_marges, title="Marges", icon="💶", url_path="marges"),
    st.Page(pagina_kosten, title="Kosten", icon="🧾", url_path="kosten"),
    st.Page(pagina_terugroepen, title="Terugroepen", icon="🚨", url_path="terugroepen"),
    st.Page(pagina_instellingen, title="Instellingen", icon="⚙️", url_path="instellingen"),
])
pg.run()
