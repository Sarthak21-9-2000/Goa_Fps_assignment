
import argparse
import json
import logging
import sys
from pathlib import Path

import pandas as pd

log = logging.getLogger("consolidate")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)

DEFAULT_RAW_DIR = Path(__file__).parent / "data" / "raw"
DEFAULT_OUT_PATH = Path(__file__).parent / "data" / "processed" / "fps_sale_data_consolidated.csv"

# NFSA ration-card-type row labels can appear with slightly different casing/
# wording across pages ("PHH" vs "Priority Household (PHH)"), so we normalise
# them to a canonical short code before building column names.
ROW_LABEL_TO_CODE = {
    "phh": "phh",
    "priority household (phh)": "phh",
    "priority household": "phh",
    "aay": "aay",
    "antyodaya anna yojana (aay)": "aay",
    "antyodaya anna yojana": "aay",
}

COLUMN_LABEL_TO_CODE = {
    "regular": "regular",
    "intra state": "intra_state",
    "inter state": "inter_state",
    "total": "total",
}

COMMODITY_LABEL_TO_CODE = {
    "wheat": "wheat",
    "fortified rice": "fortified_rice",
    "rice": "rice",
    "coarse grains": "coarse_grains",
    "barley": "barley",
    "bajra": "bajra",
    "maize": "maize",
    "jowar": "jowar",
    "ragi": "ragi",
    "kodo": "kodo",
    "total": "total",
}


def _clean_numeric(value):
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    txt = str(value).strip().replace(",", "").replace("%", "")
    if txt in ("", "-", "--", "N/A", "NA", "null", "None"):
        return 0.0
    try:
        return float(txt)
    except ValueError:
        return pd.NA  # genuinely non-numeric -> leave as missing, don't silently zero it


def flatten_row_col_table(table: dict, row_map: dict, col_map: dict, suffix: str) -> dict:
    """
    table: {"PHH": {"Regular": 123, "Intra State": 4, ...}, "AAY": {...}}
    -> {"phh_regular_<suffix>": 123, "phh_intra_state_<suffix>": 4, ...}
    """
    flat = {}
    for row_label, cols in (table or {}).items():
        row_code = row_map.get(str(row_label).strip().lower(), _slug(row_label))
        for col_label, val in (cols or {}).items():
            col_code = col_map.get(str(col_label).strip().lower(), _slug(col_label))
            flat[f"{row_code}_{col_code}_{suffix}"] = _clean_numeric(val)
    return flat


def flatten_commodity_table(table: dict, suffix: str) -> dict:
    flat = {}
    for row_label, cols in (table or {}).items():
        row_code = COMMODITY_LABEL_TO_CODE.get(str(row_label).strip().lower(), _slug(row_label))
        for col_label, val in (cols or {}).items():
            col_code = COLUMN_LABEL_TO_CODE.get(str(col_label).strip().lower(), _slug(col_label))
            flat[f"{row_code}_{col_code}_{suffix}"] = _clean_numeric(val)
    return flat


def _slug(text: str) -> str:
    import re
    text = str(text).strip().lower()
    text = re.sub(r"[^a-z0-9]+", "_", text)
    return text.strip("_")


def load_one_file(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        rec = json.load(f)

    row = {
        "year": rec.get("year"),
        "month": rec.get("month"),
        "state": rec.get("state"),
        "district": rec.get("district"),
        "fps_id": rec.get("fps_id"),
        "fps_name": rec.get("fps_name"),
    }

    # Summary cards
    summary = rec.get("summary", {}) or {}
    for key in ["total_e_transaction", "aadhaar_authenticated", "other_mode_authenticated", "non_authenticated"]:
        row[key] = _clean_numeric(summary.get(key))

    # Number of Transaction -> *_txn
    row.update(flatten_row_col_table(
        rec.get("number_of_transaction", {}), ROW_LABEL_TO_CODE, COLUMN_LABEL_TO_CODE, "txn"
    ))

    # Number of Transacted Ration Card -> *_ration_card
    row.update(flatten_row_col_table(
        rec.get("number_of_transacted_ration_card", {}), ROW_LABEL_TO_CODE, COLUMN_LABEL_TO_CODE, "ration_card"
    ))

    # Distributed Quantity -> *_kg
    row.update(flatten_commodity_table(rec.get("distributed_quantity_kg", {}), "kg"))

    # Data-quality flags
    scrape_status = rec.get("scrape_status", "unknown")
    notes = rec.get("scrape_notes", []) or []
    row["scrape_status"] = scrape_status
    row["is_partial_scrape"] = scrape_status == "partial"
    row["is_failed_scrape"] = scrape_status == "failed"
    row["scrape_notes"] = "; ".join(notes) if notes else ""
    row["missing_number_of_transaction_table"] = not bool(rec.get("number_of_transaction"))
    row["missing_ration_card_table"] = not bool(rec.get("number_of_transacted_ration_card"))
    row["missing_distributed_quantity_table"] = not bool(rec.get("distributed_quantity_kg"))
    dist_qty = rec.get("distributed_quantity_kg", {}) or {}
    row["missing_coarse_grain_breakdown"] = not all(
        c in dist_qty for c in ["Barley", "Bajra", "Maize", "Jowar", "Ragi", "Kodo"]
    )
    row["has_zero_transactions"] = (row.get("total_e_transaction") or 0) == 0
    row["source_file"] = str(path)

    return row


def consolidate(raw_dir: Path, out_path: Path):
    files = sorted(raw_dir.rglob("*.json"))
    log.info("Found %s raw FPS JSON files under %s", len(files), raw_dir)

    if not files:
        log.warning("No raw files found - nothing to consolidate. Run get_raw_data.py first.")
        return

    rows = []
    n_failed_to_load = 0
    for path in files:
        try:
            rows.append(load_one_file(path))
        except Exception as exc:  # noqa: BLE001
            n_failed_to_load += 1
            log.error("Could not parse %s: %s", path, exc)

    if n_failed_to_load:
        log.warning("%s file(s) could not be parsed and were skipped.", n_failed_to_load)

    df = pd.DataFrame(rows)

    # Standardise column order: identifiers first, then everything else sorted
    id_cols = ["year", "month", "state", "district", "fps_id", "fps_name"]
    other_cols = sorted(c for c in df.columns if c not in id_cols)
    df = df[id_cols + other_cols]

    # Ensure consistent dtypes: fps_id as string (leading structure matters,
    # not a numeric quantity), numeric columns as numeric.
    df["fps_id"] = df["fps_id"].astype(str)
    numeric_cols = [
        c for c in df.columns
        if c not in id_cols
        and not c.startswith("is_") and not c.startswith("missing_") and not c.startswith("has_")
        and c not in ("scrape_status", "scrape_notes", "source_file")
    ]
    for c in numeric_cols:
        df[c] = pd.to_numeric(df[c], errors="coerce")

    df = df.sort_values(["year", "month", "district", "fps_id"]).reset_index(drop=True)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_path, index=False)

    log.info("Wrote %s rows x %s columns to %s", len(df), len(df.columns), out_path)
    log.info(
        "Data quality summary: %s failed scrapes, %s partial scrapes, %s rows with zero transactions",
        int(df["is_failed_scrape"].sum()),
        int(df["is_partial_scrape"].sum()),
        int(df["has_zero_transactions"].sum()),
    )


def parse_args():
    parser = argparse.ArgumentParser(description="Consolidate raw FPS JSON files into one CSV.")
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_PATH)
    return parser.parse_args()


def main():
    args = parse_args()
    consolidate(args.raw_dir, args.out)


if __name__ == "__main__":
    main()
