# ArgoCD — HomeLab GitOps

k3s HA cluster on 4× Raspberry Pi 5, managed entirely via GitOps. Entry point: `bootstrap/app-of-apps.yaml` → `apps/`.

## Cluster

- **Nodes:** 1 worker Archer `10.10.50.21`, 3 control-plane Lana/Pam/Cheryl `10.10.50.22-24`, KubeVIP API `10.10.50.20`; IPv6 `fdbf:c39a:a943:50::21-24` (static, homelab-ansible `general_ipv6_token`; the GUA stays SLAAC), KubeVIP API IPv6-only `fdbf:c39a:a943:50::20`
- **Networking:** MetalLB BGP `10.10.50.30-39` + `fdbf:c39a:a943:50::30-39`, Traefik `.30`, Pi-Hole `.31`, Flannel (Multus decommissioned — `resources/unused/multus/`)
- **Storage:** Longhorn (HA), CloudNativePG (PostgreSQL HA), Redis HA
- **Secrets:** Sealed Secrets + 1Password-Connect + External Secrets Operator (Reflector retired: `resources/unused/reflector/`)
- **Auth:** Authentik (OIDC/forward auth for Traefik)
- **Monitoring:** kube-prometheus-stack, Loki, Alloy

## Application Manifest Pattern

Each `apps/<name>/application.yaml` is an ArgoCD `Application`. Three patterns:

- **Upstream chart (multi-source Helm)** — infrastructure and apps with a maintained upstream chart (traefik, longhorn, authentik, monitoring, …): one source refs this repo (`ref: config`) for `values.yaml`, another pulls the chart from upstream. Chart version pinned in `targetRevision`, updated by Renovate.
- **homelab-charts wrapper** — apps *without* a fitting upstream chart (paperless-ngx, influxdb, homepage, the exporters, …): the chart lives in the sibling repo [homelab-charts](https://github.com/gyulaasztalos/homelab-charts) (checked out at `../homelab-charts`) as a thin wrapper over its `common` library chart, which renders the homelab conventions (StatefulSet for RWO state, ExternalSecrets, Traefik IngressRoute + authentik middlewares, ServiceMonitor, CNPG `Database`, app-owned Middleware). Sources: `ref: config`, then `path: charts/<name>` at `targetRevision: main` with `valueFiles: $config/apps/<name>/values.yaml`, plus an optional `apps/<name>/post-install` source for Grafana dashboards, PrometheusRules and non-mandatory cross-namespace objects. `apps/whoami` is the minimal reference. Prefer this over a community chart that fights the conventions (plain `Ingress`, Deployment on an RWO PVC, inline secrets). homelab-charts' own `CLAUDE.md` holds the values contract and test gates.
- **Kustomize over a chart** — only when the chart's rendered output must be patched and no value exposes the field: `apps/<name>/kustomization.yaml` renders the chart via `helmCharts:` (version bumped by Renovate's kustomize manager) plus `patches:`, and the Application points `path:` at `apps/<name>`. Relies on `kustomize.buildOptions: --enable-helm` in argocd-cm. Keep `releaseName` equal to the old Helm release name, or every resource is renamed and the old ones pruned. Diff the render against the old Helm render before switching. (e.g. `apps/metallb`, for the frr liveness probe; `apps/rancher`, for the rollout strategy.)

Plain hand-written manifests (`path: apps/<name>/install`) are retired for apps — every former `install/` app was migrated to homelab-charts. Only `apps/cluster-defaults` (cluster-wide LimitRange, not an app) still uses it.

## Adding or Modifying an App

1. Create `apps/<name>/application.yaml` (copy existing as template)
2. Add `values.yaml` if needed
3. Register in `apps/kustomization.yaml`
4. Push to `main` — ArgoCD auto-syncs (`selfHeal: true`, `prune: true`)

A homelab-charts app spans **two repos**: add `charts/<name>/` there (generic `values.yaml` on `example.com`) and the Application + tailored `values.yaml` here. Push homelab-charts **first** — the Application tracks `charts/<name>` on `main` and errors until the path exists. For an app that already runs, push a values change **here first**: homelab-charts' defaults go live at once too, and a half that isn't overridden here yet (e.g. a new `securityContext` with the old image) breaks the app. An app with in-app OIDC also needs a provider + application in the Authentik blueprints (`apps/authentik/pre-install/`) and its client-secret field added to the 1Password item `authentik-blueprint-secrets` **before** pushing — a missing property fails that whole ExternalSecret, freezing every provider.

## Retiring an App

Applications deliberately carry **no** `resources-finalizer.argocd.argoproj.io`: app-of-apps prunes, so a slip in `apps/kustomization.yaml`, a moved app dir or a bad merge would cascade-delete what the app deployed — CRDs (and with them every custom resource of that kind, cluster-wide: Longhorn volumes, ExternalSecrets, IngressRoutes), manifest PVCs, the CNPG `Cluster`. Without the finalizer a removed Application only orphans its resources. So retirement is two pushes:

