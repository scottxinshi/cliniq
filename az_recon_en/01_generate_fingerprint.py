# Databricks notebook source
# MAGIC %md
# MAGIC # 01 · Generate Fingerprint (run once in AZ1 and once in AZ2)
# MAGIC
# MAGIC Compresses a large table into fingerprint files of a few MB without exporting any raw data. All core logic lives in `generate_fingerprint.py` in the same folder; this notebook only reads widgets, reads the secret, calls the module and shows the output.
# MAGIC
# MAGIC **Three rounds**
# MAGIC 1. `level = bucket`: run on the full table, upload the output to GitHub, then compare with `02_compare_fingerprint`.
# MAGIC 2. `level = column`: put the FAILED buckets from the compare report into `buckets` and run again.
# MAGIC 3. `level = record`: same FAILED buckets; requires the HMAC secret.
# MAGIC
# MAGIC **Except for `az` and `table`, every widget value must be identical in both AZs.** Otherwise compare refuses to compare (exit code 2).
# MAGIC
# MAGIC **Cluster requirements**: DBR 13.3 LTS or later (Unity Catalog). The record level uses a pandas UDF: UC shared clusters need DBR 14.3 or later; single-user clusters and Serverless both work.

# COMMAND ----------

# MAGIC %md
# MAGIC ## 1. Parameters (widgets)
# MAGIC When this runs as a Job, pass parameters with the same names through the Notebook task's `base_parameters`.

# COMMAND ----------

dbutils.widgets.text("az", "AZ1", "1. AZ label")
dbutils.widgets.text("table", "catalog.schema.fact_txn", "2. Table name")
dbutils.widgets.text("key", "transaction_id", "3. Business key (comma-separated)")
dbutils.widgets.text("where", "", "4. Data cutoff SQL (business_date recommended)")
dbutils.widgets.text("timestamp_as_of", "", "5. Delta TIMESTAMP AS OF (optional)")
dbutils.widgets.text("exclude_cols", "", "6. Excluded columns (comma-separated)")
dbutils.widgets.text("num_buckets", "16384", "7. Number of buckets")
dbutils.widgets.text("float_scale", "6", "8. Float decimal places")
dbutils.widgets.dropdown("level", "bucket", ["bucket", "column", "record"], "9. Level")
dbutils.widgets.text("buckets", "", "10. Only these buckets (column/record)")
dbutils.widgets.text("output_dir", "/Volumes/recon/default/fingerprints", "11. Output folder (Volume or Git folder)")
dbutils.widgets.text("secret_scope", "recon", "12. Secret scope (record)")
dbutils.widgets.text("secret_key", "hmac_key", "13. Secret key (record)")
dbutils.widgets.text("git_commit", "", "14. Git commit (optional, written to manifest)")

w = {name: dbutils.widgets.get(name).strip() for name in [
    "az", "table", "key", "where", "timestamp_as_of", "exclude_cols", "num_buckets",
    "float_scale", "level", "buckets", "output_dir", "secret_scope", "secret_key", "git_commit",
]}
w

# COMMAND ----------

# MAGIC %md
# MAGIC ## 2. Import the core module
# MAGIC Inside a Git folder (Repos), the notebook's folder is added to `sys.path` automatically. The code below adds it again as a safeguard and reloads the module, so edits to the `.py` file take effect without restarting the cluster.

# COMMAND ----------

import os, sys, importlib

nb_dir = os.getcwd()  # inside a Git folder this is the notebook's folder
if nb_dir not in sys.path:
    sys.path.insert(0, nb_dir)

import generate_fingerprint as g
importlib.reload(g)
print("loaded:", g.__file__, "| NORMALIZATION_VERSION =", g.NORMALIZATION_VERSION)

# COMMAND ----------

# MAGIC %md
# MAGIC ## 3. Read the HMAC secret (record level only)
# MAGIC The secret is only held in memory. The manifest stores a fingerprint of the secret, used to confirm both AZs used the same key.
# MAGIC Before first use, an admin must write **the same value into the workspace of each AZ**:
# MAGIC ```
# MAGIC databricks secrets create-scope recon
# MAGIC databricks secrets put-secret recon hmac_key
# MAGIC ```

# COMMAND ----------

secret = None
if w["level"] == "record":
    secret = dbutils.secrets.get(w["secret_scope"], w["secret_key"]).encode("utf-8")
    print("secret loaded (value redacted)")

# COMMAND ----------

# MAGIC %md
# MAGIC ## 4. Build arguments and run

# COMMAND ----------

argv = [
    "--az", w["az"], "--table", w["table"], "--key", w["key"],
    "--num-buckets", w["num_buckets"], "--float-scale", w["float_scale"],
    "--level", w["level"], "--output-dir", w["output_dir"],
]
# Optional arguments are passed only when set, so the manifest is identical to a command-line run
for widget, flag in [("where", "--where"), ("timestamp_as_of", "--timestamp-as-of"),
                     ("exclude_cols", "--exclude-cols"), ("buckets", "--buckets"),
                     ("git_commit", "--git-commit")]:
    if w[widget]:
        argv += [flag, w[widget]]

if w["level"] != "bucket" and not w["buckets"]:
    raise ValueError("For column / record level, fill in `buckets` (copy them from the compare report); "
                     "otherwise the full table is processed")

print("argv =", argv)
result = g.main(argv, secret=secret)
result

# COMMAND ----------

# MAGIC %md
# MAGIC ## 5. Review the output
# MAGIC Check this before uploading to GitHub: the files should contain only bucket_id, counts, hashes and column names, and **no business values at all**.

# COMMAND ----------

import pandas as pd, json

for f in result["files"]:
    path = os.path.join(result["out_dir"], f)
    print(f"\n=== {f}  ({os.path.getsize(path):,} bytes)")
    if f.endswith(".csv"):
        display(pd.read_csv(path, dtype=str).head(20))
    elif f.startswith("manifest"):
        print(json.dumps(json.load(open(path)), indent=2, ensure_ascii=False)[:3000])

# COMMAND ----------

# MAGIC %md
# MAGIC ## 6. Upload to GitHub
# MAGIC Two options:
# MAGIC - **Option A (recommended)**: set `output_dir` to a path inside the Git folder, e.g. `/Workspace/Users/<you>/az_recon/out`. After the run, commit and push from the Git folder UI.
# MAGIC - **Option B**: write to a Volume, then upload through your existing process after security approval.
# MAGIC
# MAGIC Once both sides are uploaded, run `02_compare_fingerprint`.
