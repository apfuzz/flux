# Agent Router

Agent Router is the production OpenAI-compatible inference entry point for OpenCode on the fivealive cluster. It exposes one stable model, `deepseek-flash`, and routes requests to DeepInfra first, then Fireworks when the primary provider is unavailable.

This document describes the configuration committed in this repository and the production validation completed on December 6, 2026. The manifests are the source of truth; validation results below are recorded observations, not continuous guarantees.

## Architecture

```text
OpenCode
  |
  | HTTPS + Authorization: Bearer $AGENT_ROUTER_API_KEY
  v
ai-gateway.gangsterkitties.com
  |
  v
Envoy Gateway (2 replicas, fivealive)
  |
  +-- model: deepseek-flash
  |     +-- priority 0 --> DeepInfra
  |     |                  deepseek-ai/DeepSeek-V4.1-Flash-1017
  |     +-- priority 1 --> Fireworks
  |                        accounts/fireworks/models/deepseek-v4p1-flash-1017
  |
  +-- exact provider model IDs --> direct route to the selected provider
```

| Component | Configuration |
| --- | --- |
| Envoy Gateway | v1.10.0 |
| Envoy AI Gateway | v1.3.0 |
| Public API | `https://ai-gateway.gangsterkitties.com/v1` |
| Load balancer address | `10.0.101.251` |
| Gateway replicas | 2, spread across Kubernetes nodes |
| Pod disruption budget | `minAvailable: 1` |
| TLS | Terminated at the Gateway with the `cert-manager/wildcard` secret |
| DNS | ExternalDNS publishes the gateway target |
| Metrics | Prometheus monitors for both controllers, Envoy, and AI Gateway ext-proc |

Flux installs Envoy Gateway and Envoy AI Gateway in their own namespaces. Application backends, routes, policies, and ExternalSecrets live in `agent-router`. The AI Gateway controller watches only `agent-router`, `envoy-gateway-system`, and `envoy-ai-gateway-system`.

The Envoy deployment requests 100m CPU and 128 MiB memory per proxy. The AI Gateway external processor requests 50m CPU and 64 MiB memory. These are requests, not limits.

## Routing

Clients use the OpenAI-compatible `/v1/chat/completions` endpoint. Envoy AI Gateway extracts the request model into the `x-ai-eg-model` routing header.

| Client model | Backend | Upstream model | Purpose |
| --- | --- | --- | --- |
| `deepseek-flash` | DeepInfra, priority 0 | `deepseek-ai/DeepSeek-V4.1-Flash-1017` | Normal failover route |
| `deepseek-flash` | Fireworks, priority 1 | `accounts/fireworks/models/deepseek-v4p1-flash-1017` | Automatic fallback |
| `deepseek-ai/DeepSeek-V4.1-Flash-1017` | DeepInfra only | unchanged | Explicit provider selection |
| `accounts/fireworks/models/deepseek-v4p1-flash-1017` | Fireworks only | unchanged | Explicit provider selection |

DeepInfra uses `https://api.deepinfra.com/v1/openai`. Fireworks uses `https://api.fireworks.ai/inference/v1`. Both backends use port 443, system CA validation, and hostname verification.

Use `deepseek-flash` normally. Provider-specific gateway models are useful for diagnosis and controlled comparisons because they bypass failover while retaining gateway authentication, TLS, and request processing.

## Authentication and secret management

No API key value is stored in Git. External Secrets Operator reads three properties from the `vault-backend` ClusterSecretStore:

| Vault property | Kubernetes Secret | Consumer |
| --- | --- | --- |
| `AGENT_ROUTER_API_KEY` | `agent-router-client-keys` | Gateway client authentication |
| `DEEPINFRA_API_KEY` | `deepinfra-api-key` | DeepInfra BackendSecurityPolicy |
| `FIREWORKS_API_KEY` | `fireworks-api-key` | Fireworks BackendSecurityPolicy |

The client secret is rendered with key name `opencode`, the credential name accepted by the Gateway SecurityPolicy. Provider keys are injected upstream by BackendSecurityPolicies. Clients never receive or send provider credentials.

The gateway requires `Authorization: Bearer <AGENT_ROUTER_API_KEY>`. The SecurityPolicy sanitizes the credential after validation, so the client bearer token is not forwarded upstream. Requests without a valid client key were confirmed rejected during validation.

To rotate a credential, update the matching Vault property and allow External Secrets Operator to refresh the Kubernetes Secret. Verify Secret readiness and a test request; never put the value in a manifest, command history, issue, or this document.

## OpenCode configuration

The validated local OpenCode configuration uses Agent Router by default and reads credentials from the environment:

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

Set `AGENT_ROUTER_API_KEY` in the environment that launches OpenCode. Normal use requires only this client key:

```bash
opencode run --model agent-router/deepseek-flash "Reply with exactly OK"
```

Force a provider through the gateway with:

```bash
opencode run \
  --model agent-router/deepseek-ai/DeepSeek-V4.1-Flash-1017 \
  "Reply with exactly OK"

opencode run \
  --model agent-router/accounts/fireworks/models/deepseek-v4p1-flash-1017 \
  "Reply with exactly OK"
```

The validated config also keeps direct DeepInfra and Fireworks providers as an emergency bypass, using the URLs above with `DEEPINFRA_API_KEY` and `FIREWORKS_API_KEY`. Direct bypass is intentionally outside Agent Router and loses centralized client authentication, routing, failover, and gateway telemetry. Use it only when the gateway path itself is unavailable.

## Retry and failover

The `deepseek-flash` BackendTrafficPolicy is attached to generated `HTTPRoute/deepseek-flash` and configures:

- one attempt per priority;
- one retry, allowing the next priority to be attempted;
- retries for connection failures and status codes 429, 500, 502, 503, and 504;
- per-retry timeout of 30 seconds; and
- exponential backoff from 100 ms to 1 second.

The expected path is DeepInfra first and Fireworks after a qualifying failure. A successful primary response is not duplicated. Once DeepInfra recovers, subsequent requests automatically return to it; there is no manual failback step or persistent circuit-breaker state in these manifests.

If both providers are unavailable, the gateway returns a structured 5xx after bounded upstream attempts. The observed dual connection-timeout test took about 20 seconds, consistent with two roughly 10-second connection attempts in that test. This is not a configured 20-second service-level objective.

## Operational validation

The following tests were completed against fivealive on December 6, 2026.

| Validation | Result |
| --- | --- |
| Normal OpenCode request through `deepseek-flash` | Passed |
| Primary routing to DeepInfra | Passed |
| Automatic failover to Fireworks and return to DeepInfra | Passed |
| Explicit DeepInfra and Fireworks gateway routes | Passed |
| Tool calling through both providers | Passed |
| SSE streaming through failover and both direct gateway routes | Passed |
| Missing/invalid client key rejection | Passed |
| Failover within an existing stateful agent session | Passed |
| Gateway replica replacement under load | Passed: 39/39 inference requests succeeded |
| Complete provider outage | Passed: structured HTTP 503 in 20.121 seconds |
| Recovery after restoring both providers | Passed: HTTP 200 in 0.528 seconds |

During the replica test, one of two gateway pods was removed. The surviving pod remained healthy, all 39 requests succeeded without significant observed latency degradation, and Kubernetes created a replacement on another node. The final observed state was two `3/3 Running` pods with zero restarts across `fivealive-02` and `fivealive-03`.

For the full outage test, both Backend ports were temporarily changed from 443 to 1 while Flux application reconciliation was suspended. The gateway returned:

```json
{
  "type": "error",
  "error": {
    "type": "OpenAIBackendError",
    "code": "503",
    "message": "upstream connect error or disconnect/reset before headers. retried and the latest reset reason: connection timeout"
  }
}
```

The Backends were restored to port 443, Flux was resumed and reconciled to Git, and the next request succeeded through DeepInfra in 0.528 seconds. These point-in-time tests validate the exercised paths, not every possible failure mode.

## Routine checks

```bash
# Flux and releases
flux --context fivealive get kustomizations
flux --context fivealive get helmreleases -A

# Gateway acceptance and address
kubectl --context fivealive -n agent-router get gateway agent-router
kubectl --context fivealive get gatewayclass agent-router

# Routes, policies, and backends
kubectl --context fivealive -n agent-router get \
  aigatewayroute,httproute,backend,backendtlspolicy,backendtrafficpolicy,securitypolicy
kubectl --context fivealive -n agent-router describe aigatewayroute deepseek-flash

# Gateway replicas and placement
kubectl --context fivealive -n envoy-gateway-system get pods \
  -l gateway.envoyproxy.io/owning-gateway-name=agent-router -o wide

# Secret synchronization without displaying values
kubectl --context fivealive -n agent-router get externalsecret
kubectl --context fivealive -n agent-router describe externalsecret \
  agent-router-client-keys
```

Minimal API test:

