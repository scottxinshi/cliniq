"""
generate_fingerprint.py
=======================

Purpose
-------
Run the *exact same* code in AZ1 and in AZ2. It compresses a large table
(hundreds of millions of rows) into a small set of "fingerprint" files (a few MB).
The fingerprint files are uploaded to GitHub and compared with compare_fingerprint.py.
Throughout the process:
  - neither AZ ever needs to load the other AZ's data;
  - the uploaded files contain no raw business data (only aggregated hashes / HMACs).

Levels
------
  --level bucket  : Round 1, full table. One row per bucket: row_count + hash_sum.
  --level column  : Round 2, FAILED buckets only. One hash_sum per bucket x column,
                    used to find WHICH COLUMN differs.
  --level record  : Round 3, FAILED buckets only. One row per record: HMAC(key) + HMAC(row),
                    used to find WHICH RECORDS are missing / extra / changed. Requires an HMAC secret.

Key design decisions (context for Copilot)
------------------------------------------
1. Normalize before hashing:
   - all timestamps are formatted in UTC (spark.sql.session.timeZone is set to UTC explicitly);
   - float/double values are rounded to --float-scale and cast to a fixed-precision decimal string,
     so 0.1 and 0.10000000000000001 produce the same value;
   - map values are sorted by key (map serialization order is not deterministic);
   - NULL and the string "null" stay distinguishable through to_json (null vs "null").
2. Buckets are assigned from the business key (--key). Key values are cast to string before
   xxhash64, so an int key in AZ1 and a bigint key in AZ2 still land in the same bucket.
   Rows whose key columns are all NULL go to bucket_id = -1, and their count is reported in the manifest.
3. Aggregation inside a bucket is order-independent: take the first 60 bits of each row's
   SHA-256, convert to an integer, and SUM. We do NOT use sort_array(collect_list(...)). Benefits:
   - no sort and no need to collect a whole bucket on one executor, so skew cannot cause OOM;
   - duplicate records are counted correctly (multiset semantics);
   - a 60-bit sum cannot overflow decimal(38,0) (2^60 x 1e10 ~= 1.2e28 < 1e38).
4. Uploaded files only contain bucket_id, counts, hash sums, column names and HMACs.
   The record level must use a keyed HMAC, because a plain SHA-256 of a low-entropy field
   (card number, SIN, amount) can be reversed by brute force.

Using this on Databricks
------------------------
  - Interactive: open the notebook 01_generate_fingerprint in the same folder, fill in the widgets, Run all (recommended).
  - Job: a Python script task pointing at this file, with the command-line arguments below as Parameters;
    or a Notebook task pointing at 01_generate_fingerprint, passing widgets through base_parameters.
  - Requirements: DBR 13.3 LTS+ (Unity Catalog). The record level uses a pandas_udf,
    which needs DBR 14.3+ on UC shared clusters. Serverless also works.

Examples (command-line arguments; the notebook widgets map one-to-one to these)
-------------------------------------------------------------------------------
  # Round 1: bucket fingerprint of the full table
  python generate_fingerprint.py --az AZ1 --table catalog.schema.fact_txn \
      --key transaction_id --where "business_date <= '2026-12-09'" \
      --exclude-cols _ingest_ts,_rescued_data --output-dir /Volumes/recon/out

  # Round 2: column-level drill-down on FAILED buckets only
  python generate_fingerprint.py ...same arguments... --level column --buckets 2,3

  # Round 3: record-level drill-down (needs an HMAC secret; both AZs must use the same secret)
  python generate_fingerprint.py ...same arguments... --level record --buckets 2,3 \
      --secret-scope recon --secret-key hmac_key

Important
---------
Both AZs must use the same Git commit and the same arguments (key / exclude-cols /
num-buckets / float-scale / where). compare_fingerprint.py checks manifest.json and refuses
to compare when they differ.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import json
import os
import subprocess
import sys
from typing import List, Optional

import pandas as pd
from pyspark.sql import Column, DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql import types as T

# Version of the normalization rules. Any change that alters hash results (new type handling,
# a different format) MUST bump this number. compare requires both sides to match.
NORMALIZATION_VERSION = 1

# First 15 hex characters of SHA-256 = 60 bits; converted to a decimal integer that can be summed safely
HASH_PREFIX_HEX_CHARS = 15
SUM_TYPE = T.DecimalType(38, 0)

# bucket_id = -1 is reserved for rows whose business key is NULL
NULL_KEY_BUCKET = -1


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------
def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Generate data fingerprints for cross-AZ reconciliation")
    p.add_argument("--az", required=True, help="Label of the current AZ, e.g. AZ1 / AZ2. Only used for output naming")
    p.add_argument("--table", required=True, help="Fully qualified table name, e.g. catalog.schema.fact_txn")
    p.add_argument("--key", required=True,
                   help="Business key; comma-separate multiple columns, e.g. transaction_id or account_id,txn_seq")
    p.add_argument("--where", default=None,
                   help="Data cutoff predicate (SQL). Must be identical on both sides, e.g. \"business_date <= '2026-12-09'\". "
                        "Prefer a business date over a Delta version (version numbers usually differ between AZs)")
    p.add_argument("--timestamp-as-of", default=None,
                   help="Optional: Delta TIMESTAMP AS OF, e.g. '2026-12-10 00:00:00'")
    p.add_argument("--version-as-of", type=int, default=None,
                   help="Optional: Delta VERSION AS OF (only usable if both sides share the same version history)")
    p.add_argument("--exclude-cols", default="",
                   help="Columns excluded from comparison (comma-separated), e.g. AZ-specific _ingest_ts, _rescued_data")
    p.add_argument("--num-buckets", type=int, default=16384, help="Number of buckets. Must be identical on both sides")
    p.add_argument("--float-scale", type=int, default=6, help="Decimal places kept for float/double columns")
    p.add_argument("--level", choices=["bucket", "column", "record"], default="bucket")
    p.add_argument("--buckets", default=None,
                   help="Column / record level only: process these buckets, comma-separated, e.g. 2,3,-1")
    p.add_argument("--max-records", type=int, default=2_000_000,
                   help="Safety limit on record-level output rows, to avoid pulling too much data to the driver")
    p.add_argument("--output-dir", required=True,
                   help="Output root, e.g. /Volumes/recon/out. A <az>/ subfolder is created under it")
    p.add_argument("--secret-scope", default=None, help="Databricks secret scope (record level)")
    p.add_argument("--secret-key", default=None, help="Databricks secret key (record level)")
    p.add_argument("--git-commit", default=None, help="Git commit of this code; auto-detected if omitted")
    return p.parse_args(argv)


def split_csv(s: Optional[str]) -> List[str]:
    return [x.strip() for x in (s or "").split(",") if x.strip()]


# ---------------------------------------------------------------------------
# Load the data snapshot
# ---------------------------------------------------------------------------
def load_snapshot(spark: SparkSession, args: argparse.Namespace) -> DataFrame:
    """Load the snapshot defined by the arguments. Both AZs must use exactly the same cutoff."""
    if args.version_as_of is not None:
        df = spark.sql(f"SELECT * FROM {args.table} VERSION AS OF {args.version_as_of}")
    elif args.timestamp_as_of:
        df = spark.sql(f"SELECT * FROM {args.table} TIMESTAMP AS OF '{args.timestamp_as_of}'")
    else:
        df = spark.table(args.table)
    if args.where:
        df = df.where(args.where)
    return df


# ---------------------------------------------------------------------------
# Normalization: turn every column into a string representation that is stable across AZs
# ---------------------------------------------------------------------------
def normalize(col_name: str, dtype: T.DataType, float_scale: int) -> Column:
    """
    Returns a STRING expression (NULL stays NULL).
    Rule: the same logical value must produce exactly the same string in both AZs.
    If you find a new false positive (same logical value, different hash), add a rule here
    and bump NORMALIZATION_VERSION.
    """
    c = F.col(f"`{col_name}`")

    if isinstance(dtype, (T.FloatType, T.DoubleType)):
        # NaN / +-Infinity cannot be cast to Decimal, so handle them separately;
        # everything else is rounded and cast to a fixed-precision decimal string
        return (
            F.when(c.isNull(), F.lit(None).cast("string"))
            .when(F.isnan(c), F.lit("NaN"))
            .when(c == F.lit(float("inf")), F.lit("Infinity"))
            .when(c == F.lit(float("-inf")), F.lit("-Infinity"))
            .otherwise(F.round(c, float_scale).cast(T.DecimalType(38, float_scale)).cast("string"))
        )

    if isinstance(dtype, (T.TimestampType, T.TimestampNTZType)):
        # The session time zone is pinned to UTC in main(); keep microseconds
        return F.date_format(c, "yyyy-MM-dd HH:mm:ss.SSSSSS")

    if isinstance(dtype, T.DateType):
        return F.date_format(c, "yyyy-MM-dd")

    if isinstance(dtype, T.BinaryType):
        return F.base64(c)

    if isinstance(dtype, T.MapType):
        # Map serialization order is not deterministic -> sort entries by key, then to_json
        return F.to_json(F.array_sort(F.map_entries(c)))

    if isinstance(dtype, (T.ArrayType, T.StructType)):
        # Note: floats / timestamps INSIDE nested structures are not normalized by the rules above.
        # If nested fields cause false positives, expand them recursively here.
        return F.to_json(c)

    # string / integer types / decimal / boolean: cast to string directly.
    # Decimals with different scales (decimal(10,2) vs decimal(12,4)) produce different strings;
    # the schema comparison is responsible for catching that.
    return c.cast("string")


def hash60(expr: Column) -> Column:
    """SHA-256 a string expression, take the first 60 bits as decimal(38,0) for an order-independent SUM."""
    return F.conv(F.substring(F.sha2(expr, 256), 1, HASH_PREFIX_HEX_CHARS), 16, 10).cast(SUM_TYPE)


# ---------------------------------------------------------------------------
# Build a DataFrame with bucket_id and row_payload
# ---------------------------------------------------------------------------
def prepare(df: DataFrame, key_cols: List[str], compare_cols: List[str],
            num_buckets: int, float_scale: int) -> DataFrame:
    """
    Output columns:
      bucket_id    : computed from the business key; the same record always lands in the same bucket on both sides
      key_payload  : normalized JSON of the key (used for HMAC at record level)
      row_payload  : normalized JSON of the whole row (excluded columns removed), columns sorted by name
      n_<i>        : normalized value of each compared column (used at column level)
    """
    types = {f.name: f.dataType for f in df.schema.fields}

    # Internal aliases n_0, n_1 ... avoid issues with special characters / case in column names;
    # the alias -> name mapping is rebuilt from compare_cols
    norm_exprs = [normalize(c, types[c], float_scale).alias(f"n_{i}") for i, c in enumerate(compare_cols)]
    key_norm = [normalize(k, types[k], float_scale).alias(k) for k in key_cols]

    # to_json drops NULL fields by default; ignoreNullFields=false keeps them,
    # so {"a":null} and {"a":"null"} are different payloads
    json_opts = {"ignoreNullFields": "false"}

    key_struct = F.struct(*key_norm)
    all_keys_null = F.lit(True)
    for k in key_cols:
        all_keys_null = all_keys_null & F.col(f"`{k}`").isNull()

    out = df.select(
        F.when(all_keys_null, F.lit(NULL_KEY_BUCKET))
         .otherwise(F.pmod(F.xxhash64(*[k_expr for k_expr in key_norm]), F.lit(num_buckets)))
         .cast("int").alias("bucket_id"),
        F.to_json(key_struct, json_opts).alias("key_payload"),
        *norm_exprs,
    )
    row_struct = F.struct(*[F.col(f"n_{i}").alias(c) for i, c in enumerate(compare_cols)])
    return out.withColumn("row_payload", F.to_json(row_struct, json_opts))


# ---------------------------------------------------------------------------
# Fingerprints for the three levels
# ---------------------------------------------------------------------------
def bucket_level(prepared: DataFrame) -> pd.DataFrame:
    """One row per bucket: row_count + hash_sum. At most num_buckets + 1 rows, safe to toPandas."""
    res = prepared.groupBy("bucket_id").agg(
        F.count(F.lit(1)).alias("row_count"),
        F.sum(hash60(F.col("row_payload"))).cast("string").alias("hash_sum"),  # string keeps full precision in CSV
    )
    return res.orderBy("bucket_id").toPandas()


def column_level(prepared: DataFrame, compare_cols: List[str]) -> pd.DataFrame:
    """
    One hash_sum per bucket x column.
    Each single-column payload is wrapped as to_json(struct(v)) so NULL and the string "null" stay distinct.
    """
    aggs = [
        F.sum(hash60(F.to_json(F.struct(F.col(f"n_{i}").alias("v")), {"ignoreNullFields": "false"})))
         .cast("string").alias(f"n_{i}")
        for i in range(len(compare_cols))
    ]
    wide = prepared.groupBy("bucket_id").agg(*aggs).toPandas()
    long = wide.melt(id_vars="bucket_id", var_name="col_alias", value_name="col_hash_sum")
    alias_to_name = {f"n_{i}": c for i, c in enumerate(compare_cols)}
    long["column_name"] = long["col_alias"].map(alias_to_name)
    return long[["bucket_id", "column_name", "col_hash_sum"]].sort_values(["bucket_id", "column_name"])


def record_level(prepared: DataFrame, secret: bytes, max_records: int) -> pd.DataFrame:
    """
    One row per record: bucket_id, key_hmac, row_hmac.
    HMACs are computed on executors (pandas_udf); raw keys / values never leave Spark.
    To map key_hmac back to the real key inside this AZ, see the notebook 03_lookup_keys.
    """
    n = prepared.count()
    if n > max_records:
        raise SystemExit(
            f"[ERROR] Record level would output {n:,} rows, above --max-records={max_records:,}. "
            f"Narrow --buckets, or use --level column first."
        )

    @F.pandas_udf(T.StringType())
    def hmac_udf(s: pd.Series) -> pd.Series:
        return s.map(lambda v: None if v is None else
                     hmac.new(secret, v.encode("utf-8"), hashlib.sha256).hexdigest())

    res = prepared.select(
        "bucket_id",
        hmac_udf(F.col("key_payload")).alias("key_hmac"),
        hmac_udf(F.col("row_payload")).alias("row_hmac"),
    )
    return res.toPandas().sort_values(["bucket_id", "key_hmac", "row_hmac"])


# ---------------------------------------------------------------------------
# Helpers: secret, git commit, output
# ---------------------------------------------------------------------------
def get_secret(args: argparse.Namespace) -> Optional[bytes]:
    """Databricks secret first; for local tests, the FP_HMAC_SECRET environment variable.
    Never hard-code the secret or pass it as a plain-text argument."""
    if args.secret_scope and args.secret_key:
        try:
            from pyspark.dbutils import DBUtils  # Databricks runtime
            dbutils = DBUtils(SparkSession.getActiveSession())
            return dbutils.secrets.get(args.secret_scope, args.secret_key).encode("utf-8")
        except Exception as e:  # noqa: BLE001
            raise SystemExit(f"[ERROR] Cannot read Databricks secret: {e}")
    env = os.environ.get("FP_HMAC_SECRET")
    return env.encode("utf-8") if env else None


def secret_fingerprint(secret: Optional[bytes]) -> Optional[str]:
    """Lets compare confirm both sides used the same secret without revealing the secret."""
    if not secret:
        return None
    return hmac.new(secret, b"recon-secret-check", hashlib.sha256).hexdigest()[:16]


def detect_git_commit(explicit: Optional[str]) -> Optional[str]:
    if explicit:
        return explicit
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        return subprocess.check_output(["git", "-C", here, "rev-parse", "HEAD"],
                                       stderr=subprocess.DEVNULL, text=True).strip()
    except Exception:  # noqa: BLE001
        return None


def local_path(path: str) -> str:
    """
    Databricks path handling: pandas / open() need a "local style" path.
      /Volumes/...    -> unchanged (Unity Catalog Volume, recommended)
      /Workspace/...  -> unchanged (workspace files inside a Git folder; easy to commit to GitHub)
      dbfs:/xxx       -> /dbfs/xxx (legacy DBFS FUSE mount; may be unavailable on UC shared clusters / Serverless)
    """
    if path.startswith("dbfs:/"):
        return "/dbfs/" + path[len("dbfs:/"):].lstrip("/")
    return path


def write_outputs(out_dir: str, files: dict) -> None:
    out_dir = local_path(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    for name, obj in files.items():
        path = os.path.join(out_dir, name)
        if isinstance(obj, pd.DataFrame):
            obj.to_csv(path, index=False)
        else:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(obj, f, indent=2, ensure_ascii=False, default=str)
        print(f"[OK] wrote {path}")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main(argv: Optional[List[str]] = None, secret: Optional[bytes] = None) -> dict:
    """
    argv   : command-line argument list. In a Databricks notebook it is built from widgets
             (see 01_generate_fingerprint).
    secret : optional. A notebook can pass dbutils.secrets.get(...).encode() directly; takes precedence.
    returns: {"out_dir": ..., "files": [...], "stats": {...}} for display in the notebook.
    """
    args = parse_args(argv)
    # On Databricks a Spark session already exists (including Serverless / Spark Connect); reuse it
    spark = SparkSession.getActiveSession() or SparkSession.builder.getOrCreate()

    # Pin the time zone so timestamp formatting is identical in both AZs
    spark.conf.set("spark.sql.session.timeZone", "UTC")

    key_cols = split_csv(args.key)
    exclude = set(split_csv(args.exclude_cols))
    buckets = [int(b) for b in split_csv(args.buckets)] if args.buckets else None

    df = load_snapshot(spark, args)
    all_cols = df.columns
    missing = [c for c in key_cols + list(exclude) if c not in all_cols]
    if missing:
        raise SystemExit(f"[ERROR] These columns do not exist in the table: {missing}")

    # Compared columns are sorted by name to remove column-order differences; key columns are compared too
    compare_cols = sorted(c for c in all_cols if c not in exclude)

    prepared = prepare(df, key_cols, compare_cols, args.num_buckets, args.float_scale)
    if buckets is not None:
        prepared = prepared.where(F.col("bucket_id").isin(buckets))
    elif args.level != "bucket":
        print("[WARN] No --buckets given for column/record level; the full table will be processed and output may be large.")

    secret = secret or get_secret(args)
    if args.level == "record" and not secret:
        raise SystemExit("[ERROR] Record level requires an HMAC secret (--secret-scope/--secret-key or FP_HMAC_SECRET)")

    out_dir = os.path.join(args.output_dir, args.az)
    files: dict = {}

    # The schema is always written (it is tiny); compare checks the schema first
    files["schema.json"] = [
        {"name": f.name, "type": f.dataType.simpleString(), "nullable": f.nullable,
         "excluded": f.name in exclude}
        for f in sorted(df.schema.fields, key=lambda f: f.name)
    ]

    if args.level == "bucket":
        bdf = bucket_level(prepared)
        files["bucket_fingerprint.csv"] = bdf
        stats = {
            "total_row_count": int(bdf["row_count"].sum()),
            "null_key_row_count": int(bdf.loc[bdf.bucket_id == NULL_KEY_BUCKET, "row_count"].sum()),
            "bucket_count_non_empty": int(len(bdf)),
            "max_bucket_row_count": int(bdf["row_count"].max()) if len(bdf) else 0,
            "avg_bucket_row_count": float(bdf["row_count"].mean()) if len(bdf) else 0.0,
        }
    elif args.level == "column":
        files["column_fingerprint.csv"] = column_level(prepared, compare_cols)
        stats = {}
    else:
        files["record_fingerprint.csv"] = record_level(prepared, secret, args.max_records)
        stats = {}

    # Manifest: every parameter that affects the result; compare checks that both sides match
    files[f"manifest_{args.level}.json"] = {
        "az": args.az,
        "level": args.level,
        "table": args.table,
        "where": args.where,
        "timestamp_as_of": args.timestamp_as_of,
        "version_as_of": args.version_as_of,
        "key_columns": key_cols,
        "exclude_columns": sorted(exclude),
        "compare_columns": compare_cols,
        "num_buckets": args.num_buckets,
        "float_scale": args.float_scale,
        "buckets_filter": buckets,
        "normalization_version": NORMALIZATION_VERSION,
        "session_timezone": spark.conf.get("spark.sql.session.timeZone"),
        "spark_version": spark.version,
        "git_commit": detect_git_commit(args.git_commit),
        "secret_fingerprint": secret_fingerprint(secret),
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "stats": stats,
    }

    write_outputs(out_dir, files)

    if stats:
        print(json.dumps(stats, indent=2))
        # Sum aggregation cannot OOM on skew, but many NULL keys usually means the key choice is wrong
        if stats["total_row_count"] and stats["null_key_row_count"] / stats["total_row_count"] > 0.01:
            print("[WARN] More than 1% of rows have a NULL key (bucket -1). Check that --key is correct.")

    return {"out_dir": local_path(out_dir), "files": sorted(files), "stats": stats}


if __name__ == "__main__":
    main(sys.argv[1:])
