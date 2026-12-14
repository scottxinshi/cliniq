"""
compare_fingerprint.py
======================

Purpose
-------
Compare the fingerprint files that generate_fingerprint.py produced in AZ1 and AZ2.
Only needs plain Python + pandas (no Spark), so it can run locally, in CI (GitHub Actions)
or in either AZ. On Databricks, use the notebook 02_compare_fingerprint, which calls main()
in this file and displays the results.

Expected layout
---------------
  <left_dir>/   (e.g. out/AZ1)
      manifest_bucket.json, schema.json, bucket_fingerprint.csv
      [manifest_column.json, column_fingerprint.csv]   <- only after round 2
      [manifest_record.json, record_fingerprint.csv]   <- only after round 3
  <right_dir>/  (e.g. out/AZ2) same layout

Outputs (written to --out-dir)
------------------------------
  report.md            : human-readable summary (also suitable to hand to Copilot for follow-up)
  schema_diff.csv      : schema differences
  bucket_diff.csv      : all buckets that differ
  column_diff.csv      : bucket x column pairs that differ (if column-level files exist)
  record_diff.csv      : record HMACs that differ (if record-level files exist)

Exit codes (CI friendly)
------------------------
  0 = identical   1 = data mismatch   2 = configurations incompatible, results not comparable

Example
-------
  python compare_fingerprint.py --left out/AZ1 --right out/AZ2 --out-dir out/compare
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional, Tuple

import pandas as pd

# These manifest fields must match exactly, otherwise hashes are not comparable -> exit code 2
MUST_MATCH = [
    "key_columns", "exclude_columns", "compare_columns", "num_buckets",
    "float_scale", "normalization_version", "session_timezone", "where",
    "timestamp_as_of", "version_as_of", "buckets_filter",
]
# A mismatch on these fields is only a warning (e.g. the table name may differ between AZs)
SHOULD_MATCH = ["table", "git_commit", "spark_version"]

MAX_BUCKETS_IN_HINT = 50


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
def read_json(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def read_csv_str(path: str) -> pd.DataFrame:
    """Read every hash column as string so large integers are not converted to float and lose precision."""
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    if "bucket_id" in df.columns:
        df["bucket_id"] = df["bucket_id"].astype(int)
    if "row_count" in df.columns:
        df["row_count"] = df["row_count"].astype("int64")
    return df


def exists(d: str, name: str) -> bool:
    return os.path.exists(os.path.join(d, name))


# ---------------------------------------------------------------------------
# 1. Manifest compatibility check
# ---------------------------------------------------------------------------
def check_manifest(left: dict, right: dict, level: str) -> Tuple[List[str], List[str]]:
    errors, warnings = [], []
    for k in MUST_MATCH:
        if left.get(k) != right.get(k):
            errors.append(f"[{level}] `{k}` differs: left={left.get(k)!r} right={right.get(k)!r}")
    for k in SHOULD_MATCH:
        if left.get(k) != right.get(k):
            warnings.append(f"[{level}] `{k}` differs: left={left.get(k)!r} right={right.get(k)!r}")
    if level == "record" and left.get("secret_fingerprint") != right.get("secret_fingerprint"):
        errors.append("[record] The two sides used different HMAC secrets; record-level HMACs are not comparable")
    return errors, warnings


# ---------------------------------------------------------------------------
# 2. Schema comparison
# ---------------------------------------------------------------------------
def compare_schema(left: list, right: list) -> pd.DataFrame:
    """Returns differences: columns present on one side only, type differences, nullable differences.
    Column order does not matter."""
    l = pd.DataFrame(left).set_index("name")
    r = pd.DataFrame(right).set_index("name")
    rows = []
    for name in sorted(set(l.index) | set(r.index)):
        if name not in r.index:
            rows.append({"column": name, "issue": "ONLY_IN_LEFT", "left": l.at[name, "type"], "right": ""})
        elif name not in l.index:
            rows.append({"column": name, "issue": "ONLY_IN_RIGHT", "left": "", "right": r.at[name, "type"]})
        else:
            if l.at[name, "type"] != r.at[name, "type"]:
                rows.append({"column": name, "issue": "TYPE_DIFF",
                             "left": l.at[name, "type"], "right": r.at[name, "type"]})
            if bool(l.at[name, "nullable"]) != bool(r.at[name, "nullable"]):
                rows.append({"column": name, "issue": "NULLABLE_DIFF (warning)",
                             "left": l.at[name, "nullable"], "right": r.at[name, "nullable"]})
    return pd.DataFrame(rows, columns=["column", "issue", "left", "right"])


# ---------------------------------------------------------------------------
# 3. Bucket-level comparison
# ---------------------------------------------------------------------------
def compare_buckets(l: pd.DataFrame, r: pd.DataFrame) -> pd.DataFrame:
    """
    status:
      PASS                : count and hash both match
      COUNT_DIFF          : row counts differ (missing / extra / duplicate records)
      HASH_DIFF           : same row count, different content (values changed)
      ONLY_IN_LEFT/RIGHT  : the bucket has no data at all on the other side
    """
    m = l.merge(r, on="bucket_id", how="outer", suffixes=("_left", "_right"), indicator=True)

    def status(row) -> str:
        if row["_merge"] == "left_only":
            return "ONLY_IN_LEFT"
        if row["_merge"] == "right_only":
            return "ONLY_IN_RIGHT"
        if row["row_count_left"] != row["row_count_right"]:
            return "COUNT_DIFF"
        if row["hash_sum_left"] != row["hash_sum_right"]:
            return "HASH_DIFF"
        return "PASS"

    m["status"] = m.apply(status, axis=1)
    m = m.drop(columns="_merge").sort_values("bucket_id")
    m["row_count_left"] = m["row_count_left"].fillna(0).astype("int64")
    m["row_count_right"] = m["row_count_right"].fillna(0).astype("int64")
    m["count_delta"] = m["row_count_right"] - m["row_count_left"]
    return m


# ---------------------------------------------------------------------------
# 4. Column-level comparison
# ---------------------------------------------------------------------------
def compare_columns(l: pd.DataFrame, r: pd.DataFrame) -> pd.DataFrame:
    """Returns the (bucket_id, column_name) pairs whose hashes differ."""
    m = l.merge(r, on=["bucket_id", "column_name"], how="outer", suffixes=("_left", "_right"))
    diff = m[m["col_hash_sum_left"].fillna("") != m["col_hash_sum_right"].fillna("")]
    return diff.sort_values(["bucket_id", "column_name"])


# ---------------------------------------------------------------------------
# 5. Record-level comparison
# ---------------------------------------------------------------------------
def compare_records(l: pd.DataFrame, r: pd.DataFrame) -> pd.DataFrame:
    """
    Compare by key_hmac. One key can have several records (duplicates), so row_hmacs are compared as multisets.
    issue:
      ONLY_IN_LEFT / ONLY_IN_RIGHT : the key exists on one side only
      CONTENT_DIFF                 : the key exists on both sides, content differs
      DUPLICATE_DIFF               : the key exists on both sides, record counts differ (duplicates)
    """
    def agg(df: pd.DataFrame) -> pd.DataFrame:
        return (df.groupby(["bucket_id", "key_hmac"])["row_hmac"]
                  .agg(lambda s: tuple(sorted(s))).reset_index())

    m = agg(l).merge(agg(r), on=["bucket_id", "key_hmac"], how="outer",
                     suffixes=("_left", "_right"), indicator=True)
    rows = []
    for _, row in m.iterrows():
        if row["_merge"] == "left_only":
            issue = "ONLY_IN_LEFT"
        elif row["_merge"] == "right_only":
            issue = "ONLY_IN_RIGHT"
        elif row["row_hmac_left"] == row["row_hmac_right"]:
            continue
        elif len(row["row_hmac_left"]) != len(row["row_hmac_right"]):
            issue = "DUPLICATE_DIFF"
        else:
            issue = "CONTENT_DIFF"
        rows.append({
            "bucket_id": row["bucket_id"], "key_hmac": row["key_hmac"], "issue": issue,
            "n_left": 0 if not isinstance(row["row_hmac_left"], tuple) else len(row["row_hmac_left"]),
            "n_right": 0 if not isinstance(row["row_hmac_right"], tuple) else len(row["row_hmac_right"]),
        })
    return pd.DataFrame(rows, columns=["bucket_id", "key_hmac", "issue", "n_left", "n_right"])


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
def md_table(df: pd.DataFrame, max_rows: int = 30) -> str:
    if df.empty:
        return "_(none)_\n"
    shown = df.head(max_rows)
    header = "| " + " | ".join(map(str, shown.columns)) + " |"
    sep = "| " + " | ".join("---" for _ in shown.columns) + " |"
    body = "\n".join("| " + " | ".join(str(v) for v in row) + " |" for row in shown.itertuples(index=False))
    more = f"\n\n_... {len(df) - max_rows} more rows in CSV_" if len(df) > max_rows else ""
    return f"{header}\n{sep}\n{body}{more}\n"


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Compare fingerprints from two AZs")
    p.add_argument("--left", required=True, help="AZ1 fingerprint folder, e.g. out/AZ1")
    p.add_argument("--right", required=True, help="AZ2 fingerprint folder, e.g. out/AZ2")
    p.add_argument("--out-dir", required=True, help="Folder for comparison results")
    args = p.parse_args(argv)
    # Databricks path handling: dbfs:/ -> /dbfs/; /Volumes and /Workspace paths are used as-is
    for attr in ("left", "right", "out_dir"):
        v = getattr(args, attr)
        if v.startswith("dbfs:/"):
            setattr(args, attr, "/dbfs/" + v[len("dbfs:/"):].lstrip("/"))
    os.makedirs(args.out_dir, exist_ok=True)

    L, R = args.left, args.right
    report: List[str] = [f"# Cross-AZ Reconciliation Report\n\n- left: `{L}`\n- right: `{R}`\n"]
    errors: List[str] = []
    warnings: List[str] = []
    mismatch = False

    # ---- Manifest check (for every level that exists on both sides) ----
    levels = [lv for lv in ("bucket", "column", "record")
              if exists(L, f"manifest_{lv}.json") and exists(R, f"manifest_{lv}.json")]
    if not levels:
        print("[ERROR] No matching pair of manifest_*.json files found")
        return 2
    for lv in levels:
        e, w = check_manifest(read_json(os.path.join(L, f"manifest_{lv}.json")),
                              read_json(os.path.join(R, f"manifest_{lv}.json")), lv)
        errors += e
        warnings += w

    report.append("## 1. Config check\n")
    report.append("\n".join(f"- ❌ {e}" for e in errors) or "- ✅ Parameters match on both sides")
    report.append("\n" + "\n".join(f"- ⚠️ {w}" for w in warnings) + "\n")
    if errors:
        _write_report(args.out_dir, report)
        print("\n".join(errors))
        return 2

    # ---- Schema ----
    sdiff = compare_schema(read_json(os.path.join(L, "schema.json")), read_json(os.path.join(R, "schema.json")))
    hard_schema = sdiff[~sdiff["issue"].str.contains("warning")]
    mismatch |= not hard_schema.empty
    report.append("## 2. Schema\n")
    report.append(md_table(sdiff))
    sdiff.to_csv(os.path.join(args.out_dir, "schema_diff.csv"), index=False)

    # ---- Bucket ----
    failed_buckets: List[int] = []
    if "bucket" in levels:
        bl = read_csv_str(os.path.join(L, "bucket_fingerprint.csv"))
        br = read_csv_str(os.path.join(R, "bucket_fingerprint.csv"))
        bdiff = compare_buckets(bl, br)
        bad = bdiff[bdiff["status"] != "PASS"]
        failed_buckets = bad["bucket_id"].tolist()
        mismatch |= not bad.empty
        bad.to_csv(os.path.join(args.out_dir, "bucket_diff.csv"), index=False)

        report.append("## 3. Bucket level\n")
        report.append(
            f"- total rows: left={int(bl.row_count.sum()):,}  right={int(br.row_count.sum()):,}  "
            f"delta={int(br.row_count.sum() - bl.row_count.sum()):,}\n"
            f"- buckets compared: {len(bdiff):,}   failed: {len(bad):,}\n"
            f"- status breakdown: {bad['status'].value_counts().to_dict() if len(bad) else {}}\n"
        )
        report.append(md_table(bad[["bucket_id", "row_count_left", "row_count_right",
                                     "count_delta", "status"]]))
        if failed_buckets:
            hint = ",".join(map(str, failed_buckets[:MAX_BUCKETS_IN_HINT]))
            report.append(
                "\n**Next step**: in each AZ, run again with the same arguments as round 1, plus:\n\n"
                f"```\npython generate_fingerprint.py <same args> --level column --buckets {hint}\n```\n"
            )
            if len(failed_buckets) > MAX_BUCKETS_IN_HINT:
                report.append(f"\n> More than {MAX_BUCKETS_IN_HINT} buckets failed. This usually points to a "
                              "systematic issue (time zone, precision, one column different everywhere). "
                              "Check the schema and column-level results first.\n")

    # ---- Column ----
    if "column" in levels:
        cdiff = compare_columns(read_csv_str(os.path.join(L, "column_fingerprint.csv")),
                                read_csv_str(os.path.join(R, "column_fingerprint.csv")))
        mismatch |= not cdiff.empty
        cdiff.to_csv(os.path.join(args.out_dir, "column_diff.csv"), index=False)
        report.append("## 4. Column level\n")
        if not cdiff.empty:
            summary = (cdiff.groupby("column_name")["bucket_id"].nunique()
                            .sort_values(ascending=False).rename("failed_buckets").reset_index())
            report.append("Number of buckets in which each column differs "
                          "(a higher number suggests a systematic issue):\n\n")
            report.append(md_table(summary))
        else:
            report.append("_(none: if the bucket level shows COUNT_DIFF, records are missing or extra rather "
                          "than values differing; use the record level)_\n")

    # ---- Record ----
    if "record" in levels:
        rdiff = compare_records(read_csv_str(os.path.join(L, "record_fingerprint.csv")),
                                read_csv_str(os.path.join(R, "record_fingerprint.csv")))
        mismatch |= not rdiff.empty
        rdiff.to_csv(os.path.join(args.out_dir, "record_diff.csv"), index=False)
        report.append("## 5. Record level\n")
        report.append(f"- issues: {rdiff['issue'].value_counts().to_dict() if len(rdiff) else {}}\n\n")
        report.append(md_table(rdiff))
        report.append("\n> key_hmac must be mapped back to the real key inside each AZ; "
                      "use the notebook 03_lookup_keys.\n")

    report.append(f"\n## Result: {'❌ MISMATCH' if mismatch else '✅ MATCH'}\n")
    _write_report(args.out_dir, report)
    print(f"Result: {'MISMATCH' if mismatch else 'MATCH'}  -> {os.path.join(args.out_dir, 'report.md')}")
    return 1 if mismatch else 0


def _write_report(out_dir: str, parts: List[str]) -> None:
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(parts))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
