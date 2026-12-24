# Values review checklist

For every customization (from `cvs.py analyze`), and for what the chart renders with them.
Back each finding with evidence: the rendered manifest, Prometheus data, cluster state, or
upstream source/docs. The cluster is 4× Raspberry Pi 5 with 8 GB each (archer worker; lana, pam,
cheryl control planes) and memory *requests* are the scarce resource: most nodes sit
above 80 % requested, and a pod that restarts may not fit back (see `homelab-risk-posture-and-hardware-budget`;
never propose hardware).

Prometheus through the apiserver proxy:

```bash
PROM=/api/v1/namespaces/monitoring/services/monitoring-kube-prometheus-prometheus:9090/proxy/api/v1
kubectl get --raw "${PROM}/query?query=<urlencoded PromQL>"
```

## 1. Resources

- Every container has a memory request and a memory limit; **no CPU limits** (CFS quota
  throttles bursty work; the cpu request is what allocates CPU). Owner's convention.
- Memory request sizing rule: `max(p95 × 1.2, peak × 0.8)` of working set over 5 days
  (Prometheus retention). Check `git log -S` on the value first: it may have been sized on
  purpose (`memory-request-sizing-rule`).
  ```promql
  max by (container) (quantile_over_time(0.95, container_memory_working_set_bytes{namespace="<ns>",container!="",container!="POD"}[5d]))
  max by (container) (max_over_time(container_memory_working_set_bytes{namespace="<ns>",container!="",container!="POD"}[5d]))
  ```
- A pod restarted in the last 5 days has a short history: say so instead of resizing.
- Limits far above use are fine; limits near the peak risk OOM kills.

## 2. Replicas and HA

- What does a second replica actually buy? Leader-election standbys do nothing until the
  leader dies; a stateless webhook matters only while a node is down. Weigh it against the
  memory request it reserves on full nodes.
- `replicas: 1` with a PDB `minAvailable: 1` blocks every node drain: the PDB must go too.
- Admission webhooks with `failurePolicy: Fail`: what is rejected while the webhook is down
  (check the `rules`: `/status` subresources are only covered when listed).

## 3. Placement

- Affinity/anti-affinity label selectors must match the labels the chart *renders* on the
  pods they are meant to spread (a global affinity often matches one component only).
- No hostname pinning or one-off placement; fix requests/reservations instead
  (`no-ad-hoc-pod-placement`).

## 4. Probes

- What does each probe's endpoint check? A `Ping` endpoint makes liveness pointless; under
  memory pressure a liveness probe can kill a starved but healthy process.
- Readiness should reflect ability to serve where traffic depends on it.

## 5. Dead and no-op settings

- Settings for components the chart does not render with these values (disabled
  sub-charts, a cert controller replaced by cert-manager): reset to upstream.
- Customizations equal to upstream's own default after the sync are no-ops: the analysis
  lists them under "Upstream now defaults to your value".
- A setting can look like a no-op and still be why another one exists: Traefik's
  required anti-affinity did nothing for a DaemonSet, but it was why the rollout had to
  stop the old pod first. When one change touches both, check the rollout of the change
  itself: running pods keep the old spec until replaced, so a surge pod can be blocked
  by the very rule the change removes.
- Rollouts stay stop-first (`maxUnavailable: 1`, `maxSurge: 0`) where a second pod
  cannot fit: DaemonSets whose pods occupy every eligible node, and memory-heavy
  Deployments the nodes have no request headroom to double. Never reset such an
  override to a surge default. A surge override is fine only where the new pod can start
  beside the old one (no host ports, no required anti-affinity against itself, small
  requests), as with kube-vip.
- Duplicates and unused objects, including those in the app's pre-/post-install
  manifests: a hand-written Service, port or label that repeats what the chart already
  renders, or that nothing uses. Recommend removing them, never "harmless, leave it".
  Keep the chart-native feature and delete the hand-written copy, even when that
  touches more files.

## 6. Images

- Don't override `image.tag`: Renovate bumps the chart and the tag follows its appVersion.
  A pinned tag needs a reason (e.g. the chart's appVersion lags the app's releases). To
  unpin, put back upstream's line: commented out when it holds a version, as is when it is
  `""`, `null` or `latest`.
- Image versions follow the chart: a `tag:`/`digest:` or `image: repo:tag` string holding
  a version is commented out, even when it is upstream's own line (the merge does this for
  image maps). Renovate bumps any version it finds, which can move an image past what the
  chart supports, or file PRs for an image that doesn't even render (a disabled sub-chart,
  legacy mode, backup or init feature). `latest`, `""` and `null` stay as upstream has them:
  nothing to bump, and the diff to upstream stays minimal. Comment out the parent key too when nothing else is left under
  it: an empty key is null, and null deletes the chart's default map. Check with
  `grep image: ` on the render.

## 7. Monitoring

- ServiceMonitor on when the app exposes metrics; all ServiceMonitors/PrometheusRules are
  auto-discovered (no `release:` label needed).
- Cardinality: count series per target (`count by (job) ({namespace="<ns>"})`) and use
  `metricRelabelings` for high-cardinality labels. Prometheus' memory is the constraint.
- Dashboards via the Grafana sidecar labels (CLAUDE.md, "Grafana provisioning").

## 8. Networking and access

- Dual-stack Services where the IPv6 project needs them (`ipv6-dual-stack-project`).
- Browser access through a Traefik IngressRoute with the `traefik/authentik` +
  `traefik/default-headers` middlewares; an app with its own CSP gets a per-app headers
  copy without CSP. Machine clients use the in-cluster Service with tokens. (CLAUDE.md)
- No plain `Ingress` where the convention is IngressRoute.

## 9. Secrets

- No secret values inline in values.yaml; use an `existingSecret` fed by an ExternalSecret
  (1Password) or a SealedSecret. ExternalSecret `secretKey`s use underscores.

## 10. Persistence

- Single-writer state: StatefulSet + Longhorn RWO `volumeClaimTemplate`, `fsGroup` set to
  the image's uid/gid. Don't put a PVC on a config dir that holds no state.
- Rewrite-heavy volumes belong in the `longhorn-temp` group (`longhorn-move-volume-to-temp-group`).

## 11. Security context

- Keep the chart's hardened defaults (non-root, seccomp RuntimeDefault, dropped
  capabilities, read-only root FS). Flag any customization that weakens them and ask why.

## 12. Chart warnings

- `helm template` NOTES or deprecation warnings for keys in use; keys the chart has
  renamed (the analysis' "removed" list against the target values).

## 13. New upstream keys

Every review also screens the keys upstream added since the base version (`cvs.py new-keys`),
not only the owner's customizations. Most are defaults that change nothing; look for the
ones that would fix a finding of this review, close a gap seen live (security, probes,
monitoring, resources) or replace a workaround (a hand-written manifest, a kustomize patch,
an `extraArgs` flag). Propose them as findings like any other, with the evidence; skip
features for setups the homelab doesn't have (cloud providers, HA modes it won't run).

## Report shape

| # | Setting | Finding | Evidence | Recommendation |
|---|---------|---------|----------|----------------|

Most important first. Then one line each for what was checked and is fine as is. End with
a question: which findings to fix.
