#!/bin/bash
# =============================================================================
# cycle-instance.sh — move ONE CNPG replica's Longhorn volume to the default
# engine image, offline, then bring the replica back and verify it.
#
#   1. pause CNPG reconciliation, so the operator doesn't recreate the pod
#   2. delete the pod
#   3. wait until Kubernetes AND Longhorn both show the volume detached
#   4. set the new engine image on the detached volume
#   5. resume reconciliation; CNPG recreates the pod and CSI attaches the volume
#   6. verify: pod ready, cluster healthy, exactly one csi-… ticket, streaming
#
# Refuses to touch the primary. On any failure it stops and says whether
# reconciliation is still paused.
#
# Usage: bash .claude/skills/longhorn-postgres-engine-upgrade/scripts/cycle-instance.sh <instance>
# =============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "${SCRIPT_DIR}/lib.sh"

INSTANCE="${1}"
if [ -z "${INSTANCE}" ]
then
  die "usage: cycle-instance.sh <instance>, e.g. postgres-2"
fi

# Set once reconciliation is paused; the exit trap shouts if we stop while paused.
PAUSED_BY_US=0

on_exit()
{
  if [ "${PAUSED_BY_US}" -eq 1 ]
  then
    echo >&2
    echo "!! CNPG reconciliation is STILL PAUSED, so automatic failover is off." >&2
    echo "!! Resume it once the volume state is understood:" >&2
    echo "!!   kubectl annotate clusters.postgresql.cnpg.io ${CNPG_CLUSTER} -n ${CNPG_NAMESPACE} ${PAUSE_ANNOTATION}-" >&2
  fi
}
trap on_exit EXIT

# Wait for a condition: wait_for <timeout seconds> <description> <function>.
# The function prints a status line and returns 0 once the condition holds.
wait_for()
{
  local TIMEOUT="${1}"
  local WHAT="${2}"
  local CHECK="${3}"
  local WAITED=0

  while [ "${WAITED}" -lt "${TIMEOUT}" ]
  do
    if "${CHECK}"
    then
      return 0
    fi
    sleep 5
    WAITED=$(( WAITED + 5 ))
  done

  die "timed out after ${TIMEOUT}s waiting for: ${WHAT}"
}

# -----------------------------------------------------------------------------
# Guards: everything must look exactly as expected before changing anything.
# -----------------------------------------------------------------------------
TARGET=$(target_engine_image)
PRIMARY=$(cluster_field '{.status.currentPrimary}')
WANTED=$(cluster_field '{.spec.instances}')
READY=$(cluster_field '{.status.readyInstances}')
PHASE=$(cluster_field '{.status.phase}')
ALREADY_PAUSED=$(cluster_field "{.metadata.annotations.cnpg\.io/reconciliationLoop}")
PV=$(pv_of "${INSTANCE}")

if [ -z "${PV}" ]
then
  die "no PVC named ${INSTANCE} in ${CNPG_NAMESPACE}"
fi
if [ -z "${TARGET}" ]
then
  die "could not read Longhorn's default-engine-image setting"
fi

# Never cycle the primary: with reconciliation paused nothing would fail over.
if [ "${INSTANCE}" = "${PRIMARY}" ]
then
  die "${INSTANCE} is the primary; switch over first (kubectl cnpg promote ${CNPG_CLUSTER} <upgraded replica> -n ${CNPG_NAMESPACE})"
fi
if [ "${PHASE}" != "${HEALTHY_PHASE}" ] || [ "${READY}" != "${WANTED}" ]
then
  die "cluster is not healthy (${READY}/${WANTED}, '${PHASE}')"
fi
if [ -n "${ALREADY_PAUSED}" ]
then
  die "reconciliation is already paused; a previous run stopped half-way, inspect it first"
fi

CURRENT=$(volume_field "${PV}" '{.status.currentImage}')
if [ "${CURRENT}" = "${TARGET}" ]
then
  log "${INSTANCE} (${PV}) is already on ${TARGET}, nothing to do"
  exit 0
fi

TICKETS=$(tickets_of "${PV}")
if [ "$(tickets_ok "${TICKETS}")" != "yes" ]
then
  die "${PV} tickets are '${TICKETS}', expected exactly one csi-… ticket"
fi

TARGET_STATE=$(kubectl -n "${LONGHORN_NAMESPACE}" get engineimages.longhorn.io \
  -o jsonpath="{range .items[?(@.spec.image=='${TARGET}')]}{.status.state}{end}")
if [ "${TARGET_STATE}" != "deployed" ]
then
  die "engine image ${TARGET} is '${TARGET_STATE:-missing}', not deployed"
fi

NODE=$(volume_field "${PV}" '{.status.currentNodeID}')
OLD_POD_UID=$(kubectl -n "${CNPG_NAMESPACE}" get pod "${INSTANCE}" -o jsonpath='{.metadata.uid}')
START_TIME=$(date -u +%Y-%m-%dT%H:%M:%SZ)

log "cycling ${INSTANCE} on ${NODE}: ${PV} ${CURRENT##*:} -> ${TARGET##*:} (primary is ${PRIMARY})"

# -----------------------------------------------------------------------------
# 1–2. Pause reconciliation and delete the pod.
# -----------------------------------------------------------------------------
if ! set_pause on
then
  die "could not pause reconciliation"
fi
PAUSED_BY_US=1

