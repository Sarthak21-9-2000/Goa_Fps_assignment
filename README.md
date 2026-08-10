# IMPDS Goa FPS Sale Data Scraper

Scrapes Fair Price Shop (FPS) sale transaction data for Goa (North Goa +
South Goa) for March and April 2026 from the IMPDS dashboard
(https://impds.nic.in/sale/), then rolls it up into one CSV.

## Files

```
get_raw_data.py       # scraper -> data/raw/
consolidate_data.py   # flattens + cleans raw JSON -> data/processed/
requirements.txt
data/raw/              # one JSON per FPS per month (generated, gitignored)
data/processed/        # final CSV (generated, gitignored)
logs/scrape.log        # run log (generated)
debug/                 # screenshots + HTML dumps when something fails
```

## Why Selenium

The state -> district -> FPS drill-down on this site is all Bootstrap modals
and AJAX calls that update the page in place — there's no page reload and no
clean JSON endpoint to just hit with `requests`. The right-hand data panel
only exists after JS runs, so a real browser is the only reliable way to get
at it.

## What it does

Follows the exact flow from the brief: open the month-year popup and pick
2026 + the target month → click the States card → GOA → click Districts →
pick a district → click the FPS count (now a link) to open the FPS list →
for every FPS in the left panel, click it, wait for the right panel to
actually refresh, expand the Coarse Grains `+` toggle so Barley/Bajra/
Maize/Jowar/Ragi/Kodo show up as their own rows, then grab:

- the 4 summary cards (Total e-Transaction, Aadhaar Authenticated, Other
  Mode Authenticated, Non-Authenticated)
- Number of Transaction (PHH/AAY x Regular/Intra State/Inter State/Total)
- Number of Transacted Ration Card (same shape)
- Distributed Quantity (Wheat, Fortified Rice, Rice, Coarse Grains + its 6
  sub-rows, Total, x the same 4 columns)

Repeat for both districts, then both months. Each FPS gets its own file:
`data/raw/<YYYY-MM>/<district>/<fps_id>_<fps_name>.json`.

**Reliability stuff I added:**
- retries with backoff around each FPS scrape (3 tries), so one flaky shop
  doesn't kill the whole run — it just gets logged and marked `failed` in
  its JSON, and the scraper keeps going
- waits for the right panel's HTML to actually change after a click instead
  of a blind `sleep()`, so it doesn't accidentally scrape stale data left
  over from the previous FPS
- progress logged per FPS (`[N/total] id (name) -> status`) to both stdout
  and `logs/scrape.log`, along with which district/month it's currently on
- `--resume` flag to skip FPS that already have a saved JSON, so you can
  just re-run the script if it gets interrupted instead of starting over
- on a hard failure (whole district/month, or an FPS after all retries) it
  dumps a screenshot + page HTML to `debug/` so you can see what the site
  actually showed at that point
- all the selectors live in one `Selectors` class up top, using text-based
  XPath rather than guessed class names, since visible labels tend to be
  more stable than internal markup on sites like this

## Honest limitation

I built and tested the parsing/flattening logic (the table -> column stuff
in both scripts) against a fixture that mirrors the real table structure,
and it produces correct output end-to-end. What I couldn't do is actually
drive a live browser against impds.nic.in from where I wrote this — no
network access to that host in this setup — so the Selenium locators
haven't been checked against the real rendered page. They're written
defensively rather than guessed, but expect to spend a few minutes with
Chrome DevTools open on the actual site tweaking the `Selectors` class the
first time you run this. Everything else (the navigate → iterate → scrape →
save flow) shouldn't need touching.

## Running it

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

python get_raw_data.py                    # full run, headless
python get_raw_data.py --no-headless       # watch it work, for debugging
python get_raw_data.py --months 2026-03    # just one month
python get_raw_data.py --resume            # skip already-scraped FPS

python consolidate_data.py                 # build the final CSV
```

Needs Chrome installed. Uses `webdriver-manager` to grab a matching
chromedriver automatically; falls back to whatever's on PATH if that
package isn't available.

## Output columns

`data/processed/fps_sale_data_consolidated.csv` — one row per FPS per
month. Identifiers (year/month/state/district/fps_id/fps_name), the 4
summary metrics, `*_txn` and `*_ration_card` columns for PHH/AAY across the
4 transaction types, `*_kg` columns per commodity, plus:

| Column | What it means |
|---|---|
| `scrape_status` | ok / partial / failed |
| `is_partial_scrape`, `is_failed_scrape` | booleans version of the above |
| `missing_number_of_transaction_table` etc. | that specific table came back empty |
| `missing_coarse_grain_breakdown` | the `+` toggle didn't expand, only got the collapsed total |
| `has_zero_transactions` | shop made no sales that month |
| `scrape_notes` | free text on what didn't parse, if anything |

## Assumptions

- Only scraping what's on the FPS List right panel (4 summary cards + 3
  tables) — not chasing individual ration-card lookups or other pages.
- Blank/`-`/zero cells → treated as 0, since on this dashboard an empty
  cell means "no transactions," not "unknown." Anything genuinely
  non-numeric is left as NaN and flagged instead of silently zeroed, so a
  real scraping bug doesn't get mistaken for a legit zero.
- One JSON per FPS per month rather than splitting into per-table files —
  simpler to trace back to a shop while still keeping the 4 data groups
  separate as top-level keys.
