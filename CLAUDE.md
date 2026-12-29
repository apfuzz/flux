# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

GitOps monorepo (Flux CD) for a home lab: two Kubernetes clusters, `poptart` and `fivealive`. Flux syncs `clusters/<name>` from `main` and reconciles everything else from there. Layout follows the [Flux monorepo structure](https://fluxcd.io/flux/guides/repository-structure/#monorepo).

```
clusters/<name>        Flux sync target: ArtifactGenerator + Kustomizations
infrastructure/base    cluster-agnostic infra, split into infra-stage1..3
infrastructure/<name>  per-cluster overlays of infra-stageN
apps/base              cluster-agnostic HelmReleases/apps
apps/<name>            per-cluster overlays
scripts                bootstrap + validation helpers
```

For anything a human also needs to read — the artifact flattening rules and the overlay file conventions — the root `README.md` is the source of truth. This file records only what changes how you edit the repo.

## Validation

Three scripts, together the gate before merging to `main` (no test suite, lint config, or CI workflow in this repo):

```bash
./scripts/validate.sh               # manifests, overlays, Helm charts
./scripts/check-manifest-wiring.sh  # manifests that are never wired up
./scripts/check-shell.sh            # shellcheck over the repo's *.sh scripts
```

`validate.sh` is **vendored from upstream** ([fluxcd/flux2-kustomize-helm-example](https://github.com/fluxcd/flux2-kustomize-helm-example/blob/main/scripts/validate.sh)) — keep it unmodified so it can be updated cleanly, and put repo-specific checks in their own script the way `check-manifest-wiring.sh` does.

It needs the `flux schema` plugin (`flux plugin install schema`) plus `kustomize` or `kubectl` — it falls back to `kubectl kustomize`, so a standalone `kustomize` is optional. `helm` is only needed with `-H`. With no `.fluxschema.yml` present it runs on built-in defaults, validating against the ecosystem catalog at `schemas.fluxoperator.dev`. Useful flags: `-d <dir>` to scope a run, `-e <dir>` to exclude, `-b <file>` to dump every manifest and rendered overlay into one bundle with provenance comments, `-- <flags>` to override the defaults.

Three passes: standalone `*.yaml` outside kustomize/chart directories, each `kustomization.yaml` built with `--load-restrictor=LoadRestrictionsNone`, and Helm charts with `-H`. Currently 359 resources valid, 4 skipped, exit 0 — this does validate the CRDs, so ExternalSecrets, CloudNativePG, Gateway API, Cilium, and cert-manager get real schema checking. The only uncovered kinds are `k8s.keycloak.org/v2beta1 Keycloak` and `talos.dev/v1alpha1 ServiceAccount`: the ecosystem catalog has no schema for either, so `--skip-missing-schemas` passes them silently. That gap is accepted; closing it would take a `.fluxschema.yml` pinning an extra `--schema-location` for those two.

`check-manifest-wiring.sh` covers a gap `validate.sh` structurally cannot. A `*.yaml` inside a kustomize directory that no `kustomization.yaml` lists is skipped by the standalone pass *and* never emitted by any build, so it is neither validated nor deployed. The guard makes that an error, and reports files mentioned only in a comment as parked — the repo's convention for a deliberately disabled manifest, as in `apps/base/kps/recording-rules.yaml`. Matching is a filename heuristic, not a parse of the kustomization.

`check-shell.sh` needs `shellcheck` on PATH (`brew install shellcheck`) and runs it at `-S warning` over every `*.sh` under the given directory (default: repo root). `-S error` / `-S info` raise or lower the bar, `-d <dir>` scopes the run. It errors on zero matches rather than reporting a vacuous pass. Today all four scripts pass, including the vendored `validate.sh` — but that one can't be fixed here if upstream ever trips a check, so it would need excluding at that point.

Still silent after all three: a patch file listed under `resources:` (see `README.md`) — it builds cleanly and stays schema-valid while colliding with the base resource.

## Constraints when editing

`ArtifactGenerator` flattens `*/base/**` and `*/<cluster>/**` into one artifact, so at reconcile time the layout is `base/` next to `<cluster>/`. See "How manifests reach the cluster" in `README.md` for the full picture. The rules that follow from it:

- Overlays reference base with `../base/<app>` and cluster-only dirs with `./<app>`. Never reference across the repo root.
- `clusters/<name>/` is the only synced path; keep base trees out of it.
- Adding an app or infra component means three edits: new directory under `base/`, add it to the `copy` list in `clusters/<name>/artifacts.yaml`, wire it into the overlay `kustomization.yaml`.
- A loose `<app>.yaml` at an overlay root is a `patches:` entry, never a `resources:` entry; a subdirectory is the reverse. A resource dir named as a `patches:` path fails the build, but a patch file listed under `resources:` builds cleanly and applies a partial object that collides with the base resource — `validate.sh` will not flag that, so check it yourself.

## Staged infrastructure

`infra-stage1` (CRDs/operators/storage) → `infra-stage2` (instances needing those) → `infra-stage3` (networking/ingress/external-dns, which need workloads to route to). Chained with `dependsOn` in `clusters/<name>/infrastructure.yaml`; `apps.yaml` depends on `infra-stage3`. Rationale is in `infrastructure/base/README.md` — put a new component in the earliest stage whose dependencies already exist.

## Conventions

- YAML: 2-space indent, LF, final newline, no trailing whitespace (`.editorconfig`).
- HelmRelease settings follow the pattern documented in `apps/base/README.md` (interval 15m, timeout 5m, `driftDetection.mode: warn`, `RetryOnFailure` install/upgrade strategies, `crds: CreateReplace`).
- No comments in Helm values: `values:` blocks are rendered configuration. Put the rationale in the commit message or the owning README, never inline.
- Never run `flux reconcile` to speed things up; Flux reconciles on its own schedule. Commit and wait.
- Never wait in the foreground (`sleep`, polling loops): run the wait in the background and say what is being waited on.
- Secrets are never committed in plaintext. They come from Vault via External Secrets Operator: `ClusterSecretStore` named `vault-backend` (per-cluster under `apps/<name>/external-secrets/css.yaml`) with a per-cluster Kubernetes auth mount (`eso-poptart`, etc.).

## Evidence

No assumptions, no inferences. Every claim about what a chart, manifest, binary, or cluster does must come from a source actually read in this session: the file, the chart tarball (`helm pull` for the exact version), the upstream docs, or live object output.

- Read the source before explaining behaviour. For Helm, pull the exact chart version and read its `values.yaml` and `templates/`; do not describe chart defaults from memory.
- Check that a search or command actually ran. A failed `grep`/`grep`-like command is not evidence of absence, and suppressing stderr hides that it never ran. Re-run and read the error before concluding anything.
- Do not present an invented value as a restored one. Say which number came from a source and which you chose, and why.
- When a claim turns out to be wrong, restate the mechanism from evidence rather than reframing the original guess.

## Network policies

fivealive only, Cilium, allowlist per workload: one policy per component beside its app directory (or `apps/fivealive/network-policies/` when it belongs to no app), selecting pods by their labels, with ingress and egress rules derived from observed Hubble flows rather than guesses. Adding any egress rule flips that pod to deny-by-default egress, so land the allowlist in the same change.

- No DNS egress rules per namespace — the `allow-egress-dns` `CiliumClusterwideNetworkPolicy` already allows port 53 to CoreDNS for every pod. Its `enableDefaultDeny` does not matter; the rule is still an explicit allow once a pod-level policy switches on default deny.
- Apiserver egress is not covered cluster-wide: a controller that talks to the API needs its own `toEntities: [kube-apiserver]` rule on 6443.
- A pod reaching a Gateway-hosted hostname must allow the HTTPRoute **backend pod and pod port**, not the gateway VIP: Envoy is a policy hop and the VIP rule only passes L3/L4.
- Cilium's API rejects a policy whose rule lists are all empty; deny-all egress is `egressDeny: [{}]`.
- `apps/fivealive/external-secrets/` and `apps/fivealive/network-policies/` set no kustomize `namespace:`, so a policy file there needs `metadata.namespace` explicitly.
- One comment per rule, one line.
- Watch `CiliumNetworkPolicyDrops` in `cilium-policy-drops.yaml` after a change.

## Bootstrap

Per-cluster and one-time; the full sequence with commands is in `README.md`. Order matters: install External Secrets Operator (`./scripts/external-secrets-operator/eso.sh <cluster> <vault-address>`) → `HelmRelease flux-operator` → apply `apps/base/flux/flux-forgejo.yaml` and wait for the ExternalSecret → apply a `FluxInstance` pointing at `clusters/<cluster>`. On a brand-new cluster before Vault exists, create the required Secrets from literals by hand (the chicken-and-egg case noted in the README). Once bootstrapped, the `FluxInstance` in the repo manages the cluster and its `sync.path` is set by the overlay JSON patch.
