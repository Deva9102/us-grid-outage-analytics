"""The Power BI export (D70): every mart is exported once, and the CSV format Power BI reads."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pyarrow as pa
import yaml

import export_marts
import pipeline_config

REPO = Path(__file__).resolve().parent.parent


def test_every_mart_is_exported_once_on_a_documented_key():
    cfg = pipeline_config.load()["mart_export"]
    summary, release = cfg["summary_tables"], cfg["release_tables"]
    assert not set(summary) & set(release)
    models = {p.stem for p in (REPO / "dbt" / "models" / "marts").glob("*.sql")}
    assert set(summary) | set(release) == models
    docs = {m["name"]: m for m in yaml.safe_load((REPO / "dbt" / "models" / "marts" / "marts.yml").read_text())["models"]}
    for table, key in {**summary, **release}.items():
        key_col = next(c for c in docs[table]["columns"] if c["name"] == key)
        assert "unique" in str(key_col.get("data_tests", [])), f"{table}.{key} is not a unique key"


def test_committed_summary_matches_the_manifest():
    cfg = pipeline_config.load()["mart_export"]
    manifest = json.loads((REPO / cfg["summary_folder"] / "manifest.json").read_text())
    fc = cfg["forecast"]
    assert set(manifest["summary"]) == set(cfg["summary_tables"]) | {fc["importance_table"], fc["coverage_table"]}
    assert set(manifest["release"]) == set(cfg["release_tables"]) | {fc["release_table"]}
    for item in manifest["summary"].values():
        path = REPO / item["file"]
        lines = path.read_text().count("\n")
        assert lines == item["rows"] + 1, item["file"]


def test_csv_format(tmp_path):
    ts = pa.array([dt.datetime(2024, 7, 8, 14, 15, tzinfo=dt.UTC), None], pa.timestamp("us", tz="UTC"))
    table = pa.table({
        "fips_code": ["06037", "72113"],
        "flag": [True, None],
        "at": ts,
        "x": [1.5, None],
    })
    path = tmp_path / "t.csv"
    export_marts.write_csv(export_marts.utc_naive(table), path)
    assert path.read_text().splitlines() == [
        '"fips_code","flag","at","x"',
        '"06037","true","2024-07-08 14:15:00",1.5',
        '"72113",,,',
    ]


def _forecast_db(tmp_path):
    import duckdb

    path = tmp_path / "fc.duckdb"
    con = duckdb.connect(str(path))
    con.execute("""CREATE TABLE gold_restoration_features AS SELECT * FROM (VALUES
        ('e1', '06037', 'CA', 'West', 2025, TIMESTAMP '2025-01-01 23:30:00', TIMESTAMP '2025-01-02 01:30:00',
         'Flood', 'Flood', 500, 4.0),
        ('e2', '25025', 'MA', 'Northeast', 2025, TIMESTAMP '2025-02-01 10:00:00', TIMESTAMP '2025-02-01 12:00:00',
         'Heat', 'Heat', 300, 10.0))
        AS t(event_id, fips_code, state_abbr, census_region, event_year, event_start, prediction_time,
             storm_type_at_start, storm_family_at_start, customers_out_at_prediction, duration_hours)""")
    con.execute("""CREATE TABLE gold_restoration_predictions AS SELECT * FROM (VALUES
        ('e1', 2025, 'test', 'hgb', 3.0, 6.0, 'v1-x'), ('e2', 2025, 'test', 'hgb', 6.0, 8.0, 'v1-x'))
        AS t(event_id, event_year, eval_split, model, p50_hours, p90_hours, model_version)""")
    con.close()
    return export_marts.duckdb_reader(path)


def _results(mae, coverage):
    block = {"n": 2, "mae_p50": mae, "medae_p50": mae, "pinball_p50": 1.0, "pinball_p90": 1.0, "coverage_p90": coverage}
    return {"version": "v1-x", "importance": [
                {"feature": "growth_customers", "mae_p50_increase": 0.4, "mae_p50_sd": 0.01,
                 "pinball_p90_increase": 0.3, "pinball_p90_sd": 0.01}],
            "test": {"overall": {"hgb": block}, "storm_family": {"Flood": {"hgb": block}}},
            "validation": {"overall": {}, "storm_family": {}}}


def test_forecast_export_joins_keys_and_reproduces_the_metrics(tmp_path):
    import pytest

    query = _forecast_db(tmp_path)
    out = export_marts.forecast_tables(query, _results(mae=2.5, coverage=0.5))
    pred = out["release"].to_pylist()
    assert [r["prediction_key"] for r in pred] == ["e1|hgb", "e2|hgb"]
    assert pred[0]["fips_code"] == "06037" and str(pred[0]["event_date"]) == "2025-01-01"
    assert [r["actual_hours"] for r in pred] == [4.0, 10.0]
    assert [r["within_p90"] for r in pred] == [True, False]
    assert out["importance"].num_rows == 1 and out["coverage"].num_rows == 1
    with pytest.raises(SystemExit, match="do not reproduce"):
        export_marts.forecast_tables(query, _results(mae=2.0, coverage=0.5))