kubectl -n "${CNPG_NAMESPACE}" delete pod "${INSTANCE}" --wait=true

# -----------------------------------------------------------------------------
# 3. Wait for a clean detach. Kubernetes must let go first (kubelet unmounted),
#    then Longhorn detaches by itself. Never force-detach.
# -----------------------------------------------------------------------------
volume_detached()
{
  local VA
  local STATE
  VA=$(k8s_va_of "${PV}")
  STATE=$(volume_field "${PV}" '{.status.state}')
  log "k8s VolumeAttachment=${VA:-none} longhorn=${STATE}"
  [ -z "${VA}" ] && [ "${STATE}" = "detached" ]
}
wait_for 300 "${PV} to detach" volume_detached

# -----------------------------------------------------------------------------
# 4. Set the new engine image on the detached volume.
# -----------------------------------------------------------------------------
kubectl -n "${LONGHORN_NAMESPACE}" patch volumes.longhorn.io "${PV}" --type merge \
  -p "{\"spec\":{\"image\":\"${TARGET}\"}}"

engine_upgraded()
{
  local NOW
  NOW=$(volume_field "${PV}" '{.status.currentImage}')
  log "engine=${NOW##*:}"
  [ "${NOW}" = "${TARGET}" ]
}
wait_for 120 "${PV} engine to become ${TARGET}" engine_upgraded

# -----------------------------------------------------------------------------
# 5. Resume reconciliation; CNPG recreates the pod, CSI attaches the volume.
# -----------------------------------------------------------------------------
if ! set_pause off
then
  die "could not resume reconciliation"
fi
PAUSED_BY_US=0

# Wait on the NEW pod's postgres container. The cluster's readyInstances lags
# a few seconds behind the pod delete, so it can't be trusted on its own, and
# barman-cloud is an init sidecar that is not listed in containerStatuses.
new_pod_ready()
{
  local UID_NOW
  local READY_NOW
  UID_NOW=$(kubectl -n "${CNPG_NAMESPACE}" get pod "${INSTANCE}" -o jsonpath='{.metadata.uid}' 2>/dev/null)
  READY_NOW=$(kubectl -n "${CNPG_NAMESPACE}" get pod "${INSTANCE}" \
    -o jsonpath='{.status.containerStatuses[?(@.name=="postgres")].ready}' 2>/dev/null)
  log "pod=${UID_NOW:-none} node=$(kubectl -n "${CNPG_NAMESPACE}" get pod "${INSTANCE}" -o jsonpath='{.spec.nodeName}' 2>/dev/null) postgres ready=${READY_NOW:-no}"
  [ -n "${UID_NOW}" ] && [ "${UID_NOW}" != "${OLD_POD_UID}" ] && [ "${READY_NOW}" = "true" ]
}
wait_for 600 "the new ${INSTANCE} pod to become ready" new_pod_ready

cluster_healthy()
{
  local READY_NOW
  local PHASE_NOW
  READY_NOW=$(cluster_field '{.status.readyInstances}')
  PHASE_NOW=$(cluster_field '{.status.phase}')
  log "cluster ready=${READY_NOW}/${WANTED} phase='${PHASE_NOW}'"
  [ "${READY_NOW}" = "${WANTED}" ] && [ "${PHASE_NOW}" = "${HEALTHY_PHASE}" ]
}
wait_for 300 "the cluster to report healthy" cluster_healthy

# -----------------------------------------------------------------------------
# 6. Verify the end state.
# -----------------------------------------------------------------------------
echo
FAILED=0

STATE=$(volume_field "${PV}" '{.status.state}')
ROBUST=$(volume_field "${PV}" '{.status.robustness}')
NOW_NODE=$(volume_field "${PV}" '{.status.currentNodeID}')
NOW_IMAGE=$(volume_field "${PV}" '{.status.currentImage}')
log "volume: ${STATE}/${ROBUST} on ${NOW_NODE}, engine ${NOW_IMAGE##*:}"
if [ "${STATE}" != "attached" ] || [ "${ROBUST}" != "healthy" ] || [ "${NOW_IMAGE}" != "${TARGET}" ]
then
  FAILED=1
fi

# Exactly one csi-… ticket means Kubernetes attached it the normal way.
TICKETS=$(tickets_of "${PV}")
log "tickets: ${TICKETS}"
if [ "$(tickets_ok "${TICKETS}")" != "yes" ]
then
  FAILED=1
fi

# The instance must be streaming from the primary.
ROW=$(replication_rows | grep "^${INSTANCE}|")
log "replication: ${ROW:-not listed}"
case "${ROW}" in
  "${INSTANCE}|streaming|"*) ;;
  *) FAILED=1 ;;
esac

# I/O errors on pgdata are the fingerprint of a disk pulled from under a mount.
IO_ERRORS=$(kubectl -n "${CNPG_NAMESPACE}" logs "${INSTANCE}" -c postgres --since-time="${START_TIME}" 2>/dev/null \
  | grep -c 'input/output error')
log "input/output errors since start: ${IO_ERRORS}"
if [ "${IO_ERRORS}" != "0" ]
then
  FAILED=1
fi

echo
if [ "${FAILED}" -ne 0 ]
then
  die "${INSTANCE} came back but verification failed (see above)"
fi
log "DONE: ${INSTANCE} is on ${TARGET##*:} and healthy"
