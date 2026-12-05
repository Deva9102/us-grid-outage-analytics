"""Export the dbt marts for Power BI (D70).

Small tables (mart_export.summary_tables in config/pipeline.yml) go to data/gold_exports/summary/
as CSV and are committed. Large tables (mart_export.release_tables) go to
data/gold_exports/release/ as Parquet; they are gitignored and published as assets of a GitHub
Release by scripts/publish_release.py. Rows are sorted on each table's key, so an unchanged mart
writes an identical file. data/gold_exports/summary/manifest.json lists every file with its rows,
columns, size and SHA-256, so a downloaded Parquet file can be checked.

The restoration forecast (D76) is exported alongside: gold_restoration_predictions joined to the
event keys and observed durations of gold_restoration_features goes to the release folder as
Parquet, and permutation importance and per-storm-family accuracy from docs/forecast_results.json
go to the summary folder as CSV. The export stops if the predictions do not reproduce the
headline metrics in that file, so the dashboard and docs/forecast_results.md always agree.

CSV conventions: comma separated, UTF-8, header row, empty field for NULL, true/false for
booleans, timestamps as YYYY-MM-DD HH:MM:SS in UTC. Parquet keeps the warehouse types
(timestamps in UTC without a zone, Snappy compression, which Power BI Desktop reads).

Engines:
    databricks  the marts in workspace.outages, through the SQL warehouse (credentials from .env)
    duckdb      the marts in a local DuckDB file built by make dbt-test-local

Usage:
    uv run python scripts/export_marts.py                     # or: make export
    uv run python scripts/export_marts.py --engine duckdb --duckdb-file build/duckdb/fixture.duckdb
        [--forecast-duckdb-file build/duckdb/full.duckdb]   # where the forecast tables live
    uv run python scripts/export_marts.py --forecast-only --engine duckdb   # refresh only the forecast files
"""

from __future__ import annotations

import argparse
import atexit
import hashlib
import json
import os
import sys
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.parquet as pq
from dotenv import load_dotenv

import pipeline_config

REPO_ROOT = Path(__file__).resolve().parent.parent


def databricks_reader():
    from databricks import sql

    load_dotenv(REPO_ROOT / ".env")
    missing = [k for k in ("DATABRICKS_SERVER_HOSTNAME", "DATABRICKS_HTTP_PATH", "DATABRICKS_TOKEN")
               if not os.environ.get(k)]
    if missing:
        raise SystemExit(f"Missing in .env: {', '.join(missing)}")
    conn = sql.connect(
        server_hostname=os.environ["DATABRICKS_SERVER_HOSTNAME"].strip().removeprefix("https://").rstrip("/"),
        http_path=os.environ["DATABRICKS_HTTP_PATH"].strip(),
        access_token=os.environ["DATABRICKS_TOKEN"].strip(),
    )
    atexit.register(conn.close)
    project = pipeline_config.load()["project"]

    prefix = f"{project['catalog']}.{project['schema']}."

    def query(sql: str) -> pa.Table:
        with conn.cursor() as cur:
            cur.execute(sql.format(prefix=prefix))
            return cur.fetchall_arrow()

    return query


def duckdb_reader(db_file: Path):
    import duckdb

    if not db_file.exists():
        raise SystemExit(f"{db_file} not found: build it with make dbt-test-local")
    con = duckdb.connect(str(db_file), read_only=True)
    con.execute("SET TimeZone = 'UTC'")
    return lambda sql: con.sql(sql.format(prefix="")).to_arrow_table()


