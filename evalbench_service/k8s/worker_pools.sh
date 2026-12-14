#!/bin/bash
# Manages dedicated GKE worker node pools, dispatcher RBAC, and the isolated
# case ServiceAccount for containerized eval cases.
#
# Usage:
#   PROJECT=<gcp-project> CLUSTER=<gke-cluster> LOCATION=<zone-or-region> \
#     CASE_GSA=<case-gsa>@<gcp-project>.iam.gserviceaccount.com \
#     ./evalbench_service/k8s/worker_pools.sh create
#
#   # Apply RBAC + case KSA in another namespace without touching node pools:
#   NAMESPACE=evalbench-test-namespace KSA=evalbench-test-ksa \
#     PROJECT=<gcp-project> \
#     CASE_GSA=<case-gsa>@<gcp-project>.iam.gserviceaccount.com \
#     ./evalbench_service/k8s/worker_pools.sh rbac
#
#   PROJECT=<gcp-project> CLUSTER=<gke-cluster> LOCATION=<zone-or-region> \
#     ./evalbench_service/k8s/worker_pools.sh {delete|list}
#
# LOCATION accepts either a zone (e.g. us-central1-c) or a region (e.g.
# us-central1). ZONE=... is accepted as a fallback alias for LOCATION.
# Pass KUBE_CONTEXT=... to target a specific kubeconfig context; otherwise
# mutating/listing commands abort if the active gke_* context disagrees with
# PROJECT/LOCATION/CLUSTER.
# Set DRY_RUN=1 to print commands without calling gcloud or kubectl.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PROJECT="${PROJECT:-}"
CLUSTER="${CLUSTER:-}"
LOCATION="${LOCATION:-${ZONE:-}}"
KUBE_CONTEXT="${KUBE_CONTEXT:-}"

# Namespace and service accounts. In a secondary namespace (e.g. test), keep
# CASE_KSA as `evalbench-case-ksa`: it is namespace-scoped and matches
# `DEFAULT_SERVICE_ACCOUNT`, which remote run configs cannot override.
NAMESPACE="${NAMESPACE:-evalbench-namespace}"
KSA="${KSA:-evalbench-ksa}"
CASE_KSA="${CASE_KSA:-evalbench-case-ksa}"

# Workload Identity GCP service account for case pods (recommended: dedicated
# least-privilege GSA with no cluster-admin or container.* permissions).
CASE_GSA="${CASE_GSA:-}"
CASE_GSA_PROJECT="${CASE_GSA_PROJECT:-}"

# Optional GCP service account for GKE worker node VMs (image pulls / node
# telemetry). Separate from CASE_GSA; omit to use the cluster default.
NODE_SERVICE_ACCOUNT="${NODE_SERVICE_ACCOUNT:-}"

# Pool naming: <POOL_PREFIX>-1 .. -<POOL_COUNT>. Keep in sync with
# `EVALBENCH_WORKER_POOLS` on the eval server Deployment.
POOL_PREFIX="${POOL_PREFIX:-evalbench-worker-pool}"
POOL_COUNT="${POOL_COUNT:-2}"

MACHINE_TYPE="${MACHINE_TYPE:-e2-standard-8}"
DISK_SIZE="${DISK_SIZE:-200}"
DISK_TYPE="${DISK_TYPE:-pd-balanced}"

# Track explicit overrides before applying defaults.
NUM_NODES_EXPLICIT="${NUM_NODES:+1}"
TOTAL_MIN_NODES_EXPLICIT="${TOTAL_MIN_NODES:+1}"
TOTAL_MAX_NODES_EXPLICIT="${TOTAL_MAX_NODES:+1}"
LOCATION_POLICY_EXPLICIT="${LOCATION_POLICY:+1}"

# Autoscaling bounds. MIN_NODES=0 keeps idle pools at zero node cost.
MIN_NODES="${MIN_NODES:-0}"
MAX_NODES="${MAX_NODES:-10}"
NUM_NODES="${NUM_NODES:-}"

# Optional comma-separated zones (e.g. us-central1-a,us-central1-b,us-central1-f).
# Regional clusters and multi-zone NODE_LOCATIONS automatically use pool-wide
# bounds (--total-min-nodes / --total-max-nodes) and --location-policy so
# capacity does not multiply by zone count.
NODE_LOCATIONS="${NODE_LOCATIONS:-}"
LOCATION_POLICY="${LOCATION_POLICY:-ANY}"
TOTAL_MIN_NODES="${TOTAL_MIN_NODES:-${MIN_NODES}}"
TOTAL_MAX_NODES="${TOTAL_MAX_NODES:-${MAX_NODES}}"

# Must match DEFAULT_TAINT_KEY / DEFAULT_TAINT_VALUE in container/config.py.
TAINT_KEY="${TAINT_KEY:-evalbench.io/dedicated}"
TAINT_VALUE="${TAINT_VALUE:-eval-worker}"

DRY_RUN="${DRY_RUN:-0}"
EXISTING_POOLS=""
NODE_LOCATION_COUNT=0
IS_MULTI_ZONE=0
USE_TOTAL_BOUNDS=0

die() {
  echo "Error: $*" >&2
  exit 1
}

require_var() {
  local name="$1"
  [[ -n "${!name}" ]] || die "${name} is required (pass ${name}=... in the environment)."
}

validate_token() {
  local name="$1" val="$2"
  [[ -n "${val}" && ! "${val}" =~ [[:space:]] && "${val}" != -* ]] \
    || die "${name} must be non-empty without whitespace or leading '-', got '${val}'."
}

validate_pos_int() {
  local name="$1" val="$2"
  [[ "${val}" =~ ^[1-9][0-9]*$ ]] || die "${name} must be a positive integer, got '${val}'."
}

validate_nonneg_int() {
  local name="$1" val="$2"
  [[ "${val}" =~ ^(0|[1-9][0-9]*)$ ]] || die "${name} must be a non-negative integer, got '${val}'."
}

