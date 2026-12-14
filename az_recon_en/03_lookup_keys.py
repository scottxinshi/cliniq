# Databricks notebook source
# MAGIC %md
# MAGIC # 03 · Lookup Keys (run inside each AZ; do not upload the results)
# MAGIC
# MAGIC `record_diff.csv` contains only HMACs. Inside **this AZ**, this notebook recomputes `key_hmac` for every record in the FAILED buckets, matches them against `record_diff.csv`, and shows the corresponding real keys so you can investigate the root cause in the source table.
# MAGIC
# MAGIC ⚠️ **The output contains real keys. View it only in this AZ's notebook. Do not upload it to GitHub or paste it into Copilot.**
# MAGIC
# MAGIC The widget values below must be exactly the same as the ones used for round 3 of `01_generate_fingerprint` (`level = record`).

# COMMAND ----------

dbutils.widgets.text("table", "catalog.schema.fact_txn", "1. Table name (this AZ)")
dbutils.widgets.text("key", "transaction_id", "2. Business key")
dbutils.widgets.text("where", "", "3. Data cutoff SQL")
dbutils.widgets.text("timestamp_as_of", "", "4. Delta TIMESTAMP AS OF (optional)")
dbutils.widgets.text("exclude_cols", "", "5. Excluded columns")
dbutils.widgets.text("num_buckets", "16384", "6. Number of buckets")
dbutils.widgets.text("float_scale", "6", "7. Float decimal places")
dbutils.widgets.text("record_diff_path", "/Workspace/Users/<you>/az_recon/out/compare/record_diff.csv", "8. Path to record_diff.csv")
dbutils.widgets.text("secret_scope", "recon", "9. Secret scope")
dbutils.widgets.text("secret_key", "hmac_key", "10. Secret key")

w = {k: dbutils.widgets.get(k).strip() for k in [
    "table", "key", "where", "timestamp_as_of", "exclude_cols", "num_buckets",
    "float_scale", "record_diff_path", "secret_scope", "secret_key"]}

# COMMAND ----------

import os, sys, importlib, hmac, hashlib
import pandas as pd
from pyspark.sql import functions as F, types as T

nb_dir = os.getcwd()
if nb_dir not in sys.path:
    sys.path.insert(0, nb_dir)
import generate_fingerprint as g
importlib.reload(g)

# Must match generate: the time zone affects how timestamps are normalized
spark.conf.set("spark.sql.session.timeZone", "UTC")
secret = dbutils.secrets.get(w["secret_scope"], w["secret_key"]).encode("utf-8")

# COMMAND ----------

# MAGIC %md
# MAGIC ## 1. Read record_diff and find the buckets to scan

# COMMAND ----------

diff = pd.read_csv(g.local_path(w["record_diff_path"]), dtype=str)
diff["bucket_id"] = diff["bucket_id"].astype(int)
buckets = sorted(diff["bucket_id"].unique().tolist())
print(f"{len(diff):,} diff records across buckets: {buckets}")
display(diff["issue"].value_counts().rename_axis("issue").reset_index(name="n"))

# COMMAND ----------

# MAGIC %md
# MAGIC ## 2. Recompute key_hmac with exactly the same logic as generate
# MAGIC HMACs are computed on executors with a pandas UDF. Only the matching rows are brought back to the driver, never a whole bucket.

# COMMAND ----------

class _A:  # argument object expected by g.load_snapshot
    table = w["table"]; where = w["where"] or None
    timestamp_as_of = w["timestamp_as_of"] or None; version_as_of = None

df = g.load_snapshot(spark, _A)
key_cols = g.split_csv(w["key"])
exclude = set(g.split_csv(w["exclude_cols"]))
compare_cols = sorted(c for c in df.columns if c not in exclude)

prepared = (g.prepare(df, key_cols, compare_cols, int(w["num_buckets"]), int(w["float_scale"]))
              .where(F.col("bucket_id").isin(buckets)))

@F.pandas_udf(T.StringType())
def hmac_udf(s: pd.Series) -> pd.Series:
    return s.map(lambda v: None if v is None else hmac.new(secret, v.encode("utf-8"), hashlib.sha256).hexdigest())

targets = spark.createDataFrame(diff[["bucket_id", "key_hmac", "issue"]])
matched = (prepared.select("bucket_id", "key_payload", hmac_udf("key_payload").alias("key_hmac"))
                   .join(F.broadcast(targets), ["bucket_id", "key_hmac"], "inner")
                   .dropDuplicates(["bucket_id", "key_hmac"]))

# key_payload is the normalized JSON of the key; parse it back into key columns
key_schema = T.StructType([T.StructField(k, T.StringType()) for k in key_cols])
matched = matched.withColumn("k", F.from_json("key_payload", key_schema)).select(
    "issue", "bucket_id", *[F.col(f"k.{k}").alias(k) for k in key_cols], "key_hmac")
display(matched)

# COMMAND ----------

# MAGIC %md
# MAGIC ## 3. View the source records
# MAGIC Keys with `ONLY_IN_RIGHT` do not exist in this AZ (the left side), so they cannot be matched here. Run this notebook in the other AZ for those.

# COMMAND ----------

# Keys are matched with cast("string"), because key_payload holds normalized strings.
# This works for int / bigint / string keys. For timestamp or double keys, match using the
# expression produced by g.normalize() instead.
keys_df = matched.select(*key_cols).distinct()
raw = df.join(keys_df, [df[k].cast("string") == keys_df[k] for k in key_cols], "left_semi")
display(raw)

# COMMAND ----------

# MAGIC %md
# MAGIC ## 4. Getting help from Copilot (without sending raw values)
# MAGIC Share **column names, data types, issue types and counts** with Copilot, for example:
# MAGIC > "`amount` (double) differs in 3 buckets with issue type CONTENT_DIFF. Suggest PySpark diagnostic queries I can run separately in each AZ (for example per-date aggregates or precision checks) to find the root cause. The query output must not contain raw values."