FORECAST_SQL = """
WITH
-- One row per event, model and split: the p50 and p90 scored by forecast_model.py evaluate (D73)
predictions AS (
    SELECT event_id, model, eval_split, model_version, p50_hours, p90_hours
    FROM {prefix}gold_restoration_predictions
),
-- The keys Power BI relates on (county, start date, storm type) and the observed duration
features AS (
    SELECT event_id, fips_code, state_abbr, census_region, event_year, event_start, prediction_time,
           storm_type_at_start, storm_family_at_start, customers_out_at_prediction, duration_hours
    FROM {prefix}gold_restoration_features
)
SELECT
    p.event_id || '|' || p.model                AS prediction_key,
    p.event_id,
    p.model,
    p.eval_split,
    p.model_version,
    f.fips_code,
    f.state_abbr,
    f.census_region,
    CAST(f.event_year AS INT)                   AS event_year,
    CAST(f.event_start AS DATE)                 AS event_date,
    f.event_start,
    f.prediction_time,
    f.storm_type_at_start,
    f.storm_family_at_start,
    f.customers_out_at_prediction,
    p.p50_hours,
    p.p90_hours,
    f.duration_hours                            AS actual_hours,
    ABS(f.duration_hours - p.p50_hours)         AS abs_error_hours,
    f.duration_hours <= p.p90_hours             AS within_p90
FROM predictions AS p
INNER JOIN features AS f ON f.event_id = p.event_id
ORDER BY p.event_id, p.model
"""


def forecast_tables(query, results: dict) -> dict[str, pa.Table]:
    """The predictions joined to their event keys, checked against forecast_results.json (D76)."""
    pred = utc_naive(query(FORECAST_SQL))
    n = query("SELECT COUNT(*) AS n FROM {prefix}gold_restoration_predictions").column(0)[0].as_py()
    if pred.num_rows != n:
        raise SystemExit(f"gold_restoration_predictions has {n:,} rows but {pred.num_rows:,} joined to their features")
    versions = set(pc.unique(pred.column("model_version")).to_pylist())
    if versions != {results["version"]}:
        raise SystemExit(f"predictions are model {sorted(versions)}, forecast_results.json is {results['version']}: "
                         "run make forecast-evaluate on this engine")
    df = pred.select(["eval_split", "model", "abs_error_hours", "within_p90"]).to_pandas()
    for split, block in (("test", "test"), ("validation", "validation")):
        for model, want in results[block]["overall"].items():
            got = df[(df.eval_split == split) & (df.model == model)]
            if (len(got) != want["n"] or abs(got.abs_error_hours.mean() - want["mae_p50"]) > 1e-9
                    or abs(got.within_p90.mean() - want["coverage_p90"]) > 1e-9):
                raise SystemExit(f"{split} {model}: predictions do not reproduce forecast_results.json")

    importance = pa.Table.from_pylist([
        {"feature": r["feature"], "importance_rank": i, "model": "hgb", "eval_split": "test",
         "mae_p50_increase_hours": r["mae_p50_increase"], "mae_p50_increase_sd": r["mae_p50_sd"],
         "pinball_p90_increase_hours": r["pinball_p90_increase"], "pinball_p90_increase_sd": r["pinball_p90_sd"]}
        for i, r in enumerate(results["importance"], start=1)])
    coverage = pa.Table.from_pylist([
        {"eval_split": split, "storm_family": family, "model": model, "events": m["n"],
         "mae_p50_hours": m["mae_p50"], "median_abs_error_hours": m["medae_p50"],
         "pinball_p50": m["pinball_p50"], "pinball_p90": m["pinball_p90"], "coverage_p90": m["coverage_p90"]}
        for split in ("test", "validation")
        for family, by_model in sorted(results[split]["storm_family"].items())
        for model, m in sorted(by_model.items())])
    return {"release": pred, "importance": importance, "coverage": coverage}


def utc_naive(table: pa.Table) -> pa.Table:
    """Timestamps as UTC wall-clock values without a zone: Power BI reads them as plain datetimes."""
    for i, field in enumerate(table.schema):
        if pa.types.is_timestamp(field.type):
            col = table.column(i)
            if field.type.tz:
                col = pc.cast(col, pa.timestamp(field.type.unit, tz="UTC")).cast(pa.timestamp(field.type.unit))
            table = table.set_column(i, field.name, pc.cast(col, pa.timestamp("us")))
    return table


def write_csv(table: pa.Table, path: Path) -> None:
    cols = []
    for field, col in zip(table.schema, table.columns, strict=True):
        if pa.types.is_timestamp(field.type):
            col = pc.strftime(pc.cast(col, pa.timestamp("s"), safe=False), format="%Y-%m-%d %H:%M:%S")
        elif pa.types.is_boolean(field.type):
            col = pc.if_else(col, "true", "false")
        cols.append(col)
    out = pa.table(cols, names=table.column_names)
    pacsv.write_csv(out, path, pacsv.WriteOptions(quoting_style="needed"))


