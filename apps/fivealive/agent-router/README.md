# Agent Router

Agent Router is the production OpenAI-compatible inference endpoint for OpenCode on the `fivealive` cluster. It gives clients one authenticated API, a stable logical model name, prioritized routing across DeepInfra and Fireworks, and centralized telemetry.

The GitOps manifests are the source of truth. This document explains how the deployed pieces work together and how to operate them without duplicating every manifest field.

## Architecture

```text
OpenCode
  |
  | HTTPS + Authorization: Bearer $AGENT_ROUTER_API_KEY
  v
https://ai-gateway.gangsterkitties.com/v1
  |
  v
Cilium LoadBalancer -> Envoy proxy replicas
                         |
                         +-- Envoy AI Gateway external processor
                         |     model translation, backend attribution,
                         |     token and latency telemetry
                         |
                         +-- DeepInfra  https://api.deepinfra.com/v1/openai
                         |
                         +-- Fireworks  https://api.fireworks.ai/inference/v1
```

| Component | Production configuration |
| --- | --- |
| Envoy Gateway | `v1.10.0`; manages the Gateway API data plane |
| Envoy AI Gateway | `v1.3.0`; provides AI routes, model translation, provider authentication, and GenAI telemetry |
| API endpoint | `https://ai-gateway.gangsterkitties.com/v1` |
| Load-balancer address | `10.0.101.251` |
| Gateway replicas | Two Envoy pods spread across Kubernetes nodes |
| Disruption budget | `minAvailable: 1` |
| TLS | Terminated by the Gateway using `cert-manager/wildcard` |
| Client authentication | Gateway `SecurityPolicy` with a Vault-backed API key |
| Provider authentication | Per-provider `BackendSecurityPolicy` with Vault-backed API keys |

The Envoy Gateway controller runs in `envoy-gateway-system`; the Envoy AI Gateway controller runs in `envoy-ai-gateway-system`; routes and policies live in `agent-router`. The AI Gateway controller watches only these three namespaces. The proxy pods contain Envoy and the AI Gateway external processor.

The Gateway accepts same-namespace routes only. ExternalDNS publishes `ai-gateway.gangsterkitties.com` through the Gateway target, and Cilium assigns the requested load-balancer address.

### Authentication and secrets

The gateway requires:

```text
Authorization: Bearer <AGENT_ROUTER_API_KEY>
```

`SecurityPolicy/agent-router-auth` validates the header against the `opencode` entry in `Secret/agent-router-client-keys`. `sanitize: true` removes that client credential before the request is sent upstream. Provider credentials are added independently by the backend security policies.

No secret value is stored in Git:

| Vault property | Kubernetes Secret | Purpose |
| --- | --- | --- |
| `AGENT_ROUTER_API_KEY` | `agent-router-client-keys` | Client authentication |
| `DEEPINFRA_API_KEY` | `deepinfra-api-key` | DeepInfra upstream authentication |
| `FIREWORKS_API_KEY` | `fireworks-api-key` | Fireworks upstream authentication |

External Secrets Operator reads these properties through `ClusterSecretStore/vault-backend`. Rotate credentials in Vault, confirm the corresponding `ExternalSecret` becomes Ready, and test the affected path. Never put secret values in manifests, logs, tickets, or shell history.

## Routing and failover

Envoy AI Gateway extracts the request's OpenAI model into `x-ai-eg-model`. Three `AIGatewayRoute` objects provide one logical route and two dedicated provider routes:

| Client model | Backend order | Upstream model | Behavior |
| --- | --- | --- | --- |
| `deepseek-flash` | DeepInfra priority 0, Fireworks priority 1 | Provider-specific override | Normal production route with fallback |
| `deepseek-ai/DeepSeek-V4.1-Flash-1017` | DeepInfra only | Unchanged | Dedicated DeepInfra diagnosis or comparison |
| `accounts/fireworks/models/deepseek-v4p1-flash-1017` | Fireworks only | Unchanged | Dedicated Fireworks diagnosis or comparison |

