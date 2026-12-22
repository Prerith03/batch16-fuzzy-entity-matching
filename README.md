# batch16-fuzzy-entity-matching

Standardizes messy vendor names on supplier invoices. Names are normalized with regular
expressions and scored against an approved master vendor list with `rapidfuzz`. High-confidence
matches are loaded into PostgreSQL, and unmatched or ambiguous invoices go to a manual review CSV.

## How it works
1. **Configuration:** credentials, file paths and the match threshold are read from `config/settings.ini`.
2. **Normalization** (`normalize_vendor_name`, applied to invoice names and master names alike):
   lowercase and trim, expand abbreviations (`pharma`, `res`), strip legal suffixes
   (`pvt`, `ltd`, `inc`, `llp`, `ag`, `gmbh`, and others) with word boundaries, replace punctuation
   with spaces, collapse whitespace.
3. **Matching:** an identical normalized name is an `EXACT` match (100.0). Otherwise
   `rapidfuzz.process.extractOne` with `fuzz.token_sort_ratio` finds the closest master vendor
   (`FUZZY`).
4. **Routing:** a score of 85.0 or higher (`auto_match_threshold`) loads into
   `stg_standardized_vendor_invoices`. A lower score is exported to
   `output/manual_review_vendors.csv` with the closest candidate vendor.
5. **Persistence:** the staging table is truncated and reloaded inside one transaction, so
   re-running the script is safe.
6. **Logging:** every step is logged to the console and to `logs/fuzzy_matching_<timestamp>.log`
   (one file per run).

## Project structure
```
config/     settings.example.ini (tracked), settings.ini (local, git-ignored)
data/incoming/   master_vendors.csv, raw_vendor_invoices.csv
sql/        create_vendor_match_tables.sql
src/        standardize_vendors.py
output/     manual_review_vendors.csv (generated, git-ignored)
logs/       run logs (generated, git-ignored)
```

## Setup
1. Install the dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Copy `config/settings.example.ini` to `config/settings.ini` and enter real database credentials.
3. Make sure the PostgreSQL database and user named in the config exist.

## Run
```bash
python src/standardize_vendors.py
```

## Expected result
For the sample data of 8 invoices:

| Outcome | Invoices | Count |
|---|---|---|
| Exact match, loaded to the database | INV-5001, INV-5002, INV-5005 | 3 |
| Fuzzy match (score of 85.0 or higher), loaded to the database | INV-5003, INV-5004, INV-5006 | 3 |
| Routed to manual review (score below 85.0) | INV-5007, INV-5008 | 2 |

- `stg_standardized_vendor_invoices` holds 6 rows.
- `output/manual_review_vendors.csv` holds 2 rows with the closest candidate vendor and score.

## Verify
```sql
SELECT invoice_id, raw_vendor_name, matched_vendor_id, matched_vendor_name,
       similarity_score, match_method, invoice_amount_usd, invoice_date
FROM stg_standardized_vendor_invoices ORDER BY invoice_id;
```

## Notes
- Re-running the script keeps the table at 6 rows.
- Credentials, logs and the output CSV are excluded from version control by `.gitignore`.