#!/bin/bash
# =============================================================================
# lib.sh — shared settings and helpers for the engine-upgrade scripts
# (source it, don't run it).
#
# Everything cluster-specific is an overridable default below. The scripts
# must work on macOS bash 3.2 and Linux, so no bash-4 features.
# =============================================================================

# Where the CNPG cluster and Longhorn live.
CNPG_NAMESPACE="${CNPG_NAMESPACE:-databases}"
CNPG_CLUSTER="${CNPG_CLUSTER:-postgres}"
LONGHORN_NAMESPACE="${LONGHORN_NAMESPACE:-longhorn-system}"

# The CNPG annotation that stops the operator from recreating deleted pods.
PAUSE_ANNOTATION="cnpg.io/reconciliationLoop"

# The phase CNPG reports when every instance is up and replicating.
HEALTHY_PHASE="Cluster in healthy state"

# Print a line prefixed with the local time.
log()
{
  echo "$(date +%T) $*"
}

# Stop the script with a reason.
die()
{
  echo "STOP: $*" >&2
  exit 1
}

# Read one jsonpath expression from the CNPG Cluster.
cluster_field()
{
  kubectl -n "${CNPG_NAMESPACE}" get clusters.postgresql.cnpg.io "${CNPG_CLUSTER}" -o jsonpath="${1}"
}

# The engine image every volume should end up on: Longhorn's default.
target_engine_image()
{
  kubectl -n "${LONGHORN_NAMESPACE}" get settings.longhorn.io default-engine-image -o jsonpath='{.value}'
}

# The Longhorn volume (PV name) behind a CNPG instance; the PVC has the instance's name.
pv_of()
{
  kubectl -n "${CNPG_NAMESPACE}" get pvc "${1}" -o jsonpath='{.spec.volumeName}'
}

# Read one jsonpath expression from a Longhorn volume.
volume_field()
{
  kubectl -n "${LONGHORN_NAMESPACE}" get volumes.longhorn.io "${1}" -o jsonpath="${2}"
}

# The Longhorn attachment ticket ids of a volume, space separated.
tickets_of()
{
  kubectl -n "${LONGHORN_NAMESPACE}" get volumeattachments.longhorn.io "${1}" \
    -o jsonpath='{range .spec.attachmentTickets.*}{.id}{" "}{end}'
}

# The Kubernetes VolumeAttachment name for a PV, empty when there is none.
k8s_va_of()
{
  kubectl get volumeattachments.storage.k8s.io \
    -o jsonpath="{range .items[?(@.spec.source.persistentVolumeName=='${1}')]}{.metadata.name}{end}"
}

# "yes" when the tickets are exactly one csi-… ticket, the only healthy shape.
# A longhorn-ui ticket means someone attached from the Longhorn UI; see SKILL.md.
tickets_ok()
{
  local TICKETS="${1}"
  local COUNT=0
  local CSI=0
  local TICKET

  for TICKET in ${TICKETS}
  do
    COUNT=$(( COUNT + 1 ))
    case "${TICKET}" in
      csi-*) CSI=$(( CSI + 1 )) ;;
    esac
  done

  if [ "${COUNT}" -eq 1 ] && [ "${CSI}" -eq 1 ]
  then
    echo "yes"
  else
    echo "no"
  fi
}

# Turn CNPG reconciliation off ("on" = paused) or back on ("off").
# kubectl prints several CNPG deprecation warnings on every write; hide those
# but keep real errors and the exit code.
set_pause()
{
  local OUTPUT
  local STATUS

  if [ "${1}" = "on" ]
  then
    OUTPUT=$(kubectl annotate clusters.postgresql.cnpg.io "${CNPG_CLUSTER}" -n "${CNPG_NAMESPACE}" \
      "${PAUSE_ANNOTATION}=disabled" --overwrite 2>&1)
  else
    OUTPUT=$(kubectl annotate clusters.postgresql.cnpg.io "${CNPG_CLUSTER}" -n "${CNPG_NAMESPACE}" \
      "${PAUSE_ANNOTATION}-" 2>&1)
  fi
  STATUS=$?

  echo "${OUTPUT}" | grep -v '^Warning'
  return "${STATUS}"
}

# Replication state of every standby, as seen from the primary:
# "<instance>|<state>|<replay lag in bytes>" per line.
replication_rows()
{
  local PRIMARY
  PRIMARY=$(cluster_field '{.status.currentPrimary}')

  kubectl -n "${CNPG_NAMESPACE}" exec "${PRIMARY}" -c postgres -- psql -U postgres -Atc \
    "select application_name, state, pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) from pg_stat_replication"
}
