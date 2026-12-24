# Known issues, fingerprints and accepted noise

> **Site-specific.** The baselines, the accepted noise and some failure modes below describe
> the original homelab (4× Pi 5 8GB, k3s). On another cluster, re-baseline and prune this
> file as described in `../ADAPTING.md`, step 5.

Use this file to classify what `healthcheck.sh` found. For each finding, decide:
**accepted noise** (mention briefly), **known failure mode** (name it and point to its
memory note), or **new** (investigate). Memory notes are named by their slug. They live in
the project's auto-memory and are listed in `MEMORY.md`. Read a note before acting on its
failure mode, because it holds the details and past decisions.

The baselines below were taken on 2026-11-19. When the cluster changes (new apps, upgraded
hardware, changed reservations), update them here instead of re-deriving them every run.

## Healthy baselines

| Metric | Healthy | Warning | Incident seen |
|---|---|---|---|
| Watches per apiserver | 500–1,100, total ~2,400 | one >1,400 sustained for hours | 1,500–1,740 on one, ~150 on another |
| apiserver (k3s) RSS | 2.0–2.8 GiB | >3.5 GiB | 4.6–5.1 GiB |
| MemAvailable, control plane | 1.6–2.5 GiB | <1.2 GiB | 0.26 GiB |
| MemAvailable, archer | 2.0–3.0 GiB | <1.2 GiB | — |
| Major faults/s (10m rate) | <100 | >300 for more than one sample | 1,600–3,800 |
| etcd leaders | exactly 1 | — | 2 (split, after restarts) |
| etcd leader changes | 0, or 1–2 per k3s restart | changes without a restart | several per hour |
| etcd WAL fsync p99 | <0.03 s | >0.1 s | — |
| Longhorn volumes | all `healthy` (16 as of 11-19) | `degraded` | `faulted` |
| Longhorn backups | `default`-group volumes backed up daily ~02:00, all <26h old | any STALE | — |
| Container WS / memory limit | <75% | >85% for hours, since it thrashes before any OOM | Rancher 97–99% → lost lease |
| Rancher working set (limit 2Gi since 2026-12-01) | <1.6 GiB | >1.75 GiB | 1.79 GiB at the old 1800Mi limit → restart |
| Free request headroom | the biggest pod (prometheus, 2112Mi) fits on ≥1 node after a reshuffle | no node can take the biggest pod | prometheus Pending |

Allocatable is 5514Mi on the control-plane nodes (kube-reserved 1536Mi + system-reserved
512Mi) and 7050Mi on archer. Swap is OFF on all nodes, so memory trouble shows up as major
faults (file-page thrash) and evictions, not as swap use.

## Accepted noise (report in one line, don't investigate)

- **Watchdog** firing: the dead man's switch, always on. If it is NOT firing, that is the
  problem. (`alerting-topology-kuma-and-deadmans-switch`)
- **KubeCPUOvercommit / KubeMemoryOvercommit**: firing since the 2026-11-14 right-sizing.
  Requests intentionally sum past what a node loss could absorb.
- **TargetDown nut-exporter**: since 2026-07-24. The exporter times out against upsd, and
  it still scrapes the removed Keor UPS. A separate task was offered for it.
- **helm-install-gateway-api-crd FailedCreate** in kube-system: blocked by the LimitRange
  since the 1.37 upgrade. The owner chose to ignore it. (`k3s-gateway-api-crd-job-ignored`)
- **Longhorn instance-managers on `longhorn-critical`**: expected until the next Longhorn
  upgrade or node drain. The `system-node-critical` setting only applies to idle
  recreation. (`control-plane-swap-thrash-follows-watches`, "path 1")
- **EtcdIsVoter=True** node condition: informational, not pressure.

## Known failure modes and their fingerprints

### Control-plane watch imbalance → memory collapse
`control-plane-swap-thrash-follows-watches`

How it shows:
- One apiserver holds >1,400 watches for hours while another has a few hundred.
- That node's k3s RSS climbs toward 4–5 GiB and its major faults rise into the hundreds or thousands per second.
- Then come etcd "receiving database snapshot", `leaderelection lost` exits of k3s, and the watches cascade to the next node.

Mitigation in place: `--kube-apiserver-arg=goaway-chance=0.001`. After a k3s restart the imbalance should fade within about 70 minutes. If it persists for many hours, goaway is not doing its job, and that is new information.

### Rancher hits its own memory limit
`rancher-limit-thrash-and-kubeversion-gate`

How it shows:
- KubeAggregatedAPIDown for `v1.ext.cattle.io`.
- The rancher container terminates with reason=Error exit=1, and `kubectl logs --previous` ends in `[FATAL] leaderelection lost for cattle-controllers`.
- archer (or whichever node hosts Rancher) shows a major-fault spike while the node still has plenty of MemAvailable.

Confirm with:
```promql
container_memory_failures_total{failure_type="pgmajfault",scope="container",namespace="cattle-system"}
```
and Rancher's working set against its limit. This is not node pressure.

Until 2026-12-01 this recurred every 4–5 days at the old 1800Mi limit. Rancher 2.16.0 supports k3s 1.37, so the 2Gi limit from git is live now, and the owner confirmed 2Gi is the intended limit. A restart at the limit is now a finding again. On 2026-12-02 rancher 2.16.0 was OOM-killed at 2Gi twice, ~1.3 days after its start, and the owner decided to leave it as is: report every restart/OOM kill and the working-set trend in each check, but don't propose a limit change unless the pattern gets worse.

### Kubelet eviction ranking hits the wrong pod
`control-plane-swap-thrash-follows-watches`

How it shows:
- `Evicted` events.
- A hard eviction takes pods whose usage exceeds their request. The worst case is the Longhorn instance-manager, which stops every engine and replica on that node, so volumes degrade and the CNPG primary fails over.

Fix pattern: right-size the requests of the evicted pods. The rule is request = max(p95×1.2, peak×0.8), rounded up to 16Mi, with a 32Mi floor.

### LonghornNodeDown from kubelet memory pressure (not a storage outage)
Seen on 2026-11-23, lana, 08:02–08:20 CET.

Longhorn marks its node not-ready whenever the Kubernetes node reports MemoryPressure. The Longhorn node events read "Kubernetes node X has pressure: KubeletHasInsufficientMemory", then "Waiting for disk … to be ready". The engines and replicas keep running and the volumes stay healthy.

Confirm with:
```bash
kubectl get events -n longhorn-system --field-selector involvedObject.name=<node>
```
Then find what pushed MemAvailable under ~1 GiB.

On the Prometheus node, the usual trigger is the TSDB head compaction every 2 h (07:00Z, 09:00Z, …), which adds 200–350 MiB of RSS for a few minutes. It bites when it coincides with watches moving onto that node's apiserver, or with slow growth of the node's pods.

### ESO webhook restarts every 5 min (cert lookahead > renewBefore)
How it shows: the `external-secrets-webhook` pods show `Completed exit=0`, with hundreds of restarts. Their logs end in "certs are not valid at now + lookahead, triggering shutdown" (`certLookahead` 2160h).

The webhook's default lookahead is 90 days, longer than cert-manager's `renewBefore` (360h), so it shuts down on every cert check once the self-signed cert has less than 90 days left. `webhook.lookaheadInterval: "168h"` in `apps/external-secrets/values.yaml` prevents this. If it shows up again, check that this value is still set and still below `renewBefore`.

### Pending pod from fragmentation
How it shows: a large pod (usually prometheus at 2112Mi) is Pending after a rollout reshuffle, although the free memory summed across the cluster would fit it.

Check the per-node free headroom section. The fix is to move a smaller pod off one node, which needs the owner's consent.

### Native sidecars missing from request sums
CNPG pods carry `plugin-barman-cloud` as an initContainer with `restartPolicy: Always`, so a postgres pod requests postgres + 256Mi. `healthcheck.sh` already counts these. Hand-written sums must count them too.

### Longhorn strict-local phantom replica
`longhorn-strict-local-phantom-replica`

How it shows: after node MemoryPressure, a strict-local volume gets an unschedulable duplicate replica, and its snapshots and backups fail with "BUG: replica should be 1". Look for not-Completed Longhorn backups or a degraded volume.

### Longhorn actual size creeps on a rewrite-heavy volume (snapshot chain)
`longhorn-move-volume-to-temp-group`

Seen on flexget (and pihole) until 2026-12-11.

`default`-group volumes get a snapshot every 4 h (retain 6) but a filesystem trim only weekly (Sun 05:00). A volume whose app rewrites a database keeps every overwritten block in the snapshot chain. Longhorn's actual size then climbs tens of MiB per day while the filesystem itself barely grows, and the Sunday trim (StorageClass `unmapMarkSnapChainRemoved: enabled`) resets it.

How it shows:
- LonghornVolumeActualSpaceUsedWarning (>90%) firing late in the week, cleared after Sunday.
- `longhorn_volume_actual_size_bytes / longhorn_volume_capacity_bytes` far above `kubelet_volume_stats_used_bytes / kubelet_volume_stats_capacity_bytes` for the same PVC.
- The oldest snapshot of the volume holds most of the space.

The fix is the **`temp` group** (daily backup + daily 01:00 trim, no 4-hourly snapshots), through the `longhorn-temp` StorageClass. Don't make the trim daily for the whole `default` group: every trim drops that volume's local snapshots, and the owner declined that.

A class's group (`recurringJobSelector`) is copied onto a volume only when the volume is created, so changing the class does not move an existing volume. To move one, recreate it as a CSI PVC clone through `longhorn-temp`; the memory note has the two-push, double-clone procedure. A Longhorn UI restore from backup skips the class and lands in `default` (pihole's volume did, 2026-02).

flexget (`config-flexget-0`) and pihole (`pihole`) are in `temp` since 2026-12-11. If either shows this pattern again, check that its Longhorn volume still carries `recurring-job-group.longhorn.io/temp`.

### frr-k8s BGP not self-healing
`frrk8s-bgp-no-autoheal`

How it shows: `frrk8s_bgp_session_up == 0` on a node (`peer="10.10.50.1"` or `peer="fdbf:c39a:a943:50::1"`), or LoadBalancer IPs (Traefik .30, Pi-hole .31) are unreachable after a network blip. The fix is deleting the broken frr-k8s pod, which needs consent.

### Pi 5 macb TX-queue hang
`rpi5-macb-tx-queue-hang`

How it shows:
- A node goes NotReady or unreachable while it still has link.
- ARP and IPv6 NDP are INCOMPLETE from the other nodes.
- The kernel log counts `NETDEV WATCHDOG` / `transmit queue timed out` lines.

ssh fails while the hang lasts. `nic-watchdog.service` handles the cases the driver doesn't recover from.

### NFS backup target stale or hung
`nfs-soft-mount-tuning-scope`

How it shows: Longhorn backups failing, high load with processes stuck in D state, or `EBADHANDLE` errors.

### k3s auto-upgrade surprises
`k3s-auto-minor-upgrades-stable-channel`

How it shows: the node versions changed since the last check, or apiservers have recent start times with no restart anyone knew about. A minor jump can break charts that have a `kubeVersion` gate.

### Renovate auto-merge breaking an app
How it shows: a CrashLoopBackOff that starts right after a Renovate merge.

Check:
```bash
git log --since=<window> origin/main
```
Then read the release notes of the bumped image. Example: paperless-ngx 3.5.0 restricted ALLOWED_HOSTS, see `paperless-allowed-hosts-3-5`. `healthcheck.sh` prints the merges in the window.

Renovate's `automergeSchedule` allows weekdays 05:00–16:00 plus weekends (Europe/Budapest). Until 2026-11-26, `platformAutomerge: true` let GitHub merge as soon as checks passed, at any hour (11-25 20:43 authentik, 11-26 01:52 traefik). It is `false` since then, so Renovate merges itself, only inside the window. A merge outside the window is now itself a finding: check `renovate.json` for a reverted `platformAutomerge` and the PR's `mergedBy` (a human merge is fine). (`renovate-platform-automerge-ignores-schedule`)

Merges are slow on purpose. Renovate merges only during its own runs, every few hours, and with `rebaseWhen: conflicted` it rebases a PR only when it conflicts with `main`. A green automerge PR waiting a day is normal; the owner accepted this on 2026-12-01. A failed `lint` check from a kube-linter download 403 is a transient GitHub error: re-run the failed job (`env -u GH_TOKEN gh run rerun <id> --failed`). Don't propose pinning.

### Rollout co-locates real usage on one control-plane node
`control-plane-swap-thrash-follows-watches`

How it shows: right after a merge, a node's pod working set jumps by ~1 GiB without any pod growing, because the rollout's new pods (e.g. authentik server + worker) both landed there. MemAvailable sits under 1 GiB with 150–300 faults/s for hours, then k3s on that node stalls and the watch cascade takes down the other servers. Compare `sum(container_memory_working_set_bytes{node="<n>",container!=""})` before and after the merge, and where the moved pods ran before.

### Paperless web worker growth on a control-plane node
`control-plane-swap-thrash-follows-watches`

Seen on 2026-12-03, cheryl: 18:20 CET growth, 19:07 k3s death.

paperless-ngx-0 (req 768Mi) has a granian web worker that grows by hundreds of MiB while it serves document views in the UI, and it **keeps** the memory (RSS ~550 → ~930 MiB, flat for hours). It happened right after consuming new documents, which is when they get looked at. That load arrives with no merge or rollout in git. On a control-plane node that already holds the most watches, it pushes MemAvailable under 1 GiB and leads to node-wide major faults and `leaderelection lost for k3s-etcd`. OCR was *not* involved: the invoices had a text layer.

How it shows:
- The paperless pod's RSS (not cache) steps up minutes after "Consuming …" lines, at the moments of Django `StreamingHttpResponse` warnings (document downloads/previews), then stays flat.
- The pod's own logs are lost on a pod replacement. Loki keeps them: `{namespace="paperless-ngx"}`.

### fleet-agent eviction loop under node memory pressure
`control-plane-swap-thrash-follows-watches`

Seen on 2026-12-07, lana: 163 evictions in 52 min (00:12–01:04 CET).

`cattle-fleet-local-system/fleet-agent` is deployed by Rancher, not ArgoCD, as a BestEffort pod with no requests. Under MemoryPressure the kubelet evicts it first, the Deployment recreates it, it lands on the same node, and it is evicted again about every 20 s. That piles API churn onto an apiserver that is already struggling.

How it shows: the battery's evictions plus `max by (namespace,pod)(kube_pod_status_reason{reason="Evicted"})` count hundreds of `fleet-agent-*` pods. KubeNodeEviction fires for the node.

The kubelet refuses to admit BestEffort pods while the node has MemoryPressure, which is why each replacement dies at once. **The owner decided on 2026-12-07 not to pursue this:** neither the Rancher chart (2.16.0) nor the fleet chart it installs (0.17.0) has a fleet-agent resources value. Report it as a symptom of the node pressure; don't propose a fix unless a chart release adds that value.

### Rancher rollout preempts a pod onto a control-plane node
`control-plane-swap-thrash-follows-watches`

Seen on 2026-12-01 at 05:52 CET, after the rancher 2.16.0 merge.

The rancher chart hardcodes `maxSurge: 1` / `maxUnavailable: 0` for one replica. At the time, values also set `antiAffinity: required`, so the new pod had to fit on a node other than archer, with its 1648Mi request. None had room, so its `rancher-critical` priority preempted a priority-0 pod (paperless-ngx-0). That pod and Rancher's ~1 GiB startup landed on control-plane nodes, and the watch cascade followed.

`apps/rancher/patches/rollout-strategy.yaml` prevents this: it sets `maxSurge: 0` / `maxUnavailable: 1`, so the old pod stops before the new one starts. Rancher being down for a few minutes during a rollout is expected. If a rollout preempts a pod again, check first that the patch still applies to the rendered Deployment.

How it shows:
- A rancher ReplicaSet change in the git merges, followed within minutes by k3s restarts on all servers.
- A priority-0 pod suddenly on another node (the `Preempted` event is gone after an hour; compare `kube_pod_info` by node).

The battery's "WOULD NOT FIT" line for the rancher pod is about moving it to another node. It does not predict a preemption on the next rollout.

### Rancher working-set creep
`rancher-limit-thrash-and-kubeversion-gate`

Rancher's working set crept ~130–150 MiB/day after a restart on 2.15 (11-14 → 11-18: 1.1 → 1.75 GiB). On 2.16.0 it has reached the 2Gi limit much sooner, ~1.3 days after a start (2026-12-02). Track it in the "near their memory limit" section.
