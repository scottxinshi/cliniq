# Databricks notebook source
# MAGIC %md
# MAGIC # 02 · Compare Fingerprint (run once, in either AZ)
# MAGIC
# MAGIC Compares the AZ1 and AZ2 fingerprint files. It only uses pandas, so a single-node cluster or Serverless is enough.
# MAGIC Both fingerprint folders must be readable: usually you pull from GitHub into the Git folder, then point `left` / `right` at `out/AZ1` and `out/AZ2`.
# MAGIC
# MAGIC Exit codes: `0` = match, `1` = data mismatch, `2` = parameters incompatible (results not comparable).

# COMMAND ----------

dbutils.widgets.text("left", "/Workspace/Users/<you>/az_recon/out/AZ1", "1. AZ1 fingerprint folder")
dbutils.widgets.text("right", "/Workspace/Users/<you>/az_recon/out/AZ2", "2. AZ2 fingerprint folder")
dbutils.widgets.text("out_dir", "/Workspace/Users/<you>/az_recon/out/compare", "3. Comparison output folder")
dbutils.widgets.dropdown("fail_job_on_mismatch", "false", ["true", "false"], "4. Fail the Job on mismatch")

left, right, out_dir = (dbutils.widgets.get(k).strip() for k in ("left", "right", "out_dir"))
fail_job = dbutils.widgets.get("fail_job_on_mismatch") == "true"

# COMMAND ----------

import os, sys, importlib
nb_dir = os.getcwd()
if nb_dir not in sys.path:
    sys.path.insert(0, nb_dir)

import compare_fingerprint as c
importlib.reload(c)

code = c.main(["--left", left, "--right", right, "--out-dir", out_dir])
print({0: "✅ MATCH", 1: "❌ MISMATCH", 2: "⛔ CONFIG INCOMPATIBLE"}[code])

# COMMAND ----------

# MAGIC %md
# MAGIC ## Report

# COMMAND ----------

report_dir = out_dir if not out_dir.startswith("dbfs:/") else "/dbfs/" + out_dir[6:].lstrip("/")
with open(os.path.join(report_dir, "report.md"), encoding="utf-8") as f:
    report_md = f.read()

# Databricks has no direct API to render a markdown string; convert it to HTML with the markdown
# library, or print the raw text if the library is not installed
try:
    import markdown
    displayHTML(markdown.markdown(report_md, extensions=["tables", "fenced_code"]))
except ImportError:
    print(report_md)

# COMMAND ----------

# MAGIC %md
# MAGIC ## Details (shown only when present)

# COMMAND ----------

import pandas as pd
for name in ["schema_diff.csv", "bucket_diff.csv", "column_diff.csv", "record_diff.csv"]:
    path = os.path.join(report_dir, name)
    if os.path.exists(path):
        df = pd.read_csv(path, dtype=str)
        print(f"=== {name}: {len(df):,} rows")
        if len(df):
            display(df)

# COMMAND ----------

# MAGIC %md
# MAGIC ## Next steps
# MAGIC - **Bucket level has FAILs**: copy the bucket list from the report's **Next step** into the `buckets` widget of `01_generate_fingerprint`, set `level` to `column`, and run it once in each AZ.
# MAGIC - **Column level has identified the columns**: to find the exact records, set `level` to `record` and run again.
# MAGIC - **Record level has results**: in each AZ, use `03_lookup_keys` to map `key_hmac` back to the real keys.

# COMMAND ----------

if fail_job and code != 0:
    raise Exception(f"Reconciliation failed with exit code {code}. See {report_dir}/report.md")
dbutils.notebook.exit(str(code))
