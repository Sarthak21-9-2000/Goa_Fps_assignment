# IMPDS Goa FPS Sale Data Scraper

Scrapes Fair Price Shop sale data for Goa (North Goa + South Goa) for March
and April 2026 from https://impds.nic.in/sale/, then rolls it into one CSV.

## Files

```
get_raw_data.py       # scraper -> data/raw/
consolidate_data.py   # flattens + cleans raw JSON -> data/processed/
data/raw/              # one JSON per FPS per month (generated)
data/processed/        # final CSV (generated)
logs/scrape.log        # run log
debug/                 # screenshot + HTML dump whenever a step fails
```

## How it works

Month and year turned out to be plain URL params
(`?month=3&year=2026`), so that part's just a direct navigate, no clicking.
Everything after that — States card, Goa, Districts card, a district, the
Fair Price Shop count, individual shops in the list — is real Selenium
clicking, since none of it has clean URLs and a couple of the "cards" that
look like links are actually just `<span>`/`<div>` elements with JS click
handlers, not `<a>` tags.

For each FPS: click it, wait for the right panel to actually change (not a
blind sleep), expand the Coarse Grains `+` so Barley/Bajra/Maize/Jowar/
Ragi/Kodo show up as their own rows, then pull the 4 summary cards and the
3 tables. One JSON per FPS per month.

**Reliability bits:**
- retries per FPS, so one flaky shop doesn't kill the run
- if Chrome itself crashes mid-run (happened once while testing — session
  just dies), the scraper notices, kills the dead session, spins up a new
  browser, and resumes the current month with `--resume` forced on so it
  doesn't redo shops it already saved
- `--resume` flag in general, for any interrupted run
- progress logged per FPS and per district to `logs/scrape.log`
- failures dump a screenshot + page HTML to `debug/`

## Running it

```bash
pip install -r requirements.txt

python get_raw_data.py                    # full run
python get_raw_data.py --no-headless       # watch it work
python get_raw_data.py --resume            # skip already-scraped FPS

python consolidate_data.py                 # build the CSV
```

Needs Chrome installed.

## Output

`data/processed/fps_sale_data_consolidated.csv` — one row per FPS per
month. Identifiers, the 4 summary metrics, `*_txn`/`*_ration_card` columns
for PHH/AAY, `*_kg` per commodity, plus data-quality flags: `scrape_status`,
`missing_*_table`, `missing_coarse_grain_breakdown`, `has_zero_transactions`.

## Notes

- Selectors were fixed against the actual live DOM (screenshots + copied
  outerHTML), not guessed — several of the site's "links" turned out to be
  styled spans/divs, which is why a few of them look oddly specific.
- Blank/`-`/zero cells → 0 (an empty cell on this dashboard means no
  transactions, not unknown). Genuinely non-numeric values are left as NaN
  and flagged rather than zeroed, so a real parsing miss doesn't get
  mistaken for a legit zero.
- Only scraping what's on the FPS List right panel — not chasing other
  pages like individual ration-card lookups.
