#!/usr/bin/env python3
"""Build promtool fixtures for the dashboard's actual PromQL over the Phase 5 rules."""

import argparse
import json
from pathlib import Path
import re
import subprocess

DASHBOARD = Path(__file__).resolve().parents[1] / "storage-overview.json"
EXPORTER = DASHBOARD.parents[2] / "object-storage-exporter"
OCI = dict(namespace="monitoring", provider="oci", region="us-ashburn-1", collector="monitoring")
AWS = dict(namespace="monitoring", provider="aws", region="us-east-1", collector="cloudwatch")


def dashboard_queries():
    panels = json.loads(DASHBOARD.read_text())["panels"]
    return {(panel["id"], query["refId"]): query["expr"]
            for panel in panels for query in panel.get("targets", [])
            if "object_storage:" in query["expr"]}


def labels(fields):
    return "{" + ",".join(f"{key}={json.dumps(value)}" for key, value in fields.items()) + "}"


def sample(value, scope=None, **extra):
    return dict(labels=labels(dict(scope or {}, **extra)), value=value)


def raw(name, pod, values, scope=OCI, **extra):
    target = dict(job="object-storage-exporter", service="object-storage-exporter", endpoint="metrics",
                  pod=f"object-storage-exporter-{pod}", exporter_pod_uid=f"uid-{pod}", instance=f"{pod}:9108")
    return dict(series=f"object_storage_{name}" + labels(dict(scope, **target, **extra)), values=values)


def add_check(case, query, minute, *expected):
    # Arithmetic drops the metric name while preserving labels and absent results.
    case["promql_expr_test"].append(dict(expr=f"({query}) + 0", eval_time=f"{minute}m", exp_samples=expected))


