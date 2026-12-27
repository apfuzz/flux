# Object storage monitoring for fivealive

## Authoritative exporter

The desired revision is the pair of Deployment annotations
`monitoring.gangsterkitties.com/exporter-config` and
`monitoring.gangsterkitties.com/exporter-image`. Kustomize resolves the first to the
same generated ConfigMap name mounted by the pod and copies the pinned container
image into the second. It writes both onto the Deployment and its pod template.
Update the image in `deployment.yaml` so the image replacement reads the new pin
during this Kustomize build.

The fivealive kube-state-metrics allowlist exposes those two annotations for
Deployments and pods. Prometheus matches pods to the desired pair, checks their
ReplicaSet and Deployment controller owners, and excludes terminating and terminal
pods. Within the desired pair it selects the unique newest pod by Kubernetes
creation timestamp. A tie at the newest timestamp or disagreement about the
desired revision results in no authority. This avoids relying on the arbitrary
order of equal PromQL samples.

The ServiceMonitor attaches pod UID to the raw target. The authority must have
exactly one matching scrape target, a successful scrape, and a scrape sample
younger than 150 seconds. Deployment and pod identity samples also expire at
150 seconds. The choice is made before testing scrape health, readiness, or
eligibility. A replacement with a cold cache can be selected as soon as it
exists. When held out of endpoint discovery or when it cannot be scraped, its
consumer series are unavailable. During image-only and ConfigMap rollouts, the
old image or old inventory cannot substitute for the desired pair. KSM reflects
the Deployment and pod updates on its next scrape.

## Recording rules

The consumer rules use the `object_storage:` prefix and keep `namespace`,
`provider`, `region`, and `collector` where applicable. They retain the semantic
labels below and strip scrape and pod identity. Their values come from a single
selected scrape target. Original `object_storage_` metrics keep their raw target
labels for troubleshooting.

| Rule suffixes | Additional labels and meaning |
| --- | --- |
| `bucket_configured` | `bucket`. Configured bucket inventory. |
| `bucket_measurement_covered`, `bucket_measurement_observed` | `bucket`, `metric`. Latest-attempt coverage and whether the selected pod has a cached measurement. |
| `collection_outcome`, `collection_success`, `collection_incomplete`, `last_attempt_timestamp_seconds`, `last_success_timestamp_seconds` | `outcome` on the outcome rule. Process state and age of collection attempts or complete collections. |
| `measurement_status`, `cached_source_timestamp_seconds`, `cached_source_stale` | `bucket`, `tier`, `metric`, plus `status` on the status rule. Latest stream state and cached source time. |
| `aggregate_complete`, `aggregate_fresh`, `aggregate_temporally_consistent`, `aggregate_identity_valid`, `aggregate_eligible`, `aggregate_expected_measurements`, `aggregate_available_measurements`, `aggregate_oldest_source_timestamp_seconds`, `aggregate_newest_source_timestamp_seconds` | `metric` is `size_bytes` or `objects`. Gates, counts, and source times from the Phase 4 cache. |
| `aggregate_quota_bytes`, `aggregate_size_bytes`, `aggregate_quota_utilization_ratio`, `aggregate_quota_remaining_bytes`, `aggregate_objects` | Configured OCI allowance and safe aggregate values. Utilization and remaining allowance are OCI-specific. |
| `aggregate_cost_eligible`, `aggregate_estimated_monthly_storage_cost_usd` | AWS configured-class storage cost projection. |
| `oci_usage_percent` | The existing dashboard and alert name. Uses the eligible Phase 4 OCI utilization ratio, multiplied by 100. |

Aggregate values require the corresponding eligibility signal from the same
target. The AWS cost estimate additionally requires cost eligibility. A
configured allowance can be present with no eligible OCI total. Missing values
stay absent and an explicit provider zero remains a zero. The authority,
revision, and `authoritative_sample` records are internal diagnostics. The
recordings can support future dashboard changes independently of raw metrics.

## Alerts and observation grace

| Alert | Severity | Delay and condition |
| --- | --- | --- |
| `OCIObjectStorageUsageHigh` | Warning | Eligible OCI bytes at 80% through less than 90% for 15m. |
| `OCIObjectStorageUsageCritical` | Critical | Eligible OCI bytes at 90% or higher for 5m. |
| `ObjectStorageCollectionFailed` | Warning | 10m of provider failure. An incomplete response alone does not qualify. |
| `ObjectStorageSourceStale` | Warning | 15m of stale cached data for a bucket and measurement kind. |
| `ObjectStorageAggregateUnavailable` | Warning | 15m of byte or object ineligibility. An AWS estimate can raise its own alert when the bytes remain eligible. |
| `ObjectStorageBucketMeasurementMissing` | Warning | 3h for OCI and 48h for AWS with no observed cached measurement for a configured bucket and kind. |
| `ObjectStorageAuthoritativeTargetUnavailable` | Warning | 15m without a unique desired pod, including missing revision metadata. |
| `ObjectStorageMetricsMissing` | Warning | 15m with an authority but without its Phase 4 outcome or eligibility telemetry for either configured provider. Update its selectors if a provider is disabled. |

The missing-bucket alert uses stable bucket labels and Prometheus `for` state.
For the desired ConfigMap revision, its condition uses the latest recorded
observation through a scrape or replacement gap of up to 15 minutes. A new pod
UID alone does not restart the timer. An observation of 1 resolves the condition.
A ConfigMap change invalidates the previous revision's inventory during the
handoff. Longer telemetry gaps can reset pending alerts, and the observation
gauge describes a process cache. The fivealive local TSDB retains 1 day, so the
48-hour grace uses live alert state and its normal Prometheus restoration
limits. It does not seek 48 hours of raw samples. If grace must survive lengthy
telemetry or Prometheus outages, add an explicit per-bucket configured-since
timestamp to GitOps inventory. Proving lifetime observation across pods would
also require durable observation history.

The rule expressions suppress stale and unavailable warnings while the provider
failure condition is active. The scoped Alertmanager inhibition keeps the
missing-bucket timer running while suppressing its notice during a firing provider
failure. It also suppresses an aggregate warning of the same measurement kind
while a more specific missing or stale alert is firing. The inhibition is limited
by namespace, provider, region, collector, and measurement kind where applicable.
Existing Alertmanager routing and grouping continue to apply.

## Production sequencing

1. Enable the kube-state-metrics annotation allowlist and ServiceMonitor pod UID
   label. Verify that Prometheus sees the Deployment and pod revisions.
2. Deploy the pinned exporter image and matching revision annotations while the
   inline legacy rules in `monitoring.yaml` are active. Verify the mounted
   ConfigMap, image and scrape UID, then verify inventory, collection outcome,
   and aggregate eligibility for OCI and AWS. An ineligible aggregate can be
   valid telemetry.
3. Replace the inline legacy rules with `authoritative-rules.yaml` and add
   `storage-inhibition.yaml` in the same reviewed change. The replacement keeps
   the existing PrometheusRule resource name. Verify that Prometheus selects the
   desired pod, that the recordings agree with its raw series, and that
   Alertmanager loads the scoped inhibition before switching Grafana.

## Local validation

From this directory, with yq and promtool available:

```sh
work_dir=$(mktemp -d)
yq '.spec' authoritative-rules.yaml > "$work_dir/rules.yaml"
cp tests/promtool.test.yml "$work_dir/"
promtool check rules "$work_dir/rules.yaml"
promtool test rules "$work_dir/promtool.test.yml"
```

The tests cover both revisions and scrapes independently of provider data.
Run the repository manifest wiring and schema checks on both rollout stages.
