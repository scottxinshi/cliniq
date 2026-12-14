# Cross-AZ Data Reconciliation (AZ1 vs AZ2)

> **Context for Copilot**: this project verifies that a large table (100M to 1B+ rows) is identical in two Azure AZs.
> Constraint: **raw data cannot be transferred between the AZs**; only small, security-approved files can be exchanged through GitHub.
> Each AZ therefore runs `generate_fingerprint.py` on its own to produce a fingerprint (a few MB), and `compare_fingerprint.py` compares the two.
> When changing the code, preserve: deterministic results on both sides, no raw values in any output, and the `NORMALIZATION_VERSION` rule (see below).

## Files

| File | Type | Where it runs | Purpose |
| --- | --- | --- | --- |
| `01_generate_fingerprint` | Databricks notebook | Once in AZ1 and once in AZ2 | Fill in widgets → generate fingerprints |
| `02_compare_fingerprint` | Databricks notebook | Either AZ | Compare both fingerprints and show the report |
| `03_lookup_keys` | Databricks notebook | Inside each AZ (results never uploaded) | Map record-level HMACs back to real keys |
| `generate_fingerprint.py` | Python module | Imported by 01 / 03; can also be a Job's Python script task | Core logic (PySpark) |
| `compare_fingerprint.py` | Python module | Imported by 02; can also run in GitHub Actions | Comparison logic (pandas) |

> The three `0x_*.py` files start with `# Databricks notebook source`, so a Git folder recognizes them as notebooks automatically.

## Databricks setup (one time)

1. **Git folder**: in the workspace of each AZ, create a Git folder (*Workspace → Create → Git folder*) from the same repo, on the same commit.
2. **Cluster**: DBR 13.3 LTS or later (Unity Catalog). The record level uses a pandas UDF: UC **shared** clusters need DBR 14.3 or later; single-user clusters and Serverless both work. Compare only needs pandas, so a single-node cluster is enough.
3. **HMAC secret** (record level only): write **the same value** in both AZs.
   ```bash
   databricks secrets create-scope recon
   databricks secrets put-secret recon hmac_key
   ```
4. **Output folder** (pick one):
   - A path inside the Git folder, e.g. `/Workspace/Users/<you>/az_recon/out`. After the run, commit and push from the Git folder UI. This is the simplest option.
   - A UC Volume, e.g. `/Volumes/recon/default/fingerprints`. Upload through your existing process after security approval.
   - `dbfs:/` paths also work (converted to `/dbfs/` automatically), but may be unavailable on UC shared clusters and Serverless.
5. **Running as a Job**: point a Notebook task at `01_generate_fingerprint` and use `base_parameters` with the same keys as the widgets (`az`, `table`, `key`, `where`, `level`, `buckets`, and so on).
   Setting `fail_job_on_mismatch=true` in `02_compare_fingerprint` makes the Job fail when the data does not match.

## Three-round workflow

```
Round 1 bucket : full table      → row_count + hash_sum per bucket  → find FAILED buckets
Round 2 column : FAILED buckets  → hash_sum per column              → find which columns differ
Round 3 record : FAILED buckets  → HMAC(key), HMAC(row)             → find which records differ
```

Each round: run `01_generate_fingerprint` in AZ1 and in AZ2 (**identical parameters**; only `az` and `table` may differ) → upload `out/<AZ>/` to GitHub → run `02_compare_fingerprint`.

The equivalent command lines (for a Job's Python script task or a local run):

```bash
# Round 1 (run once in each AZ)
python generate_fingerprint.py --az AZ1 --table cat.sch.fact_txn --key transaction_id \
  --where "business_date <= '2026-12-09'" --exclude-cols _ingest_ts,_rescued_data \
  --output-dir /Volumes/recon/out

# Compare
python compare_fingerprint.py --left out/AZ1 --right out/AZ2 --out-dir out/compare

# Rounds 2 / 3: report.md prints the exact command with --buckets filled in
python generate_fingerprint.py <same args> --level column --buckets 19,38,46
python generate_fingerprint.py <same args> --level record --buckets 19,38,46 \
  --secret-scope recon --secret-key hmac_key
```

Compare exit codes: `0` match, `1` data mismatch, `2` parameters incompatible (results not comparable).

## Key design decisions (read before changing the code)

1. **Normalization** (`normalize()`): timestamps in UTC, floats rounded to `--float-scale`, maps sorted by key, NULL distinguishable from `"null"`.
   Any change that alters hash results must bump `NORMALIZATION_VERSION`, and both AZs must upgrade together.
2. **Bucket assignment**: the business key is normalized to a string before `xxhash64`, so an int vs bigint type difference cannot put the same record in different buckets. Rows with a NULL key go to `bucket_id = -1`.
3. **Order-independent aggregation**: `SUM(first 60 bits of SHA-256)` instead of `sort_array(collect_list())`. No sorting, no OOM under skew, and duplicate records are counted.
4. **Security**: bucket and column levels only output aggregated hashes. The record level uses HMAC-SHA256 (key stored in a Databricks secret, the same key in both AZs) so low-entropy fields cannot be brute-forced. The manifest only stores a fingerprint of the secret, never the secret itself.

## Known false-positive sources

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| Almost every bucket FAILs | Time zone, float precision, or one column rewritten everywhere | Check the column-level summary; the column failing in the most buckets is the root cause |
| Only `TYPE_DIFF`, all buckets PASS | Different types, same values (e.g. int vs bigint) | Usually acceptable; note it in the report |
| One column differs in every bucket | The column is generated per AZ (ingest time, run_id) | Add it to `--exclude-cols` |
| Decimal column mismatch | Different scales on each side (`1.5` vs `1.50`) | Check the schema diff; if needed, unify the scale in `normalize()` |
| False positives from floats/timestamps inside nested structs/arrays | Only top-level columns are normalized today | Handle them recursively in `normalize()` |

## Mapping key_hmac back to real keys inside an AZ

Use the notebook `03_lookup_keys`. Fill in its widgets with the same parameters as round 3 of generate, plus the path to `record_diff.csv`.
It recomputes the HMACs on executors, matches them, and shows only the matching keys and source records in the notebook.
**These results contain real data. Do not upload them and do not send them to Copilot.**
Records marked `ONLY_IN_RIGHT` exist only in the other AZ; run the same notebook there.

## Suggested prompts for continuing with Copilot

- "Read `out/compare/report.md` and `column_diff.csv`. Which columns look like systematic differences and which look isolated, and what checks should I run next?"
- "Column `amount` differs in N buckets. Suggest PySpark queries I can run in each AZ to find the root cause without exporting raw values."
- "Add a GitHub Actions workflow that runs `compare_fingerprint.py` when both `out/AZ1` and `out/AZ2` are updated, and fails the job if the exit code is not 0."

## Testing

Tested locally on 5,000 rows (PySpark 4.0), running all three notebooks against a simulated `dbutils` / `display`. Three real differences were injected: one changed value, one missing row, one duplicated row. Several kinds of noise that should *not* be flagged were also added: different column order, int vs bigint key, float noise around 1e-12, and map ordering.
Result: the three rounds narrowed it down to 3 buckets → column `amount` → 3 records (CONTENT_DIFF / ONLY_IN_LEFT / DUPLICATE_DIFF), and `03_lookup_keys` mapped them back to the exact transaction_ids. The noise produced no false positives.
Note that in this test the missing row and the duplicate cancel out, so the total row count still matches. **A row-count comparison alone would not catch this.**

> Environment note: PySpark 3.5 does not support pandas_udf on Python 3.13. The record level needs a Databricks Runtime (Python 3.10 to 3.12) or PySpark 4.x.