def load_promtool_fixtures():
    command = ["yq", "-o=json", ".", str(EXPORTER / "tests/promtool.test.yml")]
    return json.loads(subprocess.check_output(command))["tests"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path, help="Write rules.yaml and dashboard.test.json here.")
    output = parser.parse_args().output_dir
    output.mkdir(parents=True, exist_ok=True)
    rules = subprocess.check_output(["yq", ".spec", str(EXPORTER / "authoritative-rules.yaml")], text=True)
    (output / "rules.yaml").write_text(rules)
    queries = dashboard_queries()
    names = set(re.findall(r"^\s*-?\s*record:\s+(object_storage:[a-z_]+)", rules, re.MULTILINE))
    dashboard = json.loads(DASHBOARD.read_text())
    for panel in dashboard["panels"]:
        for target in panel.get("targets", []):
            expr = target["expr"]
            assert not re.search(r"\bobject_storage_[a-z_]+", expr), (panel["id"], "raw exporter metric")
            for name in re.findall(r"\bobject_storage:[a-z_]+", expr):
                assert name in names, (panel["id"], "unknown recording", name)
            if (panel["id"], target["refId"]) in queries and target["range"]:
                assert "config_revision" in target["legendFormat"]
                assert not panel["fieldConfig"]["defaults"]["custom"]["spanNulls"]
                assert panel["fieldConfig"]["defaults"]["custom"]["stacking"]["mode"] == "none"
    fixtures = load_promtool_fixtures()
    rollout, same_revision, _, outage, _, _ = fixtures
    cases = [rollout, same_revision, outage]
    for case in cases:
        case["promql_expr_test"] = []
        case.pop("alert_rule_test", None)

    def check(case, panel, minute, *expected, ref="A"):
        add_check(case, queries[panel, ref], minute, *expected)

    # Reuse the real Phase 5 rollout scenario and name the new inventory bucket explicitly.
    for series in rollout["input_series"]:
        series["series"] = series["series"].replace('bucket="new-bucket"', 'bucket="postgres-87836769"')
        if series["series"].startswith("kube_pod_") and 'pod="object-storage-exporter-config"' in series["series"]:
            series["values"] = series["values"].replace("+0x20", "+0x9 stale")
    bucket = "postgres-87836769"
    rollout["input_series"] += [
        raw("bucket_measurement_observed", "config", "_x12 0+0x9 stale", bucket=bucket, metric="objects"),
        raw("bucket_measurement_covered", "config", "_x12 0 0 1+0x7 stale", bucket=bucket, metric="size_bytes"),
        raw("aggregate_quota_bytes", "config", "_x12 100+0x9 stale"),
        raw("aggregate_quota_remaining_bytes", "old", "55+0x18 stale"),
        raw("aggregate_quota_remaining_bytes", "config", "_x12 76 76 90+0x3 100+0x3 stale"),
    ]
    def historical(value, revision, metric, scope=OCI, **extra):
        return sample(value, scope, config_revision=revision, exporter_metric=metric, **extra)

    size = "aggregate_size_bytes"
    check(rollout, 9, 3, historical(100, "cfg-a", size))
    check(rollout, 9, 5)
    check(rollout, 9, 8, historical(25, "cfg-a", size))
    check(rollout, 9, 11)
    check(rollout, 9, 12)
    check(rollout, 9, 12, historical(100, "cfg-b", "aggregate_quota_bytes"), ref="B")
    check(rollout, 9, 13)
    check(rollout, 5, 12)
    check(rollout, 5, 13)
    check(rollout, 12, 3, sample(0, OCI, bucket="old-bucket", metric="size_bytes"),
          sample(0, OCI, bucket="old-bucket", metric="objects"))
    check(rollout, 12, 12, sample(1, OCI, bucket=bucket, metric="objects"),
          sample(1, OCI, bucket=bucket, metric="size_bytes"))
    check(rollout, 9, 15, historical(10, "cfg-b", size))
    check(rollout, 10, 15)
    check(rollout, 4, 15, sample(80, OCI))
    check(rollout, 5, 15, sample(90, OCI))
    check(rollout, 12, 15, sample(1, OCI, bucket=bucket, metric="objects"),
          sample(3, OCI, bucket=bucket, metric="size_bytes"))
    check(rollout, 40, 17, sample(1))
    check(rollout, 9, 17)
    check(rollout, 9, 18, historical(0, "cfg-b", size))
    check(rollout, 4, 18, sample(0, OCI))
    check(rollout, 5, 18, sample(100, OCI))
    check(rollout, 40, 25, sample(0))
    check(rollout, 9, 25)

    check(same_revision, 9, 1, historical(999, "cfg", size))
    check(same_revision, 9, 2, historical(8, "cfg", size))
    check(same_revision, 9, 3)
    check(same_revision, 9, 5)
    check(same_revision, 9, 8)

    check(outage, 9, 15, historical(5, "cfg", size))
    check(outage, 40, 15, sample(4, OCI, outcome="failed"), ref="B")
    check(outage, 40, 15, sample(1, OCI), ref="C")
    check(outage, 5, 15, sample(95, OCI))
    check(outage, 9, 20)
    check(outage, 5, 20)
    check(outage, 7, 30)
    check(outage, 17, 30, historical(2, "cfg", "aggregate_objects", scope=AWS))
    check(outage, 7, 50, sample(0.25, AWS))

    outage["input_series"] += [
        raw("bucket_configured", "current", "1+0x80", bucket="archive"),
        raw("bucket_measurement_covered", "current", "0+0x80", bucket="archive", metric="size_bytes"),
        raw("bucket_measurement_covered", "current", "1+0x80", bucket="archive", metric="objects"),
        raw("bucket_measurement_observed", "current", "1+0x80", bucket="archive", metric="size_bytes"),
        raw("bucket_measurement_observed", "current", "1+0x80", bucket="archive", metric="objects"),
        raw("cached_source_timestamp_seconds", "current", "123+0x80", bucket="archive", tier="Archive", metric="size_bytes"),
        raw("cached_source_stale", "current", "1+0x80", bucket="archive", tier="Archive", metric="size_bytes"),
        raw("measurement_status", "current", "1+0x80", bucket="archive", tier="Archive", metric="size_bytes", status="missing"),
        raw("cached_source_timestamp_seconds", "current", "345+0x80", scope=AWS, bucket="s3", tier="StandardStorage", metric="size_bytes"),
        raw("cached_source_stale", "current", "0+0x80", scope=AWS, bucket="s3", tier="StandardStorage", metric="size_bytes"),
        raw("measurement_status", "current", "1+0x80", scope=AWS, bucket="s3", tier="StandardStorage", metric="size_bytes", status="accepted"),
    ]
    check(outage, 12, 30, sample(2, OCI, bucket="archive", metric="size_bytes"),
          sample(3, OCI, bucket="archive", metric="objects"))
    check(outage, 42, 30,
          sample(123000, OCI, bucket="archive", tier="Archive", metric="size_bytes", status="missing", freshness="Stale"),
          sample(345000, AWS, bucket="s3", tier="StandardStorage", metric="size_bytes", status="accepted", freshness="Fresh"))

    outage["input_series"].append(raw("measurement_status", "current", "_x31 1+0x49",
        scope=AWS, bucket="s3", tier="GlacierStorage", metric="size_bytes", status="missing"))
    add_check(outage, f'count(({queries[42, "A"]}) and on (freshness) '
              'label_replace(vector(1), "freshness", "No cache", "", ".*"))', 31, sample(1))

    # Parse and evaluate the remaining panel expressions as written, including optional health fields.
    for query in queries.values():
        add_check(outage, f"0 * (count({query}) or vector(0))", 30, sample(0))
    (output / "dashboard.test.json").write_text(json.dumps(dict(rule_files=["rules.yaml"], evaluation_interval="1m", tests=cases), indent=2) + "\n")
    print(f"Prepared checks for {len(queries)} dashboard queries across {len(cases)} scenarios.")


if __name__ == "__main__":
    main()
