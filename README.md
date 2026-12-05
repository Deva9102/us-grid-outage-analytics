# US Power Outages & Storm Impact

[![CI](https://github.com/Deva9102/us-grid-outage-analytics/actions/workflows/ci.yml/badge.svg)](https://github.com/Deva9102/us-grid-outage-analytics/actions/workflows/ci.yml)

I built an end-to-end pipeline that measures how storms drive power outages in every US county.
It covers 2022-2025: the DOE EAGLE-I outage feed at 15-minute intervals, matched to NOAA storm
events and benchmarked against EIA-861 utility reliability. It is for **utility storm operations
and reliability teams**: how long outages last after each kind of storm, which places keep getting
hit, how a utility compares with its peers, and how long an outage still in progress is likely to
last. The pipeline runs as a Databricks Job (Bronze, Silver, Gold) with quality gates after every
layer. dbt builds a star schema on top, a Power BI dashboard reads it, and a restoration-time
forecast is scored on 2025.

**Read more:** [findings](docs/findings.md) · [case study](docs/case_study.md) ·
[decisions log](docs/decisions.md) · [forecast model card](docs/model_card_restoration.md) ·
[data dictionary](docs/data_dictionary.md)

## Key findings

Every number comes from a query in `sql/analysis/` or from `docs/forecast_results.md`.
`make check-findings` reruns the queries and fails if any number has changed.

1. **2024 was twice as bad as 2022, and not because of coverage.** Customer-hours lost in 2024
   were **2.01x** the 2022 level in the same 3,006 counties that reported in every year.
2. **One hurricane outage dwarfs the rest.** Hurricane Beryl in Harris County TX cost
   **135.5 M customer-hours** over 255 hours, with 1,660,703 customers out at the peak.
   Hurricanes and tropical storms cause **18.1%** of all customer-hours from only **0.2%** of
   events.
3. **Large outages last days after hurricanes and winter storms, about a day after
   thunderstorms.** Outages with 10,000+ customers out last a median of **77 h** after tropical
   systems (one in ten lasts over 331 h), **50 h** after winter weather and **28 h** after
   thunderstorm wind.
4. **Eversource beats its peers; National Grid's Niagara Mohawk trails.** In 2025 Eversource's
   three companies ran at **0.62x-0.81x** the median SAIDI of very large utilities. Niagara Mohawk
   was at **1.32x**, ranking 43 of 62.
5. **Two hours into an outage, the forecast cuts restoration-time error by 12%.** On 57,235
   held-out 2025 outages, the gradient-boosting model's p50 error is **3.71 h**, against 4.22 h
   for the storm-and-region baseline. Its p90 bound covers **89.8%** of outages, against a 90%
   target.

## Dashboard

I built the dashboard by hand in Power BI Desktop from the exported marts. The data model and DAX
measures are in [`powerbi/`](powerbi/). Dashboard pages cover the 50 states and DC; findings
include Puerto Rico and the US Virgin Islands, so a few medians differ by about an hour (for
example 76 h vs 77 h for hurricanes).

**1. Overview:** customer-hours per year and the ten largest outages. 2024 stands out, driven
by Beryl, Helene and Milton.
![Overview](powerbi/screenshots/1_overview.jpeg)

**2. Where it hits hardest:** outage hours per 1,000 customers by state and county, one year at a
time.
![Where it hits hardest](powerbi/screenshots/2_where_it_hits_hardest.jpeg)

**3. Storms and restoration:** median restoration of large outages by storm type, and each
region's mix of causes.
![Storms and restoration](powerbi/screenshots/3_storms_restoration.png)

**4. Event detail:** a drill-through page for one outage, with its data-quality flags.
![Event detail](powerbi/screenshots/4_event_detail.jpeg)

**5. Utility benchmark:** SAIDI against the median of same-size peers, from EIA-861.
![Utility benchmark](powerbi/screenshots/5_utility_benchmark.png)

**6. Restoration forecast:** predicted against actual outage length, p90 coverage by storm type,
and what drives the prediction.
![Restoration forecast](powerbi/screenshots/6_restoration_forecast.jpeg)

**7. Data quality:** county coverage, footnoted rows and known limitations.
![Data quality](powerbi/screenshots/7_data_quality.jpeg)

## Architecture

```mermaid
flowchart LR
    subgraph Sources
        E[DOE EAGLE-I<br/>15-min county outages]
        N[NOAA Storm Events]
        I[EIA-861 SAIDI / SAIFI]
        O[DOE OE-417]
        C[US Census FIPS & regions]
    end
    subgraph Job["Databricks Job · workspace.outages"]
        B[Bronze<br/>raw as loaded]
        QB{{quality gate}}
        S[Silver<br/>unified, UTC, 5-digit FIPS]
        QS{{quality gate}}
        G[Gold<br/>events, storm match,<br/>reliability per 1,000]
        QG{{quality gate}}
        B --> QB --> S --> QS --> G --> QG
    end
    Sources --> B
    QG --> D[dbt marts<br/>star schema]
    QG --> F[Restoration forecast<br/>scikit-learn, p50 / p90]
    F --> D2[gold_restoration_predictions]
    D --> X[make export<br/>CSV + Parquet]
    D2 --> X
    X --> P[Power BI dashboard]
```

## Why these tools

- **Databricks (Free Edition, Unity Catalog):** a managed Spark warehouse and Job scheduler. All
  pipeline logic is SQL in one schema, partitioned by year and state to stay within quota.
- **SQL first:** the cleaning and event rules are readable and reviewable, and the same files run
  on Databricks and DuckDB.
- **DuckDB:** runs the real pipeline SQL locally and in CI on a small fixture, with no cloud
  access.
- **dbt:** a tested star schema on top of Gold, with lineage and docs, in portable SQL.
- **Python + uv:** downloads, orchestration and checks in a locked, project-local environment.
- **scikit-learn:** quantile gradient boosting and linear models for the p50 and p90 forecast.
- **Power BI:** the dashboard tool utility analytics teams already use.
- **GitHub Actions:** lint, tests and a dbt build on every push.

## Data quality approach

- **Decisions log:** every cleaning and design choice is in [docs/decisions.md](docs/decisions.md)
  (D1-D78), with what changed, why, and how many rows it affected.
- **Quality gates:** 123 checks in `sql/databricks/90_quality_checks.sql` run after Bronze,
  Silver and Gold. Row counts must match exactly, and a failed check stops the Job.
- **Tests:** pytest runs the real Databricks SQL in DuckDB on a fixture of real data and checks
  exact expected values. It also covers the quality gates and proves the forecast features never
  read past the prediction moment.
- **CI:** ruff, sqlfluff, pytest and a dbt build with its tests run on every push and pull request.
- **Reconciliation:** `scripts/reconcile_marts.py` checks that the dbt marts match Gold exactly,
  and `make check-findings` checks every published number against a fresh query run.
  Restatements are logged in [CHANGELOG.md](CHANGELOG.md).

## How to reproduce

Copy `.env.example` to `.env` and fill in the Databricks connection. Every tunable value lives in
`config/pipeline.yml`.

| Step | Target | What it does |
|---|---|---|
| 1 | `make setup` | Installs the uv environment and validates the config. |
| 2 | `make download` | Downloads every raw source into `data/raw/<source>/<year>/`. |
| 3 | `make test` | Fast pytest suite on `tests/fixtures/`; no cloud access needed. |
| 4 | `make pipeline` | Uploads the raw files and runs Bronze, Silver and Gold on Databricks with the quality gates. `make job-deploy` and `make job-run` run the same steps as a Databricks Job. |
| 5 | `make quality` | Reruns every quality check and logs the results. |
| 6 | `make dbt-build` | Builds and tests the dbt marts, then reconciles them with Gold. |
| 7 | `make forecast-features`, `make forecast-train`, `make forecast-evaluate` | Builds features, trains on 2022-2024 and scores once on 2025. |
| 8 | `make export` | Writes the summary CSVs (committed) and the large Parquet files for Power BI. |
| 9 | `make analysis`, `make check-findings` | Runs the analysis queries, renders the findings and checks every number. |

`make all` runs steps 1-6 and 8. `make test-slow` runs the full-data DuckDB checks, and `make help`
lists every target. The large Parquet exports (`fct_outage_events`,
`fct_restoration_predictions`) are rebuilt locally with `make export` and are not committed. The
committed `data/gold_exports/summary/manifest.json` holds their SHA-256 so a rebuild can be
checked.

## Project structure

```
config/pipeline.yml        every tunable value (years, rules, thresholds, schema)
scripts/                   downloads, pipeline runner, quality gates, export, forecast
sql/databricks/            01 Bronze, 02 Silver, 03-04 Gold, 90 quality checks
sql/analysis/              the six analysis queries behind docs/findings.md
dbt/                       star schema marts and tests (own uv environment)
databricks.yml             the Databricks Job (Bronze → gates → Gold)
tests/                     pytest suite and the real-data fixture
data/reference/            small committed lookup tables
data/gold_exports/summary/ committed CSV exports and manifest.json
powerbi/                   data model, DAX measures, dashboard plan, theme, screenshots
docs/                      findings, case study, decisions, model card, data dictionary, runbook
```

## Limitations

- EAGLE-I misses outages shorter than 15 minutes and is less reliable for small and rural
  utilities. Earlier years have lower coverage, so I compare years on the same counties and never
  report coverage growth as outage growth.
- EAGLE-I is county-level. Utility comparisons come only from EIA-861 SAIDI and SAIFI.
- 37% of customer-hours have no NOAA storm match. That includes Hurricane Beryl in Harris County,
  which NOAA does not place there.
- Connecticut reports by planning region from 2025-05-29, and those regions have no customer
  denominator, so its 2025 rates are footnoted, not ranked (D60).
- Puerto Rico figures are PREPA operating regions, not municipios (D22). OE-417 reports are loaded
  for 2022-2023 only (D25, D59).
- The forecast uses the NOAA storm type as a stand-in for live weather warnings, and its hurricane
  results rest on few 2025 events (D72).

## Next steps

- Give Connecticut's nine planning regions customer denominators (Census planning-region
  crosswalk) so Connecticut 2025 can be ranked (D60).
- Add county adjacency, so storms and outages in neighbouring counties can inform attribution and
  the forecast.
- Ingest a live outage feed (for example Massachusetts MEMA) to score the forecast on outages as
  they happen.

## Data

- **DOE EAGLE-I** county outage data, Oak Ridge National Laboratory, licensed
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
- **NOAA** Storm Events Database, National Centers for Environmental Information.
- **EIA** Form 861 annual electric power industry reliability data, US Energy Information
  Administration.
- **DOE** OE-417 electric emergency and disturbance reports, Office of Cybersecurity, Energy
  Security, and Emergency Response.
- **US Census Bureau** county FIPS codes and Census regions.

Raw data is downloaded by the scripts and is not redistributed in this repository.

## License

Code is released under the [MIT License](LICENSE). The data remains under its sources' terms.