1. Add `finalizers: [resources-finalizer.argocd.argoproj.io]` to `apps/<name>/application.yaml`, push, and wait until ArgoCD has synced it — the finalizer must be on the live Application.
2. Move `apps/<name>` to `resources/unused/<name>` and drop it from `apps/kustomization.yaml`, push. ArgoCD deletes the Application and everything it deployed.

Left behind and deleted by hand if wanted: the namespace (`CreateNamespace=true` is not tracked), PVCs from `volumeClaimTemplates`, and objects the app created at runtime (reflected/generated Secrets, CRs it wrote). Before step 1, make sure nothing still depends on the app.

## Bootstrap (Fresh Cluster)

```bash
# 1. Install ArgoCD
helm repo add argo https://argoproj.github.io/argo-helm && helm repo update
#    bootstrap-values.yaml must set configs.cm."kustomize.buildOptions": --enable-helm,
#    or apps/metallb (kustomize-over-chart) fails to render until the argocd app syncs,
#    and configs.repositories.bitnami-oci, or the redis chart can't be pulled.
helm install argocd argo/argo-cd --namespace argocd --values bootstrap-values.yaml

# 2. Apply sealed-secrets master key BEFORE bootstrapping (stored in 1Password)
kubectl apply -f sealed-secrets-key.yaml

# 3. Trigger app-of-apps
kubectl apply -f bootstrap/app-of-apps.yaml

# 4. After bootstrap, apply manual EndpointSlice for Unifi redirect
kubectl apply -f apps/traefik/post-install/unifi-redirect.yaml
```

## Sealed Secrets

```bash
kubeseal --controller-name sealed-secrets -o yaml < secret.yaml > sealed-secret.yaml
kubectl get secret -n kube-system -l sealedsecrets.bitnami.com/sealed-secrets-key -o yaml > sealed-secrets-backup.key
```

## Renovate

Auto-updates `targetRevision` and image tags. Minor/patch: auto-merged weekdays 05:00–16:00 + weekends (Europe/Budapest). Major: PR only, except GitHub Actions, which auto-merge too.

Renovate bumps a chart but not its `values.yaml`. `.github/workflows/values-sync.yml` opens a PR (as its own GitHub App) that syncs the file with the new chart version. What is set by hand on GitHub: `docs/github-setup.md`. Reviewing the customizations stays manual (skill `chart-values-sync`).

## Conventions

### ExternalSecret `secretKey` names use underscores
`spec.data[].secretKey` is referenced from `spec.target.template` as a **Go template field** (`{{ .my_token }}`), so it may only contain letters, digits, and underscores — `my-token` fails to render with `bad character U+002D '-'`. The manifest is valid YAML and ArgoCD syncs it happily; the Secret just never populates, and the resource status shows only `could not update secret` / `SecretSyncedError`. Get the real error from events:
```bash
kubectl get events -n <ns> --field-selector involvedObject.name=<externalsecret-name>
```
(`{{ index . "my-token" }}` works around a hyphen, but keep to underscores for consistency.)

### Grafana provisioning (kube-prometheus-stack sidecars)
- **Dashboards:** ship a ConfigMap labeled `grafana_dashboard: "1"` with a `grafana_folder` annotation, generated via kustomize `configMapGenerator`. The dashboards sidecar has `searchNamespace: ALL` — discovered in any namespace.
- **Datasources:** ship a Secret labeled `grafana_datasource: "1"` (an ExternalSecret rendering the datasource YAML works well for token-bearing sources). The **datasource** sidecar's `searchNamespace` is set to `ALL` in `apps/monitoring/values.yaml` so app-owned datasources are found outside the `monitoring` namespace — it is NOT `ALL` by default in the chart.

### Prometheus auto-discovery
`serviceMonitorSelectorNilUsesHelmValues: false` (+ empty selectors) means **all** `ServiceMonitor` and `PrometheusRule` objects are auto-discovered regardless of labels/namespace — no `release:` label needed. Control metric cardinality with ServiceMonitor `metricRelabelings` (drop noisy high-cardinality label values at scrape time) — rPi is memory-constrained.

### TLS: one wildcard certificate, served from Traefik's default store
cert-manager issues `*.local.asztalos.net` into `cert-manager/local-asztalos-net-tls` (Certificate in `apps/cert-manager/post-install/`), and a `TLSStore` named `default` in the same namespace makes it Traefik's default certificate. Routes don't name a Secret: every IngressRoute/IngressRouteTCP has `tls: {store: {name: default}}` (homelab-charts: `ingressRoute.tlsSecretName: ""`). Not `tls: {}`: ArgoCD's server-side apply turns the empty map into `null`, which the CRD rejects, and the app stays `Unknown`. Traefik ignores `store` on a route, so it only marks the intent. No per-namespace Secret copies. The bare-metal Pi-hole reads the same Secret through `pihole-cert-reader`.

