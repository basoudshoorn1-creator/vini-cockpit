"""Vini Cockpit: voorraad, batches (HACCP), sales per kanaal, marges, retailers en terugroepen."""

from __future__ import annotations

import io
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import plotly.express as px
import streamlit as st

from vini import bronnen, logica
from vini.db import LokaleDB, SupabaseDB
from vini.demo import demo_startdata, demo_verkopen

st.set_page_config(page_title="Vini Cockpit", page_icon="🫒", layout="wide")

KANAAL_KLEUR = {"webshop": "#C4161C", "retailer": "#5B0A63", "groothandel": "#6B3A08",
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
    st.title("🫒 Vini Cockpit")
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
    return {t: pd.DataFrame(db.lees(t)) for t in ["products", "batches", "voorraad_mutaties", "kanalen", "instellingen", "afwerking", "kosten"]}


def ververs():
    st.session_state["db_versie"] = st.session_state.get("db_versie", 0) + 1


T = tabellen(db.naam, st.session_state.get("db_versie", 0))
producten = T["products"]
producten["zoekwoorden"] = producten["zoekwoorden"].map(lambda z: [w.lower() for w in (z or [])])
NAAM = dict(zip(producten["sku"], producten["naam"]))
SKU_KLEUR = {NAAM[s]: k for s, k in zip(producten["sku"], producten["kleur"])}
batches = T["batches"]
for kol in ["tht", "ph", "liters", "uitvoerder", "corrigerende_maatregel", "notitie"]:
    if kol not in batches:
        batches[kol] = None
mutaties = T["voorraad_mutaties"]
if mutaties.empty:
    mutaties = pd.DataFrame(columns=["id", "datum", "sku", "batch_code", "aantal", "reden", "notitie"])
kanalen = T["kanalen"] if not T["kanalen"].empty else pd.DataFrame(columns=["contact_naam", "kanaal"])
AFWERKING = T["afwerking"] if not T["afwerking"].empty else pd.DataFrame(
    columns=["id", "datum", "sku", "batch_code", "aantal", "redenen", "notitie", "afgerond", "afgerond_op"])
OPEN_AFWERKING = AFWERKING[~AFWERKING["afgerond"].astype(bool) & (AFWERKING["aantal"] > 0)] if not AFWERKING.empty else AFWERKING
KOSTEN = T["kosten"] if not T["kosten"].empty else pd.DataFrame(
    columns=["id", "datum", "leverancier", "categorie", "omschrijving", "factuurnummer", "bedrag_excl", "btw_pct", "notitie"])
KOSTEN["datum"] = pd.to_datetime(KOSTEN["datum"]).dt.date
KOSTEN["bedrag_excl"] = pd.to_numeric(KOSTEN["bedrag_excl"]).fillna(0.0)
REDENEN = ["Sticker voorkant", "Etiket achterkant", "Dop", "Sluitzegel", "THT-stempel", "Batchcode", "Verpakking", "Anders"]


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
    b2b = FLESSEN[FLESSEN["kanaal"].isin(["retailer", "groothandel"])]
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
    st.markdown("### 🫒 Vini Cockpit")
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

ruw, MELDINGEN = haal_verkopen(DEMO, st.session_state.get("db_versie", 0), bool(INST.get("concepten_meetellen", True)))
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
FLESSEN["smaak"] = FLESSEN["sku"].map(NAAM)
B, TOEWIJZING = logica.verdeel_batches(FLESSEN, batches, mutaties, STARTDATUM)
VOORRAAD = logica.voorraad_per_sku(B)
SNELHEID = logica.verkoopsnelheid(FLESSEN)


def euro(x: float) -> str:
    return f"€ {x:,.0f}".replace(",", ".")


def maand_label(d: date) -> str:
    return f"{MAANDEN[d.month - 1]} {str(d.year)[2:]}"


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
    per_maand = REGELS.assign(maand=REGELS["datum"].map(lambda d: d.replace(day=1)))
    per_maand = per_maand.groupby(["maand", "kanaal"], as_index=False)["omzet_excl"].sum()
    per_maand = per_maand[per_maand["maand"] >= vandaag.replace(day=1) - timedelta(days=365)]
    fig = px.bar(per_maand, x="maand", y="omzet_excl", color="kanaal", color_discrete_map=KANAAL_KLEUR,
                 labels={"omzet_excl": "Omzet excl. btw (€)", "maand": ""})
    fig.update_layout(legend_title_text="", height=360, margin=dict(t=10, b=10))
    st.plotly_chart(fig, use_container_width=True)


def pagina_productie():
    st.title("Productie & batchlog")
    st.caption("Elke productierun hier invoeren. Dit is meteen je HACCP-batchlog (minimaal 2 jaar bewaren).")

    with st.form("nieuwe_batch", clear_on_submit=True):
        st.subheader("Nieuwe batch")
        c = st.columns(4)
        sku = c[0].selectbox("Smaak", producten["sku"], format_func=NAAM.get)
        volgende = {s_: logica.romeins(logica.hoogste_batchnummer(batches.loc[batches["sku"] == s_, "code"]) + 1)
                    for s_ in producten["sku"]}
        nummer = c[1].text_input("Batchnummer (zoals op de fles)", placeholder="leeg = volgende van deze smaak",
                                 help="Romeins: I, II, III, IV, … Elke smaak heeft zijn eigen nummering. Volgende: "
                                      + ", ".join(f"{NAAM[k]} {v}" for k, v in volgende.items()))
        productiedatum = c[2].date_input("Productiedatum", value=date.today(), format="DD-MM-YYYY")
        tht = c[3].date_input("THT", value=date.today() + timedelta(days=270), format="DD-MM-YYYY")
        c = st.columns(4)
        aantal = c[0].number_input("Aantal flessen", min_value=0, step=1, value=0)
        liters = c[1].number_input("Hoeveelheid (L)", min_value=0.0, step=0.5, value=0.0)
        ph = c[2].number_input(f"pH-waarde (CCP 1, max {PH_MAX})", min_value=0.0, max_value=14.0, step=0.01, value=0.0, format="%.2f")
        uitvoerder = c[3].text_input("Uitvoerder")
        st.markdown("**Controles (CCP 2–5)**")
        c = st.columns(5)
        gereinigd = c[0].checkbox("Machine gereinigd")
        geinspecteerd = c[1].checkbox("Flessen geïnspecteerd")
        afdichting = c[2].checkbox("Afdichting getest")
        label = c[3].checkbox("Label correct")
        allergenen = c[4].checkbox("Allergenen vermeld")
        maatregel = st.text_input("Corrigerende maatregel (indien nodig)")
        mist = st.multiselect("Nog niet helemaal klaar? Wat mist er nog", REDENEN,
                              help="De flessen komen dan als 'bijna klaar' in de voorraad. Ontbreekt de dop, "
                                   "dan hoeft afdichting nog niet afgevinkt; ontbreekt een etiket, dan label en "
                                   "allergenen nog niet.")
        opslaan = st.form_submit_button("Batch opslaan", type="primary")

    if opslaan:
        fouten = []
        code = logica.batchcode(NAAM[sku], nummer.strip() or volgende[sku])
        if not code.strip():
            fouten.append("Vul een batchcode in.")
        elif code.strip() in set(batches["code"]):
            fouten.append(f"Batchcode {code} bestaat al.")
        if aantal <= 0:
            fouten.append("Vul het aantal flessen in.")
        if ph <= 0:
            fouten.append("Vul de gemeten pH in.")
        if fouten:
            for f in fouten:
                st.error(f)
        else:
            etiket_mist = bool({"Sticker voorkant", "Etiket achterkant"} & set(mist))
            checks_ok = all([gereinigd, geinspecteerd, afdichting or "Dop" in mist,
                             label or etiket_mist, allergenen or etiket_mist])
            status = "vrijgegeven" if ph <= PH_MAX and checks_ok else "quarantaine"
            db.voeg_toe("batches", {
                "code": code.strip(), "sku": sku, "productiedatum": productiedatum, "tht": tht,
                "aantal": int(aantal), "liters": liters or None, "ph": ph,
                "machine_gereinigd": gereinigd, "flessen_geinspecteerd": geinspecteerd,
                "afdichting_getest": afdichting, "label_correct": label, "allergenen_vermeld": allergenen,
                "corrigerende_maatregel": maatregel or None, "uitvoerder": uitvoerder or None,
                "status": status, "is_beginvoorraad": False,
            })
            if mist:
                db.voeg_toe("afwerking", {"datum": date.today(), "sku": sku, "batch_code": code.strip(),
                                          "aantal": int(aantal), "redenen": mist, "afgerond": False})
            ververs()
            if status == "quarantaine":
                reden = f"pH {ph} > {PH_MAX}" if ph > PH_MAX else "niet alle controles afgevinkt"
                st.session_state["flash"] = ("warning", f"Batch {code} opgeslagen in **quarantaine** ({reden}). "
                                                        "Telt niet mee als voorraad tot je hem vrijgeeft.")
            else:
                st.session_state["flash"] = ("success", f"Batch {code} opgeslagen: {aantal} flessen {NAAM[sku]} erbij"
                                                        + (f" (bijna klaar, mist: {', '.join(mist).lower()})." if mist else "."))
            st.rerun()

    if "flash" in st.session_state:
        soort, tekst = st.session_state.pop("flash")
        getattr(st, soort)(tekst)

    st.subheader("Batchlog")
    log = B[~B["is_beginvoorraad"]].copy()
    if log.empty:
        st.info("Nog geen batches ingevoerd.")
        return
    log["smaak"] = log["sku"].map(NAAM)
    log = log.sort_values("productiedatum", ascending=False)
    toon = log[["code", "smaak", "productiedatum", "tht", "aantal", "resterend", "ph", "status", "uitvoerder"]]
    st.dataframe(toon, hide_index=True, use_container_width=True, column_config={
        "code": "Batch", "smaak": "Smaak", "productiedatum": "Geproduceerd", "tht": "THT",
        "aantal": "Geproduceerd (fl)", "resterend": st.column_config.NumberColumn("Nog op voorraad", format="%d"),
        "ph": st.column_config.NumberColumn("pH", format="%.2f"), "status": "Status", "uitvoerder": "Uitvoerder",
    })

    c = st.columns([2, 2, 3])
    keuze = c[0].selectbox("Status wijzigen van batch", log["code"])
    nieuwe = c[1].selectbox("Nieuwe status", ["vrijgegeven", "quarantaine", "vernietigd"])
    c[2].write("")
    c[2].write("")
    if c[2].button("Status opslaan"):
        rij = log[log["code"] == keuze].iloc[0]
        db.wijzig("batches", int(rij["id"]), {"status": nieuwe})
        ververs()
        st.rerun()

    # Export in de vorm van het HACCP-batchlog
    export = pd.DataFrame({
        "Batch #": log["code"], "Datum": log["productiedatum"], "SKU": log["sku"], "Smaak": log["smaak"],
        "Aantal flessen": log["aantal"], "Hoeveelheid (L)": log["liters"], "THT": log["tht"],
        "Machine gereinigd?": log.get("machine_gereinigd"), "pH-waarde": log["ph"],
        f"pH ≤ {PH_MAX}?": log["ph"].map(lambda v: "✓" if pd.notna(v) and v <= PH_MAX else "✗"),
        "Flessen geïnspecteerd?": log.get("flessen_geinspecteerd"), "Afdichting getest?": log.get("afdichting_getest"),
        "Label correct?": log.get("label_correct"), "Allergenen vermeld?": log.get("allergenen_vermeld"),
        "Corrigerende maatregel": log["corrigerende_maatregel"], "Uitvoerder": log["uitvoerder"], "Status": log["status"],
    }).replace({True: "✓", False: "✗"})
    buf = io.BytesIO()
    export.to_excel(buf, index=False, sheet_name="Batch Log")
    st.download_button("⬇️ Batchlog als Excel (voor NVWA/Eurofins)", buf.getvalue(),
                       file_name=f"vini-batchlog-{date.today().isoformat()}.xlsx")


def pagina_voorraad():
    st.title("Voorraad & batches")
    st.caption(f"Voorraad vanaf {STARTDATUM.strftime('%d-%m-%Y')}: beginvoorraad + productie − verkopen − eigen mutaties. "
               "Verkopen gaan uit de batch die op de factuur staat, anders uit de oudste batch (FIFO).")
    if "flash" in st.session_state:
        soort, tekst = st.session_state.pop("flash")
        getattr(st, soort)(tekst)

    per_batch = B[B["status"] != "vernietigd"].copy()
    per_batch["smaak"] = per_batch["sku"].map(NAAM)
    per_batch = per_batch[(per_batch["resterend"] != 0) | (per_batch["status"] == "quarantaine") | per_batch["is_beginvoorraad"]]
    per_batch["tht"] = pd.to_datetime(per_batch["tht"], errors="coerce").dt.date
    per_batch = per_batch.sort_values(["smaak", "productiedatum"])
    st.caption("Batchcode, THT en aantal kun je hier direct aanpassen (dubbelklik op een cel) en daarna opslaan.")
    bewerkt = st.data_editor(
        per_batch[["id", "smaak", "code", "productiedatum", "tht", "aantal", "resterend", "status"]],
        hide_index=True, use_container_width=True, key="batch_editor",
        disabled=["id", "smaak", "productiedatum", "resterend", "status"],
        column_config={
            "id": None, "smaak": "Smaak", "code": "Batch", "productiedatum": "Geproduceerd",
            "tht": st.column_config.DateColumn("THT", format="DD-MM-YYYY"),
            "aantal": st.column_config.NumberColumn("Start (flessen)", min_value=0, step=1, format="%d"),
            "resterend": st.column_config.NumberColumn("Op voorraad", format="%d"), "status": "Status"})
    if st.button("Wijzigingen opslaan", key="batch_opslaan"):
        oud = per_batch.set_index("id")
        fout = None
        codes = list(bewerkt["code"].str.strip())
        if any(not c for c in codes) or len(set(codes)) != len(codes) or \
                set(codes) & (set(batches["code"]) - set(oud["code"])):
            fout = "Elke batch moet een unieke, niet-lege code hebben."
        if fout:
            st.error(fout)
        else:
            for r in bewerkt.itertuples():
                o = oud.loc[r.id]
                velden = {}
                if r.code.strip() != o["code"]:
                    velden["code"] = r.code.strip()
                tht_nieuw = r.tht if pd.notna(r.tht) else None
                tht_oud = o["tht"] if pd.notna(o["tht"]) else None
                if tht_nieuw != tht_oud:
                    velden["tht"] = tht_nieuw
                if int(r.aantal) != int(o["aantal"]):
                    velden["aantal"] = int(r.aantal)
                if velden:
                    db.wijzig("batches", int(r.id), velden)
            ververs()
            st.rerun()

    with st.expander("📋 Voorraadtelling per batch", expanded=not batches["code"].map(
            lambda c: bool(logica.uit_romeins(str(c).split()[-1]))).any()):
        st.caption("Tel alle smaken op dezelfde dag en vul per smaak in hoeveel flessen je van elke batch hebt, "
                   "inclusief 'bijna klaar'. Dit vervangt de beginvoorraad, en de cockpit telt verkopen vanaf de teldatum.")
        teldatum = st.date_input("Teldatum", date.today(), format="DD-MM-YYYY", key="teldatum")
        bestaand = batches[batches["is_beginvoorraad"].astype(bool) & (batches["aantal"] > 0)
                           & batches["code"].map(lambda c: bool(logica.uit_romeins(str(c).split()[-1])))]
        if bestaand.empty:
            rijen = pd.DataFrame({"smaak": list(producten["naam"]), "batch": "", "tht": None, "aantal": 0})
        else:
            rijen = pd.DataFrame({"smaak": bestaand["sku"].map(NAAM), "batch": bestaand["code"].str.split().str[-1],
                                  "tht": pd.to_datetime(bestaand["tht"]).dt.date, "aantal": bestaand["aantal"]})
        nummers = [logica.romeins(n) for n in range(1, 13)]
        telling = st.data_editor(rijen, num_rows="dynamic", hide_index=True, use_container_width=True, key="telling",
                                 column_config={
                                     "smaak": st.column_config.SelectboxColumn("Smaak", options=list(producten["naam"]), required=True),
                                     "batch": st.column_config.SelectboxColumn("Batch", options=nummers, required=True),
                                     "tht": st.column_config.DateColumn("THT", format="DD-MM-YYYY"),
                                     "aantal": st.column_config.NumberColumn("Flessen", min_value=0, step=1, required=True)})
        st.caption("Meerdere batches van één smaak? Voeg een regel toe (+ onderaan de tabel).")
        if st.button("Telling opslaan", type="primary"):
            t = telling.dropna(subset=["smaak", "batch"])
            t = t[t["batch"].astype(str).str.strip() != ""]
            dubbel = t.duplicated(["smaak", "batch"]).any()
            ontbreekt = sorted(set(producten["naam"]) - set(t["smaak"]))
            productie = set(batches.loc[~batches["is_beginvoorraad"].astype(bool) & (pd.to_datetime(
                batches["productiedatum"]).dt.date >= teldatum), "code"])
            botst = [logica.batchcode(r.smaak, r.batch) for r in t.itertuples()
                     if logica.batchcode(r.smaak, r.batch) in productie]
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
                codes = {}
                for r in t.itertuples():
                    code = logica.batchcode(r.smaak, r.batch)
                    codes[code] = True
                    velden = {"sku": sku_van[r.smaak], "aantal": int(r.aantal or 0), "productiedatum": teldatum,
                              "tht": r.tht if pd.notna(r.tht) else None, "status": "vrijgegeven",
                              "is_beginvoorraad": True, "notitie": f"Voorraadtelling {teldatum:%d-%m-%Y}"}
                    hit = batches[batches["code"] == code]
                    if hit.empty:
                        db.voeg_toe("batches", {"code": code, **velden})
                    elif bool(hit.iloc[0]["is_beginvoorraad"]):
                        db.wijzig("batches", int(hit.iloc[0]["id"]), velden)
                    else:  # al gelogde productie (vóór teldatum telt die als 0): getelde flessen als correctie erbij
                        if velden["tht"]:
                            db.wijzig("batches", int(hit.iloc[0]["id"]), {"tht": velden["tht"]})
                        if int(r.aantal or 0):
                            db.voeg_toe("voorraad_mutaties", {"datum": teldatum, "sku": velden["sku"], "batch_code": code,
                                                              "aantal": int(r.aantal), "reden": "correctie",
                                                              "notitie": f"Voorraadtelling {teldatum:%d-%m-%Y}"})
                # Oude beginvoorraad (START-…, of batches die niet meer geteld zijn) op 0
                for r in batches[batches["is_beginvoorraad"].astype(bool)].itertuples():
                    if r.code not in codes and r.aantal:
                        db.wijzig("batches", int(r.id), {"aantal": 0})
                db.upsert("instellingen", {"sleutel": "startdatum_voorraad", "waarde": teldatum.isoformat()})
                ververs()
                st.session_state["flash"] = ("success", f"Telling opgeslagen: {int(t['aantal'].sum())} flessen in "
                                                        f"{len(t)} batches. Verkopen tellen vanaf {teldatum:%d-%m-%Y}.")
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
        st.caption("Bij 'correctie': positief = flessen erbij, negatief = flessen eraf. Bij andere redenen gaan ze er altijd af.")
        if st.form_submit_button("Opslaan", type="primary"):
            n = int(aantal) if reden == "correctie" else -abs(int(aantal))
            if n == 0:
                st.error("Aantal mag niet 0 zijn.")
            else:
                db.voeg_toe("voorraad_mutaties", {"datum": date.today(), "sku": sku, "batch_code": batch or None,
                                                  "aantal": n, "reden": reden, "notitie": notitie or None})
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
    fig = px.bar(per_kanaal, x="p", y="aantal", color="kanaal", color_discrete_map=KANAAL_KLEUR,
                 labels={"aantal": "Flessen", "p": ""}, title="Flessen per kanaal")
    fig.update_layout(legend_title_text="", height=340)
    c1.plotly_chart(fig, use_container_width=True)
    per_smaak = f.assign(p=f["datum"].map(periode_van)).groupby(["p", "smaak"], as_index=False)["aantal"].sum()
    fig = px.bar(per_smaak, x="p", y="aantal", color="smaak", color_discrete_map=SKU_KLEUR,
                 labels={"aantal": "Flessen", "p": ""}, title="Flessen per smaak")
    fig.update_layout(legend_title_text="", height=340)
    c2.plotly_chart(fig, use_container_width=True)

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

    filter_ = st.segmented_control("Toon", ["Alle", "🔔 Herbestelling verwacht", "👋 Nog geen 2e bestelling", "🆕 Nieuw"],
                                   default="Alle")
    zicht = ro if filter_ in (None, "Alle") else ro[ro["signaal"] == filter_]
    smaakkolommen = {f"_{s}": NAAM[s] for s in producten["sku"] if f"_{s}" in zicht}
    zicht = zicht.rename(columns=smaakkolommen).sort_values(["signaal", "dagen_sinds"], ascending=[True, False])
    st.dataframe(zicht[["klant", "kanaal", "signaal", "laatste", "dagen_sinds", "ritme_dagen", "bestellingen", "flessen",
                        *smaakkolommen.values(), "omzet"]],
                 hide_index=True, use_container_width=True, column_config={
                     "klant": "Klant", "kanaal": "Kanaal", "signaal": "Status", "laatste": "Laatste bestelling",
                     "dagen_sinds": "Dagen geleden", "ritme_dagen": "Bestelt elke … dagen", "bestellingen": "Orders",
                     "flessen": "Flessen", "omzet": st.column_config.NumberColumn("Omzet", format="€ %.0f")})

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
    pk = FLESSEN[(FLESSEN["datum"] >= vanaf) & FLESSEN["kanaal"].isin(["retailer", "groothandel"])].copy()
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
        omschrijving = st.text_input("Omschrijving", placeholder="bijv. 500 flessen 250 ml, 1000 doppen")
        if st.form_submit_button("Opslaan", type="primary"):
            if bedrag <= 0:
                st.error("Vul een bedrag in.")
            else:
                db.voeg_toe("kosten", {"datum": datum, "leverancier": leverancier.strip(), "categorie": categorie,
                                       "bedrag_excl": round(bedrag, 2), "btw_pct": btw,
                                       "factuurnummer": factuurnummer.strip(), "omschrijving": omschrijving.strip()})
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
        per["maand"] = pd.to_datetime(per["datum"]).dt.to_period("M").dt.to_timestamp()
        fig = px.bar(per.groupby(["maand", "categorie"], as_index=False)["bedrag_excl"].sum(), x="maand", y="bedrag_excl",
                     color="categorie", labels={"bedrag_excl": "€ excl. btw", "maand": "", "categorie": ""},
                     title="Kosten per maand")
        fig.update_layout(height=340, legend_title_text="")
        st.plotly_chart(fig, use_container_width=True)
        st.dataframe(per.groupby("categorie", as_index=False)["bedrag_excl"].sum().sort_values("bedrag_excl", ascending=False),
                     hide_index=True, use_container_width=True, column_config={
                         "categorie": "Categorie", "bedrag_excl": st.column_config.NumberColumn("Totaal excl. btw", format="€ %.2f")})

    st.subheader("Alle kosten")
    st.caption("Pas cellen aan of vink 'Verwijderen' aan en klik op Opslaan.")
    tabel = KOSTEN.sort_values("datum", ascending=False)[
        ["id", "datum", "leverancier", "categorie", "omschrijving", "factuurnummer", "bedrag_excl", "btw_pct"]].copy()
    tabel["verwijderen"] = False
    bewerkt = st.data_editor(tabel, hide_index=True, use_container_width=True, disabled=["id"], key="kosten_editor",
                             column_config={
                                 "id": None, "datum": st.column_config.DateColumn("Datum", format="DD-MM-YYYY"),
                                 "leverancier": "Leverancier",
                                 "categorie": st.column_config.SelectboxColumn("Categorie", options=logica.CATEGORIEEN),
                                 "omschrijving": "Omschrijving", "factuurnummer": "Factuurnr.",
                                 "bedrag_excl": st.column_config.NumberColumn("Excl. btw", format="€ %.2f", min_value=0),
                                 "btw_pct": st.column_config.NumberColumn("Btw %", format="%d%%"),
                                 "verwijderen": st.column_config.CheckboxColumn("Verwijderen")})
    if st.button("Opslaan", key="kosten_opslaan"):
        oud = tabel.set_index("id")
        for rij in bewerkt.to_dict("records"):
            if rij["verwijderen"]:
                db.verwijder("kosten", rij["id"])
                continue
            velden = {k: rij[k] for k in ["datum", "leverancier", "categorie", "omschrijving", "factuurnummer",
                                          "bedrag_excl", "btw_pct"]}
            if any(str(velden[k]) != str(oud.loc[rij["id"], k]) for k in velden):
                db.wijzig("kosten", rij["id"], velden)
        ververs()
        st.rerun()
    st.download_button("⬇️ Download kosten (CSV)", KOSTEN.to_csv(index=False, sep=";").encode(), file_name="kosten.csv")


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
    st.caption("Moneybird-klanten zijn standaard 'retailer'. Zet hier groothandels en overige klanten. "
               "Een deel van de naam is genoeg ('Groothandel' matcht 'Groothandel B.V.').")
    k = st.data_editor(kanalen, hide_index=True, num_rows="dynamic", use_container_width=True, column_config={
        "contact_naam": "Klantnaam (of deel ervan)",
        "kanaal": st.column_config.SelectboxColumn("Kanaal", options=["retailer", "groothandel", "overig"], required=True)})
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

    st.subheader("Kosten, drempels en facturen")
    c = st.columns(4)
    fee_pct = c[0].number_input("Shopify-fee (%)", value=float(INST.get("shopify_fee_pct", 1.9)), step=0.1)
    fee_vast = c[1].number_input("Shopify-fee per order (€)", value=float(INST.get("shopify_fee_vast", 0.25)), step=0.05)
    verzend = c[2].number_input("Pakketkosten per webshoporder (€)", value=float(INST.get("verzendkosten_webshop", 0)),
                                step=0.05, help="Wat een pakket jou kost. Wat de klant aan verzending betaalt, "
                                                "haalt de cockpit uit de Shopify-export en trekt hij ervan af. "
                                                "Afhaalorders tellen niet mee.")
    ph_max = c[3].number_input("Max. pH", value=PH_MAX, step=0.1)
    concepten = st.toggle("Conceptfacturen uit Moneybird meetellen", value=bool(INST.get("concepten_meetellen", True)),
                          help="Aan: een order telt mee (voorraad en sales) zodra je de conceptfactuur maakt.")
    if st.button("Kosten opslaan"):
        for sleutel, waarde in [("shopify_fee_pct", fee_pct), ("shopify_fee_vast", fee_vast),
                                ("verzendkosten_webshop", verzend), ("ph_max", ph_max),
                                ("concepten_meetellen", concepten)]:
            db.upsert("instellingen", {"sleutel": sleutel, "waarde": waarde})
        ververs()
        st.rerun()


pg = st.navigation([
    st.Page(pagina_overzicht, title="Overzicht", icon="🏠", default=True),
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