The logical route rewrites `deepseek-flash` to the provider's actual model ID:

- DeepInfra: `deepseek-ai/DeepSeek-V4.1-Flash-1017`
- Fireworks: `accounts/fireworks/models/deepseek-v4p1-flash-1017`

Both providers use TCP 443 with system CA validation and hostname verification. The dedicated routes bypass priority failover but retain gateway TLS, client authentication, provider credential injection, request processing, and telemetry.

### Retry policy

`BackendTrafficPolicy/deepseek-flash` applies only to the generated logical-route `HTTPRoute`:

- one attempt per priority;
- one retry, which permits the next priority to be attempted;
- retry triggers for connection failures and HTTP 429, 500, 502, 503, and 504;
- a 30-second per-retry timeout; and
- exponential backoff from 100 ms to 1 second.

The normal path is DeepInfra first, then Fireworks after a qualifying failure. Successful primary responses are not duplicated. Provider-specific routes do not use this failover policy.

AI Gateway telemetry has been validated to attribute a successful logical-route fallback to `gen_ai_original_model="deepseek-flash"` and `gen_ai_backend="agent-router/fireworks"`. Envoy retry counters describe proxy retry activity, not provider attribution; see [Reliability semantics](#reliability-semantics).

## OpenCode client configuration

Use the OpenAI-compatible provider and read the gateway credential from the environment:

```json
{
  "model": "agent-router/deepseek-flash",
  "provider": {
    "agent-router": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Agent Router",
      "options": {
        "baseURL": "https://ai-gateway.gangsterkitties.com/v1",
        "headers": {
          "Authorization": "Bearer {env:AGENT_ROUTER_API_KEY}"
        }
      },
      "models": {
        "deepseek-flash": { "name": "DeepSeek Flash (Failover)" },
        "deepseek-ai/DeepSeek-V4.1-Flash-1017": {
          "name": "DeepSeek Flash (DeepInfra)"
        },
        "accounts/fireworks/models/deepseek-v4p1-flash-1017": {
          "name": "DeepSeek Flash (Fireworks)"
        }
      }
    }
  }
}
```

Set `AGENT_ROUTER_API_KEY` in the environment that launches OpenCode. Normal requests should use the logical model:

```bash
opencode run --model agent-router/deepseek-flash \
  "Reply with exactly OK"
```

Use a dedicated provider route when isolating routing or provider behavior:

```bash
opencode run \
  --model agent-router/deepseek-ai/DeepSeek-V4.1-Flash-1017 \
  "Reply with exactly OK"

opencode run \
  --model agent-router/accounts/fireworks/models/deepseek-v4p1-flash-1017 \
  "Reply with exactly OK"
```

The gateway key is distinct from both provider keys. Clients must not send `DEEPINFRA_API_KEY` or `FIREWORKS_API_KEY` to Agent Router.

## Network policies

Cilium policies select the two controllers and the Agent Router proxy pods. A cluster-wide policy already provides DNS access to CoreDNS; the policies here allow the application-specific flows:

| Workload | Direction | Required connectivity |
| --- | --- | --- |
| Envoy proxy | Ingress | Public HTTPS through the load balancer to pod port 10443 |
| Envoy proxy | Ingress | Kubelet probes on 19002, 19003, and 1064 |
| Envoy proxy | Ingress | Prometheus scrapes on 19001 and 1064 |
| Envoy proxy | Egress | Envoy Gateway xDS on 18000; provider HTTPS on 443 |
| Envoy Gateway controller | Ingress | Proxy xDS on 18000; host probes/webhook on 8081 and 9443; Prometheus on 19001 |
| Envoy Gateway controller | Egress | Kubernetes API on 6443; AI Gateway extension manager on 1063 |
| AI Gateway controller | Ingress | Host webhook/probes and Envoy Gateway extension traffic on 9443/1063; Prometheus on 8080 |
| AI Gateway controller | Egress | Kubernetes API on 6443 |

Adding an egress rule makes that selected workload deny-by-default for other egress. When changing components, ports, or labels, update the corresponding policy in the same change and verify Cilium drops before assuming an application failure.

## Observability

### Prometheus and Thanos

Four monitors collect the control-plane and data-plane telemetry:

| Monitor | Target |
| --- | --- |
| `ServiceMonitor/envoy-gateway` | Envoy Gateway controller `/metrics` |
| `ServiceMonitor/agent-router` | Envoy AI Gateway controller `/metrics` |
| `PodMonitor/envoy-proxy` | Envoy `/stats/prometheus` on port `metrics` |
| `PodMonitor/agent-router-extproc` | AI Gateway external processor `/metrics` on `aigw-admin` |

All monitors carry `release: kps`. `PrometheusRule/agent-router.rules` uses the same label, matching the deployed Prometheus rule selector. Prometheus retains local data for a short period; Thanos Query provides the historical view at `https://thanos.gangsterkitties.com` and is the datasource behind Grafana's `prometheus` UID.

Useful read-only queries:

```bash
# Current scrape health
curl -fsSG 'https://prometheus.gangsterkitties.com/api/v1/query' \
  --data-urlencode 'query=up{namespace="envoy-gateway-system",job=~"envoy-gateway-system/(envoy-proxy|agent-router-extproc)"}' | jq

# Historical successful requests by logical route and backend
curl -fsSG 'https://thanos.gangsterkitties.com/api/v1/query' \
  --data-urlencode 'query=sum by (gen_ai_backend) (increase(gen_ai_server_request_duration_seconds_count{gen_ai_original_model="deepseek-flash",error_type=""}[24h]))' | jq
```

### Grafana

Grafana at `https://grafana.gangsterkitties.com` loads the `Agent Router` dashboard from `apps/fivealive/kps/dashboards/agent-router.json`. Backend and original-model variables filter the general usage panels. Fixed logical-route reliability panels intentionally use exact route labels so provider filters cannot turn dedicated provider traffic into fallback traffic.

The dashboard covers:

- requests, errors, token rates, cache hit ratio, and latency distributions;
- implied generation speed;
- usage-based cost, cache savings, and rolling 24-hour totals;
- successful fallback attribution and percentage;
- Envoy retry, successful-retry, retry-limit, pending-failure/eject, and upstream-health metrics; and
- Prometheus scrape health.

### Loki access logs

Fluent Bit tails Kubernetes container logs and sends them to Loki tenant `1`. Envoy access logs are available with labels including `namespace="envoy-gateway-system"`, `service_name="envoy"`, and `container="envoy"`. They contain request, response, and upstream-cluster context and have independently corroborated successful failovers.

Count recent access-log entries without returning their contents:

```bash
curl -fsSG -H 'X-Scope-OrgID: 1' \
  'https://loki.gangsterkitties.com/loki/api/v1/query' \
  --data-urlencode 'query=sum(count_over_time({namespace="envoy-gateway-system",container="envoy"} |= "response_code" [15m]))' | jq
```

Use Loki for request-level investigation and Prometheus/Thanos for aggregated rates and counters. Do not assume their retention, sampling, or aggregation boundaries are identical.

## Token accounting

AI Gateway exports `gen_ai_client_token_usage_sum` with backend, original model, resolved request model, and token type labels. Provider behavior has been validated for streaming, non-streaming, and cached requests.

| Token type | Interpretation |
| --- | --- |
| `input` | Inclusive input tokens; already contains cached input tokens |
| `cached_input` | The cached subset of `input` |
| `output` | Inclusive output tokens; already contains reasoning tokens |
| `reasoning` | Diagnostic breakdown; do not add it to `output` |
| `cache_creation_input` | Exported breakdown when present; not added to the billable calculation |

The non-overlapping dashboard and cost classes are:

```text
uncached input = max(input - cached_input, 0)
cached input   = cached_input
output         = output
```

Do not sum `input + cached_input` or `output + reasoning`; either operation double-counts tokens.

## Cost accounting

The recording rules maintain static effective prices for the exact backend and resolved model pair:

| Provider | Resolved model | Uncached input / M | Cached input / M | Output / M |
| --- | --- | ---: | ---: | ---: |
| DeepInfra | `deepseek-ai/DeepSeek-V4.1-Flash-1017` | $0.098 | $0.00294 | $0.294 |
| Fireworks | `accounts/fireworks/models/deepseek-v4p1-flash-1017` | $0.30 | $0.006 | $1.20 |

Estimated cost uses reset-aware five-minute token rates:

```text
estimated USD = (
  uncached_input_tokens * uncached_input_price
  + cached_input_tokens * cached_input_price
  + output_tokens * output_price
) / 1,000,000
```

Estimated cache savings are:

```text
cached_input_tokens * (uncached_input_price - cached_input_price) / 1,000,000
```

The rule group evaluates every minute. Dashboard totals integrate the recorded cost rate, so scrape gaps, rule timing, counter visibility, and Thanos downsampling can affect historical totals. Prices are not retroactively reapplied to previously recorded cost samples.

Pricing is intentionally static: the rules do not discover dynamic pricing, promotional discounts, account-specific terms, taxes, or provider-side adjustments. These values must be updated when provider pricing or model IDs change. `agent_router:pricing_missing` exposes exact backend/resolved-model combinations that emit billable token metrics but do not have a configured price.

These values are usage-based estimates for operational visibility. They are not invoices and are not reconciled against provider charges or billing exports.

## Reliability semantics

The dashboard uses two different telemetry families deliberately:

- **Successful fallback attribution** comes from AI Gateway request metrics. A successful fallback is a successful request with `gen_ai_original_model="deepseek-flash"` and `gen_ai_backend="agent-router/fireworks"`. Dedicated Fireworks requests have the provider model ID as the original model and are excluded.
- **Retry activity** comes from Envoy counters for `httproute/agent-router/deepseek-flash/rule/0`, including retry attempts, successful retries, retry-limit exhaustion, and pending-failure/eject behavior.

Successful fallback attribution has been validated, and Loki access logs independently corroborate the failover path. However, Envoy retry counts and AI Gateway request counts do not reconcile exactly at request level. Counter aggregation, retry semantics, scrape boundaries, and the distinct instrumentation layers prevent a one-to-one mapping.

Therefore:

- a successful retry is not automatically a provider failover;
- a retry counter must not be used as the fallback count;
- fallback percentage uses successful AI Gateway requests through the logical route as its denominator; and
- provider availability conclusions should combine AI Gateway attribution, Envoy health/retry metrics, and access logs.

Prometheus `increase()` may extrapolate fractional counter values at range boundaries. Grafana displays reliability event counts with zero decimals, but this presentation does not make the underlying estimate an exact request ledger.

## Troubleshooting

All Kubernetes commands must use the `fivealive` context. The commands below are read-only.

### Deployment and Gateway status

```bash
flux --context fivealive get kustomizations
flux --context fivealive get helmreleases -A

kubectl --context fivealive -n agent-router get gateway agent-router -o wide
kubectl --context fivealive -n agent-router describe gateway agent-router
kubectl --context fivealive get gatewayclass agent-router

kubectl --context fivealive -n envoy-gateway-system get pods \
  -l gateway.envoyproxy.io/owning-gateway-name=agent-router -o wide
```

The Gateway should be `Accepted=True` and `Programmed=True`, with address `10.0.101.251` and both proxy replicas Ready.

### Authentication failures

For HTTP 401 responses:

```bash
kubectl --context fivealive -n agent-router get externalsecret
kubectl --context fivealive -n agent-router describe externalsecret \
  agent-router-client-keys

# Print key names only, never values.
kubectl --context fivealive -n agent-router get secret \
  agent-router-client-keys -o json | jq -r '.data | keys[]'
```

Confirm that OpenCode receives `AGENT_ROUTER_API_KEY`, the header includes the literal `Bearer ` prefix, and the generated Secret contains the `opencode` key. Do not test with either provider credential.

### Routing and backend connectivity

```bash
kubectl --context fivealive -n agent-router get \
  aigatewayroute,httproute,backend,backendtlspolicy,backendtrafficpolicy,securitypolicy

kubectl --context fivealive -n agent-router describe aigatewayroute deepseek-flash
kubectl --context fivealive -n agent-router describe httproute deepseek-flash
kubectl --context fivealive -n agent-router describe backendtlspolicy deepinfra
kubectl --context fivealive -n agent-router describe backendtlspolicy fireworks
```

An unrecognized model will not match a route. Test the logical route and each dedicated provider route to distinguish route/failover problems from a provider-specific failure. Confirm the Backends still point to the expected FQDN on port 443 and that TLS policy conditions are accepted.

### Inference request

```bash
curl -sS --max-time 90 \
  -w '\nHTTP %{http_code}\nTotal time: %{time_total}s\n' \
  'https://ai-gateway.gangsterkitties.com/v1/chat/completions' \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer ${AGENT_ROUTER_API_KEY}" \
  -d '{"model":"deepseek-flash","messages":[{"role":"user","content":"Reply with exactly OK"}],"max_tokens":64}'
```

For a 5xx or timeout, repeat with each dedicated provider model. A failure on one dedicated route but not the other points to that provider path; failure on both can indicate provider connectivity, credentials, TLS, or gateway data-plane problems.

### Controller and proxy logs

```bash
kubectl --context fivealive -n envoy-gateway-system logs \
  -l control-plane=envoy-gateway --since=15m

kubectl --context fivealive -n envoy-ai-gateway-system logs \
  -l app.kubernetes.io/name=ai-gateway-helm --since=15m

kubectl --context fivealive -n envoy-gateway-system logs \
  -l gateway.envoyproxy.io/owning-gateway-name=agent-router \
  -c envoy --since=15m

kubectl --context fivealive -n envoy-gateway-system logs \
  -l gateway.envoyproxy.io/owning-gateway-name=agent-router \
  -c ai-gateway-extproc --since=15m
```

Look for rejected configuration, xDS or extension-manager connectivity, TLS validation, upstream resets, provider status codes, and request translation errors. Keep the distinction between controller logs, proxy access logs, and provider responses.

### Telemetry gaps

```bash
kubectl --context fivealive get servicemonitor,podmonitor -A | \
  rg 'envoy-gateway|agent-router|envoy-proxy'

kubectl --context fivealive -n monitoring get prometheusrule \
  agent-router.rules --show-labels

kubectl --context fivealive -n monitoring get prometheus \
  kps-prometheus -o json | jq '.spec.ruleSelector, .spec.ruleNamespaceSelector'
```

If Prometheus data is current but older dashboard ranges are empty, query Thanos directly. If metrics and access logs disagree, compare the same time window and route labels; do not force reconciliation between Envoy retry counters and AI Gateway request counters.

## Source of truth

| Area | Files |
| --- | --- |
| Gateway and data plane | `gateway.yaml` |
| Logical route and retry policy | `deepseek-flash.yaml` |
| Provider backends and dedicated routes | `deepinfra.yaml`, `fireworks.yaml` |
| Client authentication | `auth.yaml` |
| Vault-backed secrets | `secrets.yaml` |
| Prometheus monitors | `monitoring.yaml` |
| Cilium connectivity | `*-ingress-policy.yaml`, `*-egress-policy.yaml` |
| Recording rules | `../kps/agent-router-rules.yaml` |
| Grafana dashboard | `../kps/dashboards/agent-router.json` |
| Controller releases and versions | `../../../infrastructure/fivealive/infra-stage2/agent-router/` |

Flux reconciles these files. Diagnose live state with read-only commands, then correct durable configuration in Git rather than leaving manual cluster changes.
