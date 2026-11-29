#!/usr/bin/env bash
# Wrapper around Terraform for infra/oci (LearnGuard on Oracle Cloud Always Free).
#
# Usage: scripts/oci/tf.sh <subcommand> [options] [-- extra terraform args]
#   init           terraform init (remote backend if TF_BACKEND_BUCKET+TF_BACKEND_NAMESPACE set)
#   plan           terraform plan (read-only)
#   apply          plan, confirm once, then apply; retries on "Out of host capacity"
#   pause          apply with -var vm_enabled=false   (destroys ONLY the VM)
#   resume         apply with -var vm_enabled=true    (recreates the VM; capacity retry loop)
#   destroy        destroys EVERYTHING; you must type DESTROY
#   migrate-state  move local state to OCI Object Storage (S3-compatible backend)
#
# Options (apply/pause/resume):
#   --auto-approve   skip the confirmation prompt (CI use)
#   --max-tries N    capacity retry attempts   (env TF_APPLY_MAX_TRIES, default 30)
#   --backoff S      base back-off seconds     (env TF_APPLY_BACKOFF,   default 60; grows linearly, capped at 600)
#
# Backend env (init / migrate-state):
#   TF_BACKEND_NAMESPACE   Object Storage namespace  (oci os ns get)
#   TF_BACKEND_BUCKET      bucket for the state      (default: learnguard-tfstate)
#   TF_BACKEND_REGION      default: ap-singapore-1
#   AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY   OCI "Customer Secret Key" pair of the operator
#                                               (Profile > My profile > Customer secret keys)
#
# This script never runs apply/destroy unless that subcommand is given explicitly.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TF_DIR="${TF_DIR:-${SCRIPT_DIR}/../../infra/oci}"
TF_BIN="${TF_BIN:-terraform}"
MAX_TRIES="${TF_APPLY_MAX_TRIES:-30}"
BACKOFF="${TF_APPLY_BACKOFF:-60}"
AUTO_APPROVE=0
BACKEND_REGION="${TF_BACKEND_REGION:-ap-singapore-1}"
BACKEND_BUCKET="${TF_BACKEND_BUCKET:-learnguard-tfstate}"
BACKEND_NAMESPACE="${TF_BACKEND_NAMESPACE:-}"

log() { printf '[tf.sh] %s\n' "$*" >&2; }
die() { log "ERROR: $*"; exit 1; }

