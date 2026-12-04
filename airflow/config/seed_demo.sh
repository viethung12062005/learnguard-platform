#!/usr/bin/env bash
# Manage the demo-only champion while the caller holds .ml.lock. Run as root.
#   seed_demo.sh dirs    <data_root>                     create the demo artifact directories
#   seed_demo.sh ensure  <data_root> <ml_image> <repo>   train a simulator champion if none exists
#   seed_demo.sh restore <data_root>                     point the demo back at its seed champion
#   seed_demo.sh rollback <data_root> <ml_image> <repo>  return the demo to its previous champion
# Production artifacts are never read or written.
set -euo pipefail

usage() { sed -n '2,7p' "$0" >&2; exit 2; }

action="${1:-}"
data_root="${2:-}"
[[ "$data_root" == /* && "$data_root" != / ]] || usage
demo_dir="$data_root/artifacts-demo"
releases="$demo_dir/model-releases"
pointer="$releases/active_release.json"
# Copy of the pointer written by the seed run. Its presence marks a simulator-seeded demo.
seed_pointer="$releases/demo_seed.json"

make_dirs() { install -d -m 0755 -o 10001 -g 10001 "$demo_dir" "$releases" "$demo_dir/mlflow-registry"; }

has_champion() { jq -e '.current_release.release_id | strings | length > 0' "$1" >/dev/null 2>&1; }

publish() { # source target
  install -m 0644 -o 10001 -g 10001 "$1" "$releases/.pointer.tmp"
  mv -f -- "$releases/.pointer.tmp" "$2"
}

# run_ml <image> <repo> <script> args...: one ML container that only sees the demo artifacts.
run_ml() {
  local image="$1" repo="$2" script="$3"
  shift 3
  # Demo only: the model type, and a demo approver an operator named explicitly.
  local model=(-e "LG_MODEL_TYPE=${LG_MODEL_TYPE:-logistic}")
  if [[ -n "${LG_DEMO_PROMOTION_APPROVED_BY:-}" && -n "${LG_DEMO_PROMOTION_APPROVAL_ID:-}" ]]; then
    model+=(-e "LG_PROMOTION_APPROVED_BY=${LG_DEMO_PROMOTION_APPROVED_BY}"
      -e "LG_PROMOTION_APPROVAL_ID=${LG_DEMO_PROMOTION_APPROVAL_ID}")
  fi
  docker run --rm --name "lg-demo-ml-$$" --user 10001:10001 --network lg_backend_net \
    --memory 8g --cpus 2 --security-opt no-new-privileges:true \
    -v "$demo_dir:/mnt/data/artifacts" \
    -v "$repo/deploy/ml:/opt/learnguard/deploy/ml:ro" \
    "${model[@]}" \
    -e MPLCONFIGDIR=/tmp/learnguard-matplotlib \
    -e "LEARNGUARD_CUTOFF_DAY=${LEARNGUARD_CUTOFF_DAY:-27}" \
    -e MLFLOW_TRACKING_URI=http://mlflow:5000 \
    -e MLFLOW_REGISTRY_URI=http://mlflow-demo-registry:5000 \
    -e MLFLOW_EXPERIMENT_NAME=learnguard-demo \
    -e "LG_ML_IMAGE=$image" \
    --entrypoint python "$image" "/opt/learnguard/deploy/ml/$script" \
    --artifacts-dir /mnt/data/artifacts "$@"
}

case "$action" in
  dirs)
    [[ $# == 2 ]] || usage
    make_dirs
    ;;
  restore)
    [[ $# == 2 ]] || usage
    has_champion "$seed_pointer" || { echo "No simulator seed champion; run demo.sh up first." >&2; exit 1; }
    publish "$seed_pointer" "$pointer"
    echo "[seed-demo] restored $(jq -r '.current_release.release_id' "$pointer")"
    ;;
  ensure)
    [[ $# == 4 ]] || usage
    image="$3"
    repo="$4"
    [[ -n "$image" && -r "$repo/deploy/ml/seed_demo_champion.py" ]] || usage
    make_dirs
    if has_champion "$seed_pointer"; then
      if has_champion "$pointer"; then
        echo "[seed-demo] keeping demo champion $(jq -r '.current_release.release_id' "$pointer")"
      else
        publish "$seed_pointer" "$pointer"
        echo "[seed-demo] restored the seed champion"
      fi
      exit 0
    fi
    # A pointer without a seed marker is a copy of the production release (or an
    # interrupted seed): it cannot score simulator replays, so bootstrap again.
    rm -f -- "$pointer"
    run_id="demo-seed-$(date -u +%Y%m%dT%H%M%SZ)-$$"
    seed_rc=0
    run_ml "$image" "$repo" seed_demo_champion.py --run-id "$run_id" || seed_rc=$?
    has_champion "$pointer" || { echo "The demo seed run did not publish a champion." >&2; exit 1; }
    publish "$pointer" "$seed_pointer"
    echo "[seed-demo] seeded $(jq -r '.current_release.release_id' "$pointer")"
    [[ "$seed_rc" == 0 ]] || { echo "[seed-demo] the XGBoost challenger was not promoted; the demo champion is Logistic" >&2; exit "$seed_rc"; }
    ;;
  rollback)
    [[ $# == 4 ]] || usage
    has_champion "$pointer" || { echo "No demo champion to roll back." >&2; exit 1; }
    run_ml "$3" "$4" retrain_pipeline.py --mode rollback
    ;;
  *) usage ;;
esac
