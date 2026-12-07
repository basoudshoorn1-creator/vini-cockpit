# Vini Cockpit

Voorraad, productiebatches (HACCP-batchlog), sales per kanaal, marges, retailers en terugroepen in één Streamlit-app.

- **Productie**: elke productierun invoeren, met pH en de CCP-controles. Een pH boven 4,0 of een niet-afgevinkte controle zet de batch automatisch in quarantaine. Het batchlog is te exporteren naar Excel.
- **Voorraad**: beginvoorraad + batches − verkopen (Shopify + Moneybird) − eigen mutaties (proefflessen, breuk, …).
- **Batch per klant**: FIFO. De app gaat ervan uit dat de oudste batch eerst de deur uitgaat. Staat er toch eens een batchcode in een factuurregel (bijv. `B012`), dan gebruikt de app die. Bij terugroepen is er een ruime lijst, voor de onzekerheid van FIFO.
- **Sales, retailers, marges, terugroepen**: zie de pagina's in de app.

## Lokaal draaien

```bash
pip install -r requirements.txt
streamlit run app.py
```

Zonder `secrets.toml` draait de app in demo-modus, met verzonnen data in `.lokaal/demo.json`.

## Koppelingen (`.streamlit/secrets.toml`)

Kopieer `.streamlit/secrets.toml.example` naar `.streamlit/secrets.toml`.

| Sleutel | Waar te vinden |
|---|---|
| `SUPABASE_SECRET_KEY` | supabase.com → project **vini-cockpit** → Project Settings → API Keys → Secret keys |
| `MONEYBIRD_TOKEN` | Moneybird → je profiel → Ontwikkelaars → API-token aanmaken (leesrechten op verkoopfacturen) |
| `SHOPIFY_SHOP` + `SHOPIFY_TOKEN` | Shopify-app met `read_orders`; zie hieronder |
| `APP_WACHTWOORD` | Zelf kiezen; beschermt de online app |

**Shopify**: heb je (nog) geen app/token, upload dan de orderexport (Shopify → Bestellingen → Exporteren → CSV) in de sidebar. Met een Dev Dashboard-app kun je ook `SHOPIFY_CLIENT_ID` + `SHOPIFY_CLIENT_SECRET` invullen in plaats van `SHOPIFY_TOKEN`.

## Afspraken

- Moneybird-klanten zijn standaard *retailer*; groothandels (Rungis) zet je bij Instellingen → Kanalen.
- De app herkent een smaak aan woorden in de regelomschrijving (spicy / umami / flower, floral, vlier). Uitbreiden kan bij Instellingen → Producten.
- Eén factuurregel = losse flessen. Verkoop je dozen, zet het aantal flessen in het aantal-veld.
- De voorraad telt vanaf 7-12-2026 (22 Spicy, 75 Umami, 75 Flower). Oudere verkopen tellen wel mee in sales en marges.
