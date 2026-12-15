#!/bin/bash
# =============================================================================
# precheck.sh — read-only state check before moving the CNPG postgres volumes
# to a new Longhorn engine image. Changes nothing.
#
# Prints the target engine image, the instance managers, every postgres
# instance with its volume, and the order to cycle them in. Exits non-zero
# when something blocks the upgrade.
#
# Usage: bash .claude/skills/longhorn-postgres-engine-upgrade/scripts/precheck.sh
# =============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
. "${SCRIPT_DIR}/lib.sh"

# Every blocking problem is collected here and printed at the end.
BLOCKERS=""

add_blocker()
{
  BLOCKERS="${BLOCKERS}  - ${1}
"
}

# -----------------------------------------------------------------------------
# Target engine image
# -----------------------------------------------------------------------------
TARGET=$(target_engine_image)
if [ -z "${TARGET}" ]
then
  die "could not read Longhorn's default-engine-image setting"
fi

echo "== Target engine image (Longhorn default): ${TARGET}"
echo
kubectl -n "${LONGHORN_NAMESPACE}" get engineimages.longhorn.io

# The target image must be deployed on every node before a volume can use it.
TARGET_STATE=$(kubectl -n "${LONGHORN_NAMESPACE}" get engineimages.longhorn.io \
  -o jsonpath="{range .items[?(@.spec.image=='${TARGET}')]}{.status.state}{end}")
if [ "${TARGET_STATE}" != "deployed" ]
then
  add_blocker "engine image ${TARGET} is '${TARGET_STATE:-missing}', not deployed"
fi

# -----------------------------------------------------------------------------
# Instance managers: the new one must be running on every node.
# A new instance manager needs its full CPU request free next to the old one;
# archer (the only worker) has run out before and kubelet rejected it OutOfcpu.
# -----------------------------------------------------------------------------
echo
echo "== Instance managers"
kubectl -n "${LONGHORN_NAMESPACE}" get instancemanagers.longhorn.io -o json | jq -r '
  .items[]
  | "\(.spec.nodeID)\t\(.spec.image | split(":")[1])\t\(.status.currentState)\tengines=\((.status.instanceEngines // {}) | length)\treplicas=\((.status.instanceReplicas // {}) | length)"' \
  | sort

NOT_RUNNING=$(kubectl -n "${LONGHORN_NAMESPACE}" get instancemanagers.longhorn.io -o json \
  | jq -r '.items[] | select(.status.currentState != "running") | .metadata.name')
for IM_NAME in ${NOT_RUNNING}
do
  add_blocker "instance manager ${IM_NAME} is not running; check: kubectl -n ${LONGHORN_NAMESPACE} get events --field-selector involvedObject.name=${IM_NAME}"
done

# -----------------------------------------------------------------------------
# Other Longhorn volumes, for context: the owner upgrades those live in the UI.
# -----------------------------------------------------------------------------
echo
echo "== All Longhorn volumes by engine image"
kubectl -n "${LONGHORN_NAMESPACE}" get volumes.longhorn.io \
  -o jsonpath='{range .items[*]}{.status.currentImage}{"\n"}{end}' | sort | uniq -c

# -----------------------------------------------------------------------------
# CNPG cluster
# -----------------------------------------------------------------------------
PRIMARY=$(cluster_field '{.status.currentPrimary}')
READY=$(cluster_field '{.status.readyInstances}')
WANTED=$(cluster_field '{.spec.instances}')
PHASE=$(cluster_field '{.status.phase}')
PAUSED=$(cluster_field "{.metadata.annotations.cnpg\.io/reconciliationLoop}")
FENCED=$(cluster_field "{.metadata.annotations.cnpg\.io/fencedInstances}")

echo
echo "== CNPG ${CNPG_NAMESPACE}/${CNPG_CLUSTER}: primary=${PRIMARY} ready=${READY}/${WANTED} phase='${PHASE}'"

if [ "${PHASE}" != "${HEALTHY_PHASE}" ] || [ "${READY}" != "${WANTED}" ]
then
  add_blocker "CNPG cluster is not healthy (${READY}/${WANTED}, '${PHASE}')"
fi
if [ -n "${PAUSED}" ]
then
  add_blocker "reconciliation is already paused (${PAUSE_ANNOTATION}=${PAUSED}), probably a previous run that stopped half-way"
fi
if [ -n "${FENCED}" ] && [ "${FENCED}" != "[]" ]
then
  add_blocker "instances are fenced: ${FENCED}"
fi

# -----------------------------------------------------------------------------
# Every instance and its volume
# -----------------------------------------------------------------------------
echo
printf "%-12s %-8s %-8s %-9s %-9s %-14s %s\n" INSTANCE ROLE NODE STATE ROBUST ENGINE TICKETS

REPLICAS_TODO=""
PRIMARY_TODO=""
UPGRADED_REPLICAS=""

for INSTANCE in $(cluster_field '{.status.instanceNames[*]}')
do
  PV=$(pv_of "${INSTANCE}")
  NODE=$(volume_field "${PV}" '{.status.currentNodeID}')
  STATE=$(volume_field "${PV}" '{.status.state}')
  ROBUST=$(volume_field "${PV}" '{.status.robustness}')
  CURRENT=$(volume_field "${PV}" '{.status.currentImage}')
  TICKETS=$(tickets_of "${PV}")

  # The role decides the order: replicas first, the primary only after a switchover.
  if [ "${INSTANCE}" = "${PRIMARY}" ]
  then
    ROLE="primary"
  else
    ROLE="replica"
  fi

  printf "%-12s %-8s %-8s %-9s %-9s %-14s %s\n" \
    "${INSTANCE}" "${ROLE}" "${NODE}" "${STATE}" "${ROBUST}" "${CURRENT##*:}" "${TICKETS}"

  if [ "${STATE}" != "attached" ] || [ "${ROBUST}" != "healthy" ]
  then
    add_blocker "${INSTANCE} volume ${PV} is ${STATE}/${ROBUST}"
  fi
  if [ "$(tickets_ok "${TICKETS}")" != "yes" ]
  then
    add_blocker "${INSTANCE} volume ${PV} tickets are '${TICKETS}', expected exactly one csi-… ticket"
  fi

  # Sort the instance into the work list.
  if [ "${CURRENT}" = "${TARGET}" ]
  then
    if [ "${ROLE}" = "replica" ]
    then
      UPGRADED_REPLICAS="${UPGRADED_REPLICAS} ${INSTANCE}(${NODE})"
    fi
  elif [ "${ROLE}" = "primary" ]
  then
    PRIMARY_TODO="${INSTANCE}"
  else
    REPLICAS_TODO="${REPLICAS_TODO} ${INSTANCE}"
  fi
done

# -----------------------------------------------------------------------------
# Plan
# -----------------------------------------------------------------------------
echo
echo "== Plan"
if [ -z "${REPLICAS_TODO}" ] && [ -z "${PRIMARY_TODO}" ]
then
  echo "  nothing to do: every postgres volume is on ${TARGET}"
else
  STEP=1
  for INSTANCE in ${REPLICAS_TODO}
  do
    echo "  ${STEP}. cycle-instance.sh ${INSTANCE}"
    STEP=$(( STEP + 1 ))
  done
  if [ -n "${PRIMARY_TODO}" ]
  then
    echo "  ${STEP}. switch over: promote an upgraded replica (after the steps above:${REPLICAS_TODO}${UPGRADED_REPLICAS})"
    STEP=$(( STEP + 1 ))
    echo "  ${STEP}. cycle-instance.sh ${PRIMARY_TODO}"
  fi
fi

# -----------------------------------------------------------------------------
# Verdict
# -----------------------------------------------------------------------------
echo
if [ -n "${BLOCKERS}" ]
then
  echo "== BLOCKED"
  printf "%s" "${BLOCKERS}"
  exit 1
fi
echo "== OK to proceed"