usage() { sed -n '2,29p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

tf() { "${TF_BIN}" -chdir="${TF_DIR}" "$@"; }

backend_args() {
  # Emits -backend-config flags (one per line) when a remote backend is configured.
  if [[ -n "${BACKEND_NAMESPACE}" ]]; then
    printf '%s\n' \
      "-backend-config=bucket=${BACKEND_BUCKET}" \
      "-backend-config=endpoints={s3=\"https://${BACKEND_NAMESPACE}.compat.objectstorage.${BACKEND_REGION}.oraclecloud.com\"}"
  fi
}

require_backend_env() {
  [[ -n "${BACKEND_NAMESPACE}" ]] || die "TF_BACKEND_NAMESPACE is required (get it with: oci os ns get)"
  [[ -n "${AWS_ACCESS_KEY_ID:-}" && -n "${AWS_SECRET_ACCESS_KEY:-}" ]] \
    || die "export AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY (OCI Customer Secret Key pair)"
}

cmd_init() {
  local args=()
  if [[ -n "${BACKEND_NAMESPACE}" ]]; then
    require_backend_env
    mapfile -t args < <(backend_args)
  else
    log "TF_BACKEND_NAMESPACE not set: initialising with the existing/local backend configuration"
  fi
  tf init -input=false "${args[@]}" "$@"
}

cmd_plan() { tf plan -input=false "$@"; }

cost_note() {
  cat >&2 <<'EOF'
[tf.sh] COST / PAUSE NOTE
  * Always Free resources cost 0 USD whether the VM runs or not, so pause does NOT save money
    on Always Free; it only releases the A1 capacity (useful on a PAYG tenancy or to free the pool).
  * pause destroys the VM AND its boot volume. KEPT: VCN, reserved IP (same sslip.io host), data volume.
    After resume the VM is brand new (new OCID): cloud-init re-runs, then update the GitHub
    Environment var OCI_INSTANCE_ID (terraform output instance_id) and re-run the release/CD
    workflow to redeploy the app and re-issue TLS. Run Command needs no SSH key.
  * A1 capacity is often exhausted ("Out of host capacity"); resume/apply will retry automatically.
EOF
}

# apply with capacity-retry. $@ = extra terraform args (e.g. -var vm_enabled=false)
apply_with_retry() {
  local try=1 out rc wait_s
  out="$(mktemp)"
  trap 'rm -f "${out}"' RETURN

  if [[ "${AUTO_APPROVE}" -ne 1 ]]; then
    tf plan -input=false "$@"
    read -r -p "[tf.sh] Apply this plan? Type 'yes' to continue: " answer
    [[ "${answer}" == "yes" ]] || die "aborted by user"
  fi

  while :; do
    log "apply attempt ${try}/${MAX_TRIES}"
    set +e
    tf apply -input=false -auto-approve "$@" 2>&1 | tee "${out}"
    rc=${PIPESTATUS[0]}
    set -e
    [[ "${rc}" -eq 0 ]] && return 0
    if grep -qiE 'out of host capacity|OutOfHostCapacity|out of capacity' "${out}"; then
      if [[ "${try}" -ge "${MAX_TRIES}" ]]; then
        die "still out of host capacity after ${MAX_TRIES} attempts; try again later or another AD/region"
      fi
      wait_s=$(( BACKOFF * try ))
      [[ "${wait_s}" -gt 600 ]] && wait_s=600
      log "Out of host capacity - retrying in ${wait_s}s"
      sleep "${wait_s}"
      try=$(( try + 1 ))
      continue
    fi
    die "terraform apply failed (not a capacity error, not retrying)"
  done
}

cmd_destroy() {
  log "This DESTROYS everything in ${TF_DIR}: VM, data volume (all data!), reserved IP (the sslip.io host changes), VCN."
  read -r -p "[tf.sh] Type DESTROY to confirm: " answer
  [[ "${answer}" == "DESTROY" ]] || die "aborted (confirmation text did not match)"
  tf destroy -input=false -auto-approve "$@"
}

cmd_migrate_state() {
  require_backend_env
  if [[ -e "${TF_DIR}/local_override.tf" ]]; then
    die "${TF_DIR}/local_override.tf forces the local backend. First take a backup: terraform -chdir=${TF_DIR} state pull > ~/lg-state-backup.json ; then move the override away (mv local_override.tf local_override.tf.disabled) and re-run."
  fi
  cat >&2 <<EOF
[tf.sh] Pre-requisite (run ONCE by the operator; NOT executed here):
  # Backup was taken beforehand:  terraform -chdir=${TF_DIR} state pull > ~/lg-state-backup.json
  oci os bucket create --namespace-name ${BACKEND_NAMESPACE} --name ${BACKEND_BUCKET} \\
      --compartment-id <TENANCY_OCID> --versioning Enabled
  # Customer Secret Key: OCI Console > Profile > My profile > Customer secret keys > Generate.
  # export AWS_ACCESS_KEY_ID=<access key> AWS_SECRET_ACCESS_KEY=<secret>   (never commit these)
EOF
  read -r -p "[tf.sh] Bucket exists and credentials exported? Type 'yes' to migrate state: " answer
  [[ "${answer}" == "yes" ]] || die "aborted by user"
  local args=()
  mapfile -t args < <(backend_args)
  tf init -input=false -migrate-state -force-copy "${args[@]}"
  log "Done. Verify with: $0 plan  (expect no changes). Keep your local backup until then."
}

main() {
  [[ $# -ge 1 ]] || { usage; exit 2; }
  local sub="$1"; shift
  local extra=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --auto-approve) AUTO_APPROVE=1 ;;
      --max-tries) MAX_TRIES="${2:?--max-tries needs a value}"; shift ;;
      --backoff) BACKOFF="${2:?--backoff needs a value}"; shift ;;
      --) shift; extra+=("$@"); break ;;
      *) extra+=("$1") ;;
    esac
    shift
  done
  [[ "${MAX_TRIES}" =~ ^[1-9][0-9]*$ && "${BACKOFF}" =~ ^[0-9]+$ ]] || die "max-tries must be positive and backoff must be a non-negative integer"

  case "${sub}" in
    init) cmd_init "${extra[@]}" ;;
    plan) cmd_plan "${extra[@]}" ;;
    apply) apply_with_retry "${extra[@]}" ;;
    pause) cost_note; apply_with_retry "${extra[@]}" -var vm_enabled=false ;;
    resume) cost_note; apply_with_retry "${extra[@]}" -var vm_enabled=true ;;
    destroy) cmd_destroy "${extra[@]}" ;;
    migrate-state) cmd_migrate_state ;;
    -h|--help|help) usage ;;
    *) usage; die "unknown subcommand: ${sub}" ;;
  esac
}

main "$@"
