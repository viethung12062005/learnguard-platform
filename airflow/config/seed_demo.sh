#!/usr/bin/env bash
# Copy the production release and drift baseline while the caller holds .ml.lock.
set -euo pipefail

source_dir="$1/artifacts"
demo_dir="$1/artifacts-demo"
pointer="$source_dir/model-releases/active_release.json"
[[ -s "$pointer" ]] || { echo "Prepare a production champion before starting the demo." >&2; exit 1; }
baseline="$(jq -er '.current_release.baseline_snapshot_path' "$pointer")"
[[ "$baseline" =~ ^/mnt/data/artifacts/(snapshots/[A-Za-z0-9][A-Za-z0-9._-]*/snapshot\.parquet|feature_snapshot_m2/snapshot\.parquet)$ ]] ||
  { echo "Production champion baseline must be inside the artifacts directory." >&2; exit 1; }
baseline="${baseline#/mnt/data/artifacts/}"
[[ -s "$source_dir/$baseline" ]] || { echo "Production champion baseline snapshot is missing." >&2; exit 1; }

install -d -m 0755 -o 10001 -g 10001 "$demo_dir" "$demo_dir/model-releases" "$demo_dir/mlflow-registry"
for release in "$source_dir"/model-releases/*/; do
  cp -a --reflink=auto -- "$release" "$demo_dir/model-releases/"
done
(cd "$source_dir" && cp -a --reflink=auto --parents -- "${baseline%/*}" "$demo_dir/")
install -m 0644 -o 10001 -g 10001 "$pointer" "$demo_dir/model-releases/.active_release.seed.json"
mv -f -- "$demo_dir/model-releases/.active_release.seed.json" "$demo_dir/model-releases/active_release.json"
