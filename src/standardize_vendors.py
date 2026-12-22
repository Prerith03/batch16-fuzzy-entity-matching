##############################################################################
# Script_name: standardize_vendors.py
#
# Objective: This script is designed to standardize messy supplier names on
# vendor invoices. It normalizes names with regular expressions, scores them
# against an approved master vendor list using rapidfuzz, loads high-confidence
# matches into PostgreSQL and routes unmatched or ambiguous invoices to a
# manual review CSV.
#
# Created by: Prerith M Philipose
#
# Created on: 21-12-2026
#
# Modified on: 21-12-2026
#
# Modified by: Prerith M Philipose
#
##############################################################################

# PSEUDOCODE:
# 1. Read database credentials, file paths and the auto-match threshold from the INI configuration file.
# 2. Set up logging to the terminal and a timestamped log file, connect to PostgreSQL and create the staging table.
# 3. Normalize every name (lowercase, expand abbreviations, strip legal suffixes and punctuation, collapse spaces).
# 4. Build a lookup of normalized master names mapped to (vendor_id, vendor_name).
# 5. For each invoice: an identical normalized name is an EXACT match (100.0), otherwise score it with rapidfuzz token_sort_ratio.
# 6. Route scores at or above the threshold to the matched set and everything else to the manual review set.
# 7. In one transaction: truncate the staging table and load the matched invoices.
# 8. Export the manual review CSV and log the run summary.

import configparser
import logging
import re
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
from rapidfuzz import fuzz, process
from sqlalchemy import URL, create_engine
from sqlalchemy import text as sql_text

# ----------------------------------------------------------------------
# PART A: Configuration, logging, schema initialization
# ----------------------------------------------------------------------

# Project root = parent of src/, so the script runs from any folder
BASE_DIR = Path(__file__).resolve().parent.parent

config = configparser.ConfigParser()
config.read(BASE_DIR / "config" / "settings.ini")

db = config["database"]
paths = config["paths"]
matching = config["matching"]

MASTER_CSV = BASE_DIR / paths["master_vendors_csv"]
INVOICES_CSV = BASE_DIR / paths["raw_invoices_csv"]
SQL_INIT_FILE = BASE_DIR / paths["sql_init_file"]
MANUAL_REVIEW_CSV = BASE_DIR / paths["manual_review_csv"]
LOG_FILE = BASE_DIR / paths["log_file"]

# fuzzy_matching.log -> fuzzy_matching_20261221_120000.log (one file per run)
LOG_FILE = LOG_FILE.with_name(f"{LOG_FILE.stem}_{datetime.now():%Y%m%d_%H%M%S}{LOG_FILE.suffix}")

AUTO_MATCH_THRESHOLD = matching.getfloat("auto_match_threshold")

# Make sure the log and output folders exist before anything is written
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
MANUAL_REVIEW_CSV.parent.mkdir(parents=True, exist_ok=True)

# Log to console and file (no print statements)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE),
    ],
)
log = logging.getLogger(__name__)

# URL.create handles special characters (like @) in the password safely
engine = create_engine(URL.create(
    "postgresql+psycopg2",
    username=db["user"],
    password=db["password"],
    host=db["host"],
    port=int(db["port"]),
    database=db["dbname"],
))

MATCHED_COLUMNS = [
    "invoice_id", "raw_vendor_name", "matched_vendor_id", "matched_vendor_name",
    "similarity_score", "match_method", "match_status",
    "invoice_amount_usd", "invoice_date",
]
REVIEW_COLUMNS = [
    "invoice_id", "raw_vendor_name", "invoice_amount_usd", "invoice_date",
    "candidate_vendor_id", "candidate_vendor_name", "similarity_score", "match_method",
]


def init_schema() -> None:
    """Run the DDL script inside a transaction so the staging table exists."""
    ddl = SQL_INIT_FILE.read_text()
    with engine.begin() as conn:
        conn.exec_driver_sql(ddl)
    log.info("Database schema verified/created from %s", SQL_INIT_FILE.name)


# ----------------------------------------------------------------------
# PART B: Regex normalization
# ----------------------------------------------------------------------

# Abbreviations are expanded BEFORE legal suffixes are stripped
ABBREVIATIONS = {"pharma": "pharmaceuticals", "res": "research"}

# \b word boundaries stop "ag" from damaging words such as "diagnostics"
LEGAL_SUFFIX_PATTERN = re.compile(
    r"\b(pvt|private|ltd|limited|inc|incorporated|llc|llp|corp|corporation|ag|gmbh)\b"
)


def normalize_vendor_name(text: str) -> str:
    """Remove casing, abbreviations, legal suffixes, punctuation and extra spaces."""
    if not isinstance(text, str):
        return ""

    cleaned = text.lower().strip()                                    # 1. lowercase + trim
    for abbreviation, full_form in ABBREVIATIONS.items():             # 2. expand abbreviations
        cleaned = re.sub(rf"\b{abbreviation}\b", full_form, cleaned)
    cleaned = LEGAL_SUFFIX_PATTERN.sub("", cleaned)                   # 3. drop legal suffixes
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)                    # 4. punctuation -> space
    return re.sub(r"\s+", " ", cleaned).strip()                       # 5. collapse whitespace


# ----------------------------------------------------------------------
# PART C: Fuzzy matching engine and threshold routing
# ----------------------------------------------------------------------

def load_master_lookup() -> dict:
    """Map each normalized master name to its original (vendor_id, vendor_name)."""
    master = pd.read_csv(MASTER_CSV, dtype=str).fillna("")
    master.columns = master.columns.str.strip()

    lookup = {}
    for row in master.itertuples(index=False):
        vendor_id = row.vendor_id.strip()
        vendor_name = row.vendor_name.strip()
        lookup[normalize_vendor_name(vendor_name)] = (vendor_id, vendor_name)

    log.info("Loaded %d master vendor(s)", len(lookup))
    return lookup