def describe(path: Path, table: pa.Table) -> dict:
    return {
        "file": path.relative_to(REPO_ROOT).as_posix(),
        "rows": table.num_rows,
        "bytes": path.stat().st_size,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "columns": {f.name: str(f.type) for f in table.schema},
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", choices=("databricks", "duckdb"), default="databricks")
    parser.add_argument("--duckdb-file", type=Path)
    parser.add_argument("--forecast-duckdb-file", type=Path, default=REPO_ROOT / "build" / "duckdb" / "full.duckdb",
                        help="DuckDB file with the forecast tables (engine duckdb); the dbt build has none")
    parser.add_argument("--forecast-only", action="store_true",
                        help="refresh only the forecast files and their manifest entries")
    args = parser.parse_args()
    if args.engine == "duckdb" and not args.duckdb_file and not args.forecast_only:
        parser.error("--duckdb-file is required with --engine duckdb")
    cfg = pipeline_config.load()["mart_export"]
    summary_dir = REPO_ROOT / cfg["summary_folder"]
    release_dir = REPO_ROOT / cfg["release_folder"]
    for folder in (summary_dir, release_dir):
        folder.mkdir(parents=True, exist_ok=True)
    if args.forecast_only:
        query = None
        manifest = json.loads((summary_dir / "manifest.json").read_text())
    else:
        query = databricks_reader() if args.engine == "databricks" else duckdb_reader(args.duckdb_file)
        manifest = {"engine": args.engine, "summary": {}, "release": {}}
    forecast_query = (query or databricks_reader()) if args.engine == "databricks" \
        else duckdb_reader(args.forecast_duckdb_file)

    def read(table: str, key: str) -> pa.Table:
        return query(f"SELECT * FROM {{prefix}}{table} ORDER BY {key}")
    limit = cfg["max_summary_mb"] * 1024 * 1024

    for table, key in ({} if args.forecast_only else cfg["summary_tables"]).items():
        data = utc_naive(read(table, key))
        path = summary_dir / f"{table}.csv"
        write_csv(data, path)
        if path.stat().st_size > limit:
            raise SystemExit(f"{path.name}: {path.stat().st_size / 1e6:.1f} MB is over mart_export.max_summary_mb; "
                             "move the table to release_tables")
        manifest["summary"][table] = describe(path, data)
        print(f"  summary  {table:<28} {data.num_rows:>8,} rows  {path.stat().st_size / 1e6:6.2f} MB")
    for table, key in ({} if args.forecast_only else cfg["release_tables"]).items():
        data = utc_naive(read(table, key))
        path = release_dir / f"{table}.parquet"
        pq.write_table(data, path, compression="snappy")
        manifest["release"][table] = describe(path, data)
        print(f"  release  {table:<28} {data.num_rows:>8,} rows  {path.stat().st_size / 1e6:6.2f} MB")
    fcfg = cfg["forecast"]
    results = json.loads((REPO_ROOT / fcfg["results_file"]).read_text())
    fc = forecast_tables(forecast_query, results)
    manifest["forecast_engine"] = args.engine
    for kind in ("importance", "coverage"):
        table, data = fcfg[f"{kind}_table"], fc[kind]
        path = summary_dir / f"{table}.csv"
        write_csv(data, path)
        manifest["summary"][table] = describe(path, data)
        print(f"  summary  {table:<28} {data.num_rows:>8,} rows  {path.stat().st_size / 1e6:6.2f} MB")
    table, data = fcfg["release_table"], fc["release"]
    path = release_dir / f"{table}.parquet"
    pq.write_table(data, path, compression="snappy")
    manifest["release"][table] = describe(path, data)
    print(f"  release  {table:<28} {data.num_rows:>8,} rows  {path.stat().st_size / 1e6:6.2f} MB")
    (summary_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"  {cfg['summary_folder']}/manifest.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