```bash
curl -sS --max-time 90 \
  -w '\nHTTP %{http_code}\nTotal time: %{time_total}s\n' \
  https://ai-gateway.gangsterkitties.com/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer ${AGENT_ROUTER_API_KEY}" \
  -d '{"model":"deepseek-flash","messages":[{"role":"user","content":"Reply with exactly OK"}],"max_tokens":64}'
```

## Troubleshooting

### HTTP 401

1. Confirm `AGENT_ROUTER_API_KEY` exists in the OpenCode process environment.
2. Confirm the header includes the literal `Bearer ` prefix.
3. Check `ExternalSecret/agent-router-client-keys` readiness.
4. Confirm the generated Secret has key `opencode` without printing its value.
5. After Vault rotation, wait for or trigger External Secrets reconciliation and retry with the new value.

Never substitute either provider API key for the gateway credential.

### HTTP 503 or connection timeout

1. Test `deepseek-flash`, then both provider-specific gateway models to isolate the failing path.
2. Confirm Backend endpoints use port 443 and the expected hostnames.
3. Inspect `BackendTLSPolicy` status and TLS hostname errors.
4. Check the provider ExternalSecrets without revealing their values.
5. Inspect Envoy and AI Gateway controller logs for connection errors, upstream statuses, and translation errors.
6. Check provider status independently before changing routing.

Repeated connection failures can accumulate timeout penalties. Do not increase retries until worst-case latency and streaming behavior have been tested.

### Route rejected or model not found

Check the `AIGatewayRoute` Accepted condition and generated HTTPRoute. The model must exactly match one of the three configured IDs. Verify the AI Gateway controller watches `agent-router` and Envoy Gateway can reach its extension manager.

### Gateway unavailable

Check the Gateway Programmed condition, load-balancer address, DNS, certificate reference, both proxy pods, and PDB. If only the gateway path is failing, use the direct OpenCode providers as the emergency bypass. Restore Git/Flux state rather than leaving live patches.

### Metrics or logs missing

Confirm the four monitor resources are accepted by Prometheus and their selectors still match workloads. Metrics collection is declared in Git. Envoy access logs were not reliably visible in Loki during validation and remain follow-up work.

## Poptart proof-of-concept teardown

The earlier Poptart deployment was retired after fivealive passed validation. Removed items included:

- Agent Router client and provider Secrets;
- Envoy AI Gateway, its CRD release, and Envoy Gateway Helm releases;
- Envoy Gateway-specific CRDs;
- the two Envoy namespaces;
- the topology injector webhook and residual certificate-generation RBAC;
- the POC GatewayClass, Gateway, and routes; and
- the former Envoy load-balancer allocation at `10.0.102.251`.

Post-teardown checks found no Envoy/AI Gateway Helm releases or residual Envoy-specific cluster resources. The two remaining CRDs containing `envoy` belonged to Cilium and were intentionally preserved. The existing Cilium Gateway and routes remained programmed.

External DNS records, local POC artifacts, and whether Poptart-only provider credentials should be revoked were not independently verified. The Poptart Cilium LB IP pool still contains a comment/reservation for `10.0.102.251`; cleanup is deferred and must be evaluated separately.

## Known limitations and deferred work

- Mid-stream provider failure and client handling of a complete provider outage were not explicitly validated.
- Abrupt node failure was not tested; replica validation covered graceful pod removal and replacement.
- Repeated connection failures can impose roughly one timeout per provider; retry/timeout tuning needs separate testing.
- Envoy access logs were not reliably available in Loki.
- Provider reasoning, token consumption, and cost have not been compared systematically.
- DeepInfra produced inconsistent streaming completion IDs during some tests; impact appeared low.
- Network policies are a separate workstream and are not present here.
- Dashboards, alerting, and cost management are separate follow-up workstreams.

## Source of truth

- `gateway.yaml`: GatewayClass, Gateway, EnvoyProxy, traffic policy, and endpoint.
- `deepseek-flash.yaml`: prioritized route, model overrides, retry/failover.
- `deepinfra.yaml` and `fireworks.yaml`: upstreams, TLS, provider authentication, and explicit routes.
- `auth.yaml`: client API-key enforcement.
- `secrets.yaml`: Vault-backed ExternalSecrets.
- `monitoring.yaml`: Prometheus monitors.

Controller releases and versions are under `infrastructure/fivealive/infra-stage2/agent-router`. Namespaces and CRDs are managed in infra stage 1; the cross-namespace TLS certificate ReferenceGrant and Cilium load-balancer address are in infra stage 3.