validate_dns_label() {
  local name="$1" val="$2"
  [[ "${#val}" -le 63 && "${val}" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] \
    || die "${name} must be a valid DNS-1123 label (lowercase alphanumeric and '-'), got '${val}'."
}

validate_email() {
  local name="$1" val="$2"
  [[ "${val}" =~ ^[^[:space:]@-][^[:space:]@]*@[^[:space:]@]+\.[^[:space:]@]+$ ]] \
    || die "${name} must be a GCP service account email (e.g. <name>@<gcp-project>.iam.gserviceaccount.com), got '${val}'."
}

validate_pool_prefix() {
  local val="$1"
  [[ "${#val}" -le 38 && "${val}" =~ ^[a-z]([a-z0-9-]*[a-z0-9])?$ ]] \
    || die "POOL_PREFIX must start with a lowercase letter and use only lowercase alphanumeric characters and '-', got '${val}'."
}

validate_taint_part() {
  local name="$1" val="$2"
  validate_token "${name}" "${val}"
  [[ ! "${val}" =~ [,=:] ]] \
    || die "${name} must not contain ',', '=', or ':', got '${val}'."
}

is_regional_location() {
  # GCP zones end with -<single-letter> (e.g. us-central1-c); regions do not.
  [[ ! "$1" =~ -[a-z]$ ]]
}

validate_node_locations() {
  local raw="$1"
  [[ ! "${raw}" =~ [[:space:]] ]] \
    || die "NODE_LOCATIONS must not contain whitespace, got '${raw}'."
  local IFS=','
  local -a zones
  read -ra zones <<<"${raw}"
  # Trailing comma creates an empty segment that read -a drops; reject it.
  [[ "${raw}" != *, ]] || die "NODE_LOCATIONS must not have an empty zone entry, got '${raw}'."
  (( ${#zones[@]} > 0 )) || die "NODE_LOCATIONS must list at least one zone."
  local z
  for z in "${zones[@]}"; do
    validate_dns_label "NODE_LOCATIONS entry" "${z}"
  done
  NODE_LOCATION_COUNT="${#zones[@]}"
}

validate_common() {
  [[ "${DRY_RUN}" == "0" || "${DRY_RUN}" == "1" ]] \
    || die "DRY_RUN must be 0 or 1, got '${DRY_RUN}'."
  validate_dns_label NAMESPACE "${NAMESPACE}"
  validate_dns_label KSA "${KSA}"
  validate_dns_label CASE_KSA "${CASE_KSA}"
  [[ "${KSA}" != "${CASE_KSA}" ]] \
    || die "KSA and CASE_KSA must be distinct (got '${KSA}')."
  if [[ -n "${KUBE_CONTEXT}" ]]; then
    validate_token KUBE_CONTEXT "${KUBE_CONTEXT}"
  fi
  if [[ -n "${CASE_GSA}" ]]; then
    validate_email CASE_GSA "${CASE_GSA}"
    require_var PROJECT
    validate_token PROJECT "${PROJECT}"
  fi
  if [[ -n "${CASE_GSA_PROJECT}" ]]; then
    validate_token CASE_GSA_PROJECT "${CASE_GSA_PROJECT}"
  fi
}

validate_cluster_vars() {
  require_var PROJECT
  require_var CLUSTER
  [[ -n "${LOCATION}" ]] \
    || die "LOCATION (or ZONE) is required (pass LOCATION=... or ZONE=... in the environment)."
  validate_token PROJECT "${PROJECT}"
  validate_token CLUSTER "${CLUSTER}"
  validate_token LOCATION "${LOCATION}"
}

validate_pool_naming() {
  validate_pos_int POOL_COUNT "${POOL_COUNT}"
  validate_pool_prefix "${POOL_PREFIX}"
  local max_pool_name="${POOL_PREFIX}-${POOL_COUNT}"
  (( ${#max_pool_name} <= 40 )) \
    || die "Pool name '${max_pool_name}' exceeds GKE's 40-character node-pool name limit."
}

validate_pool_inputs() {
  validate_cluster_vars
  validate_pool_naming
  validate_token MACHINE_TYPE "${MACHINE_TYPE}"
  validate_token DISK_TYPE "${DISK_TYPE}"
  validate_taint_part TAINT_KEY "${TAINT_KEY}"
  validate_taint_part TAINT_VALUE "${TAINT_VALUE}"
  validate_pos_int DISK_SIZE "${DISK_SIZE}"
  validate_nonneg_int MIN_NODES "${MIN_NODES}"
  validate_pos_int MAX_NODES "${MAX_NODES}"
  validate_nonneg_int TOTAL_MIN_NODES "${TOTAL_MIN_NODES}"
  validate_pos_int TOTAL_MAX_NODES "${TOTAL_MAX_NODES}"
  [[ "${LOCATION_POLICY}" == "ANY" || "${LOCATION_POLICY}" == "BALANCED" ]] \
    || die "LOCATION_POLICY must be ANY or BALANCED, got '${LOCATION_POLICY}'."
  NODE_LOCATION_COUNT=0
  if [[ -n "${NODE_LOCATIONS}" ]]; then
    validate_node_locations "${NODE_LOCATIONS}"
  fi

  if (( NODE_LOCATION_COUNT > 1 )) \
    || { [[ -z "${NODE_LOCATIONS}" ]] && is_regional_location "${LOCATION}"; }; then
    IS_MULTI_ZONE=1
  else
    IS_MULTI_ZONE=0
  fi
  if (( IS_MULTI_ZONE == 1 )) \
    || [[ -n "${NODE_LOCATIONS}" ]] \
    || [[ -n "${TOTAL_MIN_NODES_EXPLICIT}" ]] \
    || [[ -n "${TOTAL_MAX_NODES_EXPLICIT}" ]]; then
    USE_TOTAL_BOUNDS=1
  else
    USE_TOTAL_BOUNDS=0
  fi

  if [[ -n "${LOCATION_POLICY_EXPLICIT}" ]] && (( IS_MULTI_ZONE == 0 )); then
    die "LOCATION_POLICY requires a regional cluster or multiple NODE_LOCATIONS."
  fi

  if (( USE_TOTAL_BOUNDS == 1 )); then
    (( TOTAL_MIN_NODES <= TOTAL_MAX_NODES )) \
      || die "TOTAL_MIN_NODES (${TOTAL_MIN_NODES}) cannot exceed TOTAL_MAX_NODES (${TOTAL_MAX_NODES})."
    if [[ -z "${NUM_NODES_EXPLICIT}" ]]; then
      if (( IS_MULTI_ZONE == 0 )); then
        NUM_NODES="${TOTAL_MIN_NODES}"
      else
        NUM_NODES=0
      fi
    fi
    validate_nonneg_int NUM_NODES "${NUM_NODES}"
    if (( IS_MULTI_ZONE == 0 )); then
      (( NUM_NODES >= TOTAL_MIN_NODES && NUM_NODES <= TOTAL_MAX_NODES )) \
        || die "NUM_NODES (${NUM_NODES}) must be between TOTAL_MIN_NODES (${TOTAL_MIN_NODES}) and TOTAL_MAX_NODES (${TOTAL_MAX_NODES})."
    elif (( NODE_LOCATION_COUNT > 0 )); then
      local initial_total=$(( NUM_NODES * NODE_LOCATION_COUNT ))
      (( initial_total <= TOTAL_MAX_NODES )) \
        || die "NUM_NODES (${NUM_NODES}) across ${NODE_LOCATION_COUNT} zones (${initial_total} nodes) cannot exceed TOTAL_MAX_NODES (${TOTAL_MAX_NODES})."
    else
      (( NUM_NODES <= TOTAL_MAX_NODES )) \
        || die "NUM_NODES (${NUM_NODES}) cannot exceed TOTAL_MAX_NODES (${TOTAL_MAX_NODES})."
    fi
  else
    (( MIN_NODES <= MAX_NODES )) \
      || die "MIN_NODES (${MIN_NODES}) cannot exceed MAX_NODES (${MAX_NODES})."
    if [[ -z "${NUM_NODES_EXPLICIT}" ]]; then
      NUM_NODES="${MIN_NODES}"
    fi
    validate_nonneg_int NUM_NODES "${NUM_NODES}"
    (( NUM_NODES >= MIN_NODES && NUM_NODES <= MAX_NODES )) \
      || die "NUM_NODES (${NUM_NODES}) must be between MIN_NODES (${MIN_NODES}) and MAX_NODES (${MAX_NODES})."
  fi

  if [[ -n "${NODE_SERVICE_ACCOUNT}" ]]; then
    validate_email NODE_SERVICE_ACCOUNT "${NODE_SERVICE_ACCOUNT}"
  fi
}

run() {
  if [[ "${DRY_RUN}" == "1" ]]; then
    printf '%q ' "$@"
    echo
  else
    "$@"
  fi
}

kubectl_run() {
  if [[ -n "${KUBE_CONTEXT}" ]]; then
    run kubectl --context="${KUBE_CONTEXT}" "$@"
  else
    run kubectl "$@"
  fi
}

verify_kube_context() {
  if [[ "${DRY_RUN}" == "1" || -n "${KUBE_CONTEXT}" ]]; then
    return 0
  fi
  if [[ -z "${PROJECT}" ]]; then
    return 0
  fi
  local current_ctx
  current_ctx="$(kubectl config current-context 2>/dev/null)" \
    || die "No active kubectl context found. Configure kubeconfig for the target cluster or pass KUBE_CONTEXT=..."
  if [[ -n "${CLUSTER}" && -n "${LOCATION}" ]]; then
    local expected_ctx="gke_${PROJECT}_${LOCATION}_${CLUSTER}"
    if [[ "${current_ctx}" == gke_* && "${current_ctx}" != "${expected_ctx}" ]]; then
      die "Active kubectl context '${current_ctx}' does not match target cluster '${expected_ctx}'. Run 'gcloud container clusters get-credentials ${CLUSTER} --location=${LOCATION} --project=${PROJECT}' or pass KUBE_CONTEXT=..."
    fi
  else
    if [[ "${current_ctx}" == gke_* && "${current_ctx}" != gke_"${PROJECT}"_* ]]; then
      die "Active kubectl context '${current_ctx}' does not match target project '${PROJECT}'. Switch kubectl contexts or pass KUBE_CONTEXT=..."
    fi
  fi
}

pool_name() {
  echo "${POOL_PREFIX}-$1"
}

load_existing_pools() {
  if [[ "${DRY_RUN}" == "1" ]]; then
    EXISTING_POOLS=""
    return 0
  fi
  EXISTING_POOLS="$(
    gcloud container node-pools list \
      --cluster="${CLUSTER}" \
      --location="${LOCATION}" \
      --project="${PROJECT}" \
      --format='value(name)'
  )"
}

pool_exists() {
  if [[ "${DRY_RUN}" == "1" ]]; then
    return 1
  fi
  grep -Fxq -- "$1" <<<"${EXISTING_POOLS}"
}

create_pool() {
  local name="$1"
  if pool_exists "${name}"; then
    echo "Node pool ${name} already exists; skipping."
    return 0
  fi

  local args=(
    gcloud container node-pools create "${name}"
    --cluster="${CLUSTER}"
    --location="${LOCATION}"
    --project="${PROJECT}"
    --machine-type="${MACHINE_TYPE}"
    --disk-size="${DISK_SIZE}"
    --disk-type="${DISK_TYPE}"
    --num-nodes="${NUM_NODES}"
    --enable-autoscaling
    --workload-metadata=GKE_METADATA
    --node-taints="${TAINT_KEY}=${TAINT_VALUE}:NoSchedule"
    --node-labels="evalbench.io/worker-pool=${name}"
  )
  if [[ -n "${NODE_LOCATIONS}" ]]; then
    args+=(--node-locations="${NODE_LOCATIONS}")
  fi
  if (( IS_MULTI_ZONE == 1 )); then
    args+=(--location-policy="${LOCATION_POLICY}")
  fi
  if (( USE_TOTAL_BOUNDS == 1 )); then
    args+=(
      --total-min-nodes="${TOTAL_MIN_NODES}"
      --total-max-nodes="${TOTAL_MAX_NODES}"
    )
  else
    args+=(--min-nodes="${MIN_NODES}" --max-nodes="${MAX_NODES}")
  fi
  if [[ -n "${NODE_SERVICE_ACCOUNT}" ]]; then
    args+=(
      --service-account="${NODE_SERVICE_ACCOUNT}"
      --scopes=https://www.googleapis.com/auth/cloud-platform
    )
  fi

  echo "Creating node pool ${name}${NODE_LOCATIONS:+ across ${NODE_LOCATIONS}}..."
  run "${args[@]}"
}

delete_pool() {
  local name="$1"
  if [[ "${DRY_RUN}" != "1" ]] && ! pool_exists "${name}"; then
    echo "Node pool ${name} does not exist; skipping."
    return 0
  fi
  echo "Deleting node pool ${name}..."
  run gcloud container node-pools delete "${name}" \
    --cluster="${CLUSTER}" --location="${LOCATION}" --project="${PROJECT}" --quiet
}

render_rbac() {
  # Single-pass exact-line substitution so KSA and CASE_KSA can never chain.
  awk -v ns="${NAMESPACE}" -v ksa="${KSA}" -v case_ksa="${CASE_KSA}" '
    $0 == "  namespace: evalbench-namespace" { print "  namespace: " ns; next }
    $0 == "  name: evalbench-ksa"            { print "  name: " ksa; next }
    $0 == "  name: evalbench-case-ksa"       { print "  name: " case_ksa; next }
    { print }
  ' "${SCRIPT_DIR}/worker_rbac.yaml"
}

apply_rbac() {
  echo "Applying RBAC and case ServiceAccount (${CASE_KSA}) in ${NAMESPACE} for dispatcher ${KSA}..."
  local rbac
  rbac="$(render_rbac)"
  if [[ "${DRY_RUN}" == "1" ]]; then
    echo "kubectl${KUBE_CONTEXT:+ --context=${KUBE_CONTEXT}} apply -f - <<'EOF'"
    printf '%s\n' "${rbac}"
    echo "EOF"
  elif [[ -n "${KUBE_CONTEXT}" ]]; then
    printf '%s\n' "${rbac}" | kubectl --context="${KUBE_CONTEXT}" apply -f -
  else
    printf '%s\n' "${rbac}" | kubectl apply -f -
  fi

  if [[ -n "${CASE_GSA}" ]]; then
    local gsa_project="${CASE_GSA_PROJECT:-${PROJECT}}"
    echo "Binding Workload Identity: ${NAMESPACE}/${CASE_KSA} -> ${CASE_GSA} (project ${gsa_project})..."
    kubectl_run -n "${NAMESPACE}" annotate serviceaccount "${CASE_KSA}" \
      "iam.gke.io/gcp-service-account=${CASE_GSA}" --overwrite
    run gcloud iam service-accounts add-iam-policy-binding "${CASE_GSA}" \
      --project="${gsa_project}" \
      --role=roles/iam.workloadIdentityUser \
      --member="serviceAccount:${PROJECT}.svc.id.goog[${NAMESPACE}/${CASE_KSA}]"
  else
    cat <<EOF

Next step: bind ${NAMESPACE}/${CASE_KSA} to a dedicated, least-privilege GCP
service account via Workload Identity (grant only what evals need — avoid
cluster-admin or container.* roles):

  kubectl${KUBE_CONTEXT:+ --context=${KUBE_CONTEXT}} -n ${NAMESPACE} annotate serviceaccount ${CASE_KSA} \\
    iam.gke.io/gcp-service-account=<CASE_GSA_EMAIL> --overwrite
  gcloud iam service-accounts add-iam-policy-binding <CASE_GSA_EMAIL> \\
    --project=<GSA_PROJECT> \\
    --role=roles/iam.workloadIdentityUser \\
    --member="serviceAccount:${PROJECT:-<CLUSTER_PROJECT>}.svc.id.goog[${NAMESPACE}/${CASE_KSA}]"
EOF
  fi
}

cmd_create() {
  validate_common
  validate_pool_inputs
  verify_kube_context
  load_existing_pools
  local i
  for ((i = 1; i <= POOL_COUNT; i++)); do
    create_pool "$(pool_name "${i}")"
  done
  echo
  apply_rbac
  echo
  local pool_csv=""
  for ((i = 1; i <= POOL_COUNT; i++)); do
    if [[ -n "${pool_csv}" ]]; then
      pool_csv+=","
    fi
    pool_csv+="$(pool_name "${i}")"
  done
  echo "Done. Set this env var on the eval server Deployment:"
  echo
  echo "  EVALBENCH_WORKER_POOLS=${pool_csv}"
  echo
  echo "Then opt in per run config with:"
  echo
  echo "containerization: true"
}

cmd_rbac() {
  validate_common
  verify_kube_context
  apply_rbac
}

cmd_delete() {
  validate_common
  validate_cluster_vars
  validate_pool_naming
  load_existing_pools
  local i
  for ((i = 1; i <= POOL_COUNT; i++)); do
    delete_pool "$(pool_name "${i}")"
  done
}

cmd_list() {
  validate_common
  validate_cluster_vars
  verify_kube_context
  run gcloud container node-pools list \
    --cluster="${CLUSTER}" --location="${LOCATION}" --project="${PROJECT}"
  echo
  kubectl_run get nodes -L evalbench.io/worker-pool,cloud.google.com/gke-nodepool
}

if (( $# != 1 )); then
  die "Usage: $0 {create|rbac|delete|list} (pass options via environment variables, e.g. DRY_RUN=1)."
fi

case "$1" in
  create) cmd_create ;;
  rbac)   cmd_rbac ;;
  delete) cmd_delete ;;
  list)   cmd_list ;;
  *)
    die "Usage: $0 {create|rbac|delete|list} (pass options via environment variables, e.g. DRY_RUN=1)."
    ;;
esac