def load_invoices() -> pd.DataFrame:
    """Read the raw invoices and cast the amount and date columns."""
    invoices = pd.read_csv(INVOICES_CSV, dtype=str)
    invoices.columns = invoices.columns.str.strip()

    invoices["invoice_id"] = invoices["invoice_id"].str.strip()
    invoices["raw_vendor_name"] = invoices["raw_vendor_name"].fillna("").str.strip()
    invoices["invoice_amount_usd"] = pd.to_numeric(invoices["invoice_amount_usd"], errors="coerce")
    invoices["invoice_date"] = pd.to_datetime(invoices["invoice_date"], errors="coerce").dt.date

    # Amount and date are NOT NULL in the table, so unreadable rows are skipped and logged
    invalid = invoices["invoice_amount_usd"].isna() | invoices["invoice_date"].isna()
    if invalid.any():
        log.warning("Skipping %d invoice(s) with an unreadable amount or date", int(invalid.sum()))
        invoices = invoices[~invalid]

    log.info("Loaded %d invoice(s)", len(invoices))
    return invoices.reset_index(drop=True)


def match_vendor(raw_name: str, lookup: dict):
    """Return (vendor_id, vendor_name, score, method) for one raw vendor name."""
    cleaned = normalize_vendor_name(raw_name)

    # An identical normalized name is an EXACT match
    if cleaned in lookup:
        vendor_id, vendor_name = lookup[cleaned]
        return vendor_id, vendor_name, 100.0, "EXACT"

    # Otherwise use token_sort_ratio, which ignores word order
    result = None
    if cleaned:
        result = process.extractOne(cleaned, list(lookup.keys()), scorer=fuzz.token_sort_ratio)

    # extractOne returns None when there is nothing to compare, so check before unpacking
    if result is None:
        return None, None, 0.0, "FUZZY"

    matched_key, score, _index = result
    vendor_id, vendor_name = lookup[matched_key]
    return vendor_id, vendor_name, round(float(score), 2), "FUZZY"


def route_invoices(invoices: pd.DataFrame, lookup: dict):
    """Split invoices into auto-matched rows and manual-review rows."""
    matched, review = [], []

    for row in invoices.itertuples(index=False):
        vendor_id, vendor_name, score, method = match_vendor(row.raw_vendor_name, lookup)

        if score >= AUTO_MATCH_THRESHOLD:
            log.info("%s | %r -> %s %s (%.2f, %s)",
                     row.invoice_id, row.raw_vendor_name, vendor_id, vendor_name, score, method)
            matched.append({
                "invoice_id": row.invoice_id,
                "raw_vendor_name": row.raw_vendor_name,
                "matched_vendor_id": vendor_id,
                "matched_vendor_name": vendor_name,
                "similarity_score": score,
                "match_method": method,
                "match_status": "AUTO_MATCHED",
                "invoice_amount_usd": row.invoice_amount_usd,
                "invoice_date": row.invoice_date,
            })
        else:
            log.warning("%s | %r -> manual review (closest: %s, %.2f)",
                        row.invoice_id, row.raw_vendor_name, vendor_name, score)
            review.append({
                "invoice_id": row.invoice_id,
                "raw_vendor_name": row.raw_vendor_name,
                "invoice_amount_usd": row.invoice_amount_usd,
                "invoice_date": row.invoice_date,
                "candidate_vendor_id": vendor_id,
                "candidate_vendor_name": vendor_name,
                "similarity_score": score,
                "match_method": "REJECTED",
            })

    return (pd.DataFrame(matched, columns=MATCHED_COLUMNS),
            pd.DataFrame(review, columns=REVIEW_COLUMNS))


# ----------------------------------------------------------------------
# PART D: Persistence, review queue export, summary
# ----------------------------------------------------------------------

def persist(matched_df: pd.DataFrame) -> None:
    """Truncate and reload the staging table inside ONE transaction."""
    with engine.begin() as conn:
        conn.execute(sql_text("TRUNCATE TABLE stg_standardized_vendor_invoices"))
        if not matched_df.empty:
            matched_df.to_sql("stg_standardized_vendor_invoices", con=conn,
                              if_exists="append", index=False)


def main() -> int:
    log.info("Step 1/5: Initialize database schema")
    init_schema()

    log.info("Step 2/5: Load master vendors and raw invoices")
    lookup = load_master_lookup()
    invoices = load_invoices()

    log.info("Step 3/5: Normalize names and score matches (threshold %.1f)", AUTO_MATCH_THRESHOLD)
    matched_df, review_df = route_invoices(invoices, lookup)

    log.info("Step 4/5: Load auto-matched invoices into stg_standardized_vendor_invoices")
    persist(matched_df)
    log.info("Loaded %d auto-matched record(s)", len(matched_df))

    log.info("Step 5/5: Export manual review queue to %s", MANUAL_REVIEW_CSV.name)
    review_df.to_csv(MANUAL_REVIEW_CSV, index=False)

    exact_count = int((matched_df["match_method"] == "EXACT").sum())
    fuzzy_count = int((matched_df["match_method"] == "FUZZY").sum())
    log.info(
        "Summary: %d invoice(s) processed, %d exact match(es), %d fuzzy auto-match(es), "
        "%d routed to manual review",
        len(invoices), exact_count, fuzzy_count, len(review_df),
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log.exception("Vendor standardization failed")
        sys.exit(1)