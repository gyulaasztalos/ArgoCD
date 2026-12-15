---
name: longhorn-postgres-engine-upgrade
description: Move the CNPG postgres volumes (databases/postgres-*, strict-local 1-replica Longhorn volumes) to a new Longhorn engine image offline, one instance at a time, with CNPG reconciliation paused, a switchover before the primary, a verification after every round, and finally the removal of the old engine image. Use it whenever the user wants to upgrade the engine image of the postgres volumes ("upgrade the postgres engine images", "new Longhorn engine, do the postgres ones", "the postgres volumes are still on the old engine"), after a Longhorn upgrade has left them on the old engine, or when they ask how the postgres engine upgrade is done.
---

# Longhorn engine upgrade for the CNPG postgres volumes

The owner live-upgrades every other Longhorn volume in the Longhorn UI. The three postgres
volumes are cycled **offline** instead, one instance at a time, with this procedure. It was
worked out on 2026-09-29 after the earlier method broke a replica, and ran clean on
2026-12-15 (v1.13.0 → v1.13.1, about 1 minute per instance).

## Why it's done this way

These are the reasons behind the procedure. Don't drift back to any of these mistakes:

- **Fencing does not stop the pod coming back.** `cnpg.io/fencedInstances` only stops
  PostgreSQL inside the pod. CNPG recreates a deleted pod within about a second, and kubelet
  mounts the PVC before any container starts.
- **Force-detaching pulls the disk out from under a mount.** With the pod recreated, a
  force-detach in the Longhorn UI removes the block device underneath the mount. Postgres
  then fails with `input/output error` on pgdata. **Never force-detach.**
- **Attaching from the Longhorn UI leaves a stray ticket.** It creates a `longhorn-ui`
  attachment ticket in place of the `csi-…` one. Kubernetes' own VolumeAttachment still says
  `attached=true`, so CSI never re-publishes. The volume stays pinned to that node, and
  detaching the UI ticket later pulls the disk from the running pod. **Never attach from the UI.**
- **Pausing reconciliation is what keeps the pod gone.** `cnpg.io/reconciliationLoop=disabled`
  stops CNPG recreating it. The volume then detaches **by itself** once kubelet unmounts.
  Resuming reconciliation lets CNPG recreate the pod and CSI attach the volume the normal way.
- **The primary is never cycled.** While reconciliation is paused there is no automatic
  failover, so the primary always gets a switchover first.
- **No pod placement worries.** The `longhorn-1r` PVs are strict-local and carry PV
  nodeAffinity, so a recreated pod always lands back on its volume's node.

## Ground rules

- **The go.** If the owner's request already says to do the upgrade ("let's do it now"),
  that covers this exact runbook: the replica rounds, the switchover, the old primary's
  round and removing the old engine image. Otherwise show the pre-check plan and ask once.
  Anything outside the runbook needs its own yes. That includes a force-detach, a UI attach,
  deleting an instance manager, or any fix for a blocker. (`never-change-cluster-without-consent`)
- **Stop on the first surprise.** If a script stops, don't improvise a workaround. Report
  what it printed, and say whether reconciliation is still paused. The script says so
  loudly; failover is off until it's resumed.
- **Never delete old instance managers.** They delete themselves once they hold no engines.
  Live-upgraded volumes keep their engine process in the old instance manager until they
  are detached and re-attached.
- **Don't fix blockers in place.** If a new instance manager can't start (archer ran out of
  CPU requests once and kubelet rejected it `OutOfcpu`), report it with the numbers and
  options. Don't move pods around without a yes.
- The CNPG `Cluster` is ArgoCD-owned. The pause annotation is fine because ArgoCD doesn't
  diff annotations missing from the manifest, the same as with the fencing one. Don't touch
  anything else on it.

## Workflow

The scripts are bash 3.2-compatible and live in `scripts/`. Run them with `bash` from the
repo root. Settings default to `databases/postgres` and `longhorn-system`, and can be
overridden with `CNPG_NAMESPACE`, `CNPG_CLUSTER` and `LONGHORN_NAMESPACE`.

### 1. Pre-check (read-only)

```bash
bash .claude/skills/longhorn-postgres-engine-upgrade/scripts/precheck.sh
```

It prints:
- the target image (Longhorn's `default-engine-image` setting) and the engine images
- the instance managers per node: is the new one running everywhere?
- all volumes grouped by engine image
- the CNPG cluster state
- each instance's volume: node, state, engine, attachment tickets
- the **plan**: replicas first, then a switchover, then the old primary

It exits non-zero with a `BLOCKED` list when something is wrong:
- the cluster is unhealthy
- reconciliation is already paused (a previous run stopped half-way)
- instances are fenced
- a volume isn't attached/healthy, or doesn't have exactly one `csi-…` ticket
- an instance manager isn't running
- the target engine image isn't deployed

Tell the owner about anything blocked and stop.

### 2. Cycle each replica

One instance per run. Wait for `DONE` before starting the next.

```bash
bash .claude/skills/longhorn-postgres-engine-upgrade/scripts/cycle-instance.sh postgres-2
```

It refuses the primary and refuses to run unless the cluster is healthy. Then it:
1. pauses reconciliation and deletes the pod
2. waits until both the Kubernetes VolumeAttachment is gone and Longhorn shows `detached` (5–10 s here)
3. sets the engine on the detached volume: `kubectl patch volumes.longhorn.io <pv> --type merge -p '{"spec":{"image":"<target>"}}'`
4. resumes reconciliation
5. waits for the **new** pod's `postgres` container to be ready, then for the cluster to report healthy
6. verifies the volume is attached/healthy on the target engine, has exactly one `csi-…`
   ticket, is `streaming` from the primary, and has no `input/output error` in its log

A run takes about 1–2 minutes. Use a Bash timeout of at least 10 minutes.

Don't hand-roll the readiness wait. The cluster's `readyInstances` stays stale for a few
seconds after the delete. barman-cloud is an init sidecar, so it's missing from
`containerStatuses`. The script waits on the new pod's UID plus the `postgres` container's
ready flag, then on cluster health.

### 3. Switch over

Once every replica is done, promote one of the upgraded replicas:

```bash
kubectl cnpg promote postgres <upgraded replica> -n databases
```

Poll until `currentPrimary` is the new one and the phase is `Cluster in healthy state`
(about 30 s). Then confirm both standbys are `streaming` from it. This is the only moment
apps see postgres blip. Mention which instance became primary in the report.

If the owner hasn't said which replica to promote, prefer the one on archer. It's the
worker, which keeps the primary off the memory-tight control-plane nodes. Any upgraded
replica works if they'd rather another.

### 4. Cycle the old primary

It's a replica now, so run `cycle-instance.sh` on it like the others.

### 5. Remove the old engine image

Re-run the pre-check; every volume should be on the target. Then check the old image's
refcount and remove it:

```bash
kubectl -n longhorn-system get engineimages.longhorn.io
kubectl -n longhorn-system delete engineimages.longhorn.io <old ei-…>
```

Only delete when **REFCOUNT is 0** and it isn't the default image. Longhorn's webhook
refuses otherwise, but check anyway. Its engine-image DaemonSet pods go away within a minute.

### 6. Report

Keep it short:
- per instance: node, engine, ticket, lag
- which instance is primary now
- that the old engine image is gone
- how many engines remain in the old instance managers (they clean themselves up as those
  volumes detach and re-attach; nothing to do)

Update the `longhorn-upgrade-cnpg-procedure` memory only if something new was learned.

## If a run stops half-way

The script prints where it stopped. If it paused reconciliation, it ends with a
`STILL PAUSED` banner and the command to resume.

| Stopped at | State | Safe way out (propose it, then wait for a yes) |
|---|---|---|
| detach timeout | pod gone, volume still attached | look for a stray ticket: `kubectl -n longhorn-system get volumeattachments.longhorn.io <pv> -o yaml`. Resuming reconciliation recreates the pod on the still-attached volume, which is safe |
| engine timeout | volume detached, engine not switched | check the volume's conditions and the longhorn-manager log on that node. Resuming brings the pod back on whatever engine the volume has |
| pod or cluster not ready | reconciliation already resumed | `kubectl -n databases logs <instance> -c postgres`. `input/output error` means a stale mount: delete the pod once more (the volume stays attached) |
| verification failed | everything resumed | read which check failed. A `longhorn-ui` ticket or a missing `csi-…` one is fixed by one more cycle of that instance |

Never leave the cluster paused at the end of a turn without telling the owner in the first
line of the reply.
