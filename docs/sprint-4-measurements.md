# Sprint 4 performance measurements

Measurements use Care Connect’s synthetic Windows setup with Python 3.12.10, SQLite 3.49.1, and Chromium 159.0.8154.6. A fresh database was migrated and seeded for every checkout. Each run used 120 synthetic patients, 60 current assignments, 480 expired assignments, 84 days of data, and a fixed decision time of December 2, 2026 at 18:00 UTC. The published Module 13 code is `1c4c12a`. The comparison baseline `213cb4a` adds profiling references to that version.

| Change | Isolated comparison | Measurement |
| --- | --- | --- |
| Heart-rate range index | `213cb4a` → `53f5dce` | Cohort API 37.05 → 32.80 ms (median), 47.93 → 43.80 ms (p95). SQLite used all three index columns for the range lookup. |
| Reuse authorized patient detail lookup | `53f5dce` → `4dc8b09` | 6 → 5 SQL statements per detail request. Detail API 11.15 → 11.07 ms (median), 12.11 → 17.16 ms (p95). |
| Browser-side tier filter | `4dc8b09` → `dfbd647` | Tier selection to visible rows 117.36 → 59.67 ms (median), 155.64 → 91.65 ms (p95). The 10 tier changes triggered 10 → 0 server callbacks. |
| Compact unchanged poll | `dfbd647` → `8745a0f` | 34,868 → 96 decoded response bytes (median). Browser callback 44.12 → 40.92 ms (median), 51.93 → 49.92 ms (p95). |

Authenticated Dash navigation until all 60 cohort rows appeared measured 271.15 → 252.00 ms (median), 297.00 → 299.90 ms (p95) from the refreshed baseline to the fourth checkpoint. Eight fresh browser contexts were used at each checkpoint. Sign-in preceded navigation timing.

## Reading the comparisons

- The vitals diagnostic replay returned 840 rows on both index versions. The whole cohort endpoint median fell in this replay. Its individual vitals cursor execution median moved from 0.0718 to 0.0788 ms. This cursor measurement ends before the driver fetches the remaining result rows.
- Patient detail eliminated one patient read. The endpoint median moved by less than 0.1 ms and its p95 increased in this sample. The dependable improvement shown here is statement count.
- Tier filtering changes the display of the last authorized cohort. The next poll or a patient selection still fetches current authorization. Timing starts before the tier option click and ends when Chromium sees the expected visible row count.
- Compact polls still request the current authorized snapshot and send the latest dashboard status. The payload comparison uses unchanged cohort content with no selected patient. The browser system test also exercises the changed response after assignment revocation.

## Method

The benchmark runs a single loopback Uvicorn worker. API figures use 30 sequential requests per endpoint after five warm-ups. The SQL profile uses 10 separate tagged requests per endpoint. Browser results use eight initial navigations, six ordinary interval polls, and ten tier changes where browser metrics were collected. Reported body sizes are decoded response bytes. p95 uses nearest rank. In small browser samples it can be the slowest observation. The five-second refresh cadence is outside callback request duration. These measurements apply to a sequential, local SQLite workload.

The local handoff includes the comparison runner, raw JSON with each SQLite query plan, and the CSV samples for all six runs. To repeat a full run, run `CareConnect_Module_14_Benchmark.py --repo <checkout> --output <new-folder>` with the Care Connect virtual environment and the browser test dependencies from the [verification instructions](../README.md#verification). The runner accepts `--api-only` for the first two SQL comparisons. See [profiling references](sprint-4-profiling-references.md).

## Verification

The local suite passed 102 tests, including the Chromium assignment revocation test. The demo guide was followed with a new Python 3.12 environment at `c07d1d9`. The dependency check and Alembic drift check passed. The seeded provider signed in in Chromium and saw one low-risk and one high-risk patient with one open alert. The demo admin listed the two fictional patients, and a second seed attempt was rejected.
