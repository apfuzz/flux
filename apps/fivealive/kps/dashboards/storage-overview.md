# Fivealive storage dashboard

## Object storage queries

The current usage cards use Phase 5 `object_storage:aggregate_*` recordings from the authoritative target. The OCI utilization card converts the recorded ratio to percent. OCI remaining capacity comes from its own eligibility-gated recording. Explicit zero is a valid result, and a withheld aggregate leaves the card unavailable.

The OCI and AWS history panels use the revision-bearing `object_storage:authoritative_sample` recording. They filter on the appropriate eligibility sample for that same configuration revision and provider scope. The AWS projected cost graph also requires cost eligibility. The OCI configured allowance is plotted independently of usage eligibility. Stacking and connecting nulls are disabled, and the legends identify the ConfigMap revision. A new config produces a new series. An image-only rollout stays on the same config series, with selection enforced at each evaluation. Short gaps can fall between query-range evaluation steps. The previous offset-based growth charts have been replaced with bucket coverage tables.

The bucket coverage tables start from configured inventory and display one row for bytes and one for objects. They distinguish accepted coverage, accepted coverage with stale cache, a missing or incomplete attempt with prior observation, a never-observed measurement, and unavailable coverage telemetry. The stream table keeps OCI tiers and AWS storage types, latest stream state, cache freshness, and provider source time. A known stream with no cached time has an unavailable time cell. An OCI tier with no discovered stream is represented at bucket level.

The Phase 5 records contain coverage and timestamps by bucket and stream. Numeric bytes and counts are available at aggregate level. Authoritative numeric values by bucket or tier would require a separate exporter and recording contract.

The collection cards distinguish no unique authority, no recent scrape, and a successful scrape, then show collection outcome and provider failure state. Aggregate cards show byte and object eligibility and freshness independently, the last complete collection time, and the age of the oldest available byte measurement.

## Activation and validation

Activate the authoritative Phase 5 rules before switching the dashboard. Historical graphs begin where the Phase 5 recordings have samples. The new dashboard queries every chart against its configured Prometheus data source variable.

From this directory, with Python 3, yq and promtool available:

```sh
work_dir=$(mktemp -d)
python3 tests/storage-overview.py "$work_dir"
promtool test rules "$work_dir/dashboard.test.json"
```

The test extracts the actual dashboard expressions and Phase 5 rules. It checks recording names and evaluates the queries against healthy, overlapping, incomplete, stale, zero-usage and disappearing-target fixtures. Live Grafana verification should cover table field names and formatting, stat value mappings, and chart gaps at the selected data source's query resolution.