### Authentik: SSO for humans, tokens for machines
Guard the **browser** path by attaching the `traefik/authentik` forward-auth + `traefik/default-headers` middlewares to the IngressRoute. An app that sends its **own CSP** gets a per-app copy of `default-headers` without it instead (`actual-budget-headers`, `cake-order-headers`): a Traefik headers middleware overwrites the app's header. **API** clients (HA, Grafana, exporters) should hit the in-cluster `Service` directly — that bypasses Traefik/Authentik entirely, so authenticate them with API tokens. Apps whose own login can't delegate to OIDC still work: Authentik just gates who reaches the UI.

### DNS: Pi-hole → unbound, DNSSEC validated
Two Pi-holes: the in-cluster primary (`.31`, upstream `apps/unbound`) and a bare-metal secondary on raspberrypi `10.10.50.5` (own upstream; homelab-ansible role `pihole_host`). nebula-sync copies the primary's `dns` and `misc` config to it (02:55, or on pod restart), so change Pi-hole config, local DNS records included, **on the primary only**. unbound resolves recursively from the root servers; `forward-records.conf` (Cloudflare DoT) is mounted but its `include` is commented out on purpose.
- Both unbound and Pi-hole validate (`FTLCONF_dns_dnssec`), so clients get the `ad` flag. Pi-hole needs negative trust anchors (`FTLCONF_misc_dnsmasq_lines`) for every zone it forwards outside the global DNS: `local.asztalos.net` (`asztalos.net` is signed at Cloudflare with no delegation for `local`, so the UDM's unsigned answers would be bogus), `cluster.local` and the ULA `/48` reverse zone. dnsmasq ≥ 2.92 treats RFC1918 reverse zones and single-label names as unsigned by itself. A new conditional-forward zone (`FTLCONF_dns_revServers`) needs an anchor too.
- `misc.dnsmasq_lines` is read-only through the Pi-hole API (FTL ≥ 6.8), so nebula-sync can't copy it. Keep it identical in homelab-ansible `inventory/host_vars/rPi.yml` (`pihole_host_dnsmasq_lines`). If the two differ, every config sync fails with HTTP 400 and nebula-sync restart-loops, and each retry restarts the secondary's FTL.
- Client names come only from PTR (the UDM's DHCP names and Pi-hole's own local records). `FTLCONF_resolver_networkNames: "false"`: with this fallback on, a client without a PTR inherited the name last stored for its IP and re-saved it hourly, so names from old DHCP leases stuck to new devices and never expired. A client without a PTR shows as its bare IP, and that is intended. Don't hand out fixed IPs to name devices. After changing name resolution, `pihole networkflush` + an FTL restart on both Pi-holes clears names already stored.

### Stateful workloads on rPi
Single-writer databases use a **StatefulSet** (not Deployment) with a Longhorn RWO `volumeClaimTemplate`; set pod `securityContext.fsGroup` to the image's uid/gid so the non-root process can write. Persist only real state dirs — don't PVC a config dir that holds no state (GitOps drift). Auto-setup via env vars (e.g. `DOCKER_INFLUXDB_INIT_*`) beats manual post-install exec steps where the image supports it.

## Known Constraints

- `EndpointSlice` for `unifi-redirect` must be applied manually — `argocd-cm` excludes `Endpoints` and `EndpointSlice`, so anything a chart renders of those kinds is silently dropped. That is why etcd is scraped through a static `kube-etcd` job in `apps/monitoring/values.yaml` instead of `kubeEtcd.endpoints`; a changed control-plane IP has to be updated there.
- flannel (v0.28) ignores a peer's IPv6-only VXLAN endpoint change (`handleUpdateLeaseEvent` only compares IPv4 when IPv4 is unchanged). After a node's IPv6 address changes, the other nodes keep tunnelling to the old one and IPv6 pod traffic to that node is dead until they restart k3s or get `bridge fdb replace <VtepMAC> dev flannel-v6.1 dst <new> self permanent`. flannel takes the first IPv6 address of eth0 (permanent ones first), which is why the node ULA is static.
- Paperless-NGX requires a manual SQL command after first install — see `apps/paperless-ngx/README.md`
- High memory pressure on rPi hardware; OOM kills possible under full load
- Pi 5 `macb` NIC can wedge its transmit queue (`NETDEV WATCHDOG: transmit queue 0 timed out`) — the node stays up with carrier and IP intact but sends nothing, so it is unreachable and cannot be fixed remotely. A **switch port bounce does not clear it**; only a full interface deconfigure/reconfigure does. Tell-tale: ARP *and* IPv6 NDP both `INCOMPLETE` from another node on the same segment. The driver usually self-recovers in ~5s; `nic-watchdog.service` (homelab-ansible, `roles/rpi5_cluster`) handles the cases where it does not.
