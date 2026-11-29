#!/usr/bin/env bash
# One-time upload of the OULAD dataset to the OCI VM (44 MB zip -> 7 CSV in /opt/learnguard/data/oulad).
# Run from your laptop (SSH is used ONLY for this one-off transfer; CI/CD stays SSH-less):
#   bash scripts/oci/upload-oulad.sh [--host 161.118.219.146] [--user lgops] [--zip /path/archive.zip]
set -euo pipefail

HOST="161.118.219.146"
USER_NAME="lgops"
ZIP="/home/hung/Learn-guard/Data-ML-MLOPS/data/archive.zip"
REMOTE_DIR="/opt/learnguard/data/oulad"
EXPECTED=(assessments.csv courses.csv studentAssessment.csv studentInfo.csv studentRegistration.csv studentVle.csv vle.csv)

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) HOST="$2"; shift 2 ;;
    --user) USER_NAME="$2"; shift 2 ;;
    --zip) ZIP="$2"; shift 2 ;;
    -h|--help) sed -n '2,5p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

[[ -f "${ZIP}" ]] || { echo "zip not found: ${ZIP}" >&2; exit 1; }
LOCAL_SUM="$(sha256sum "${ZIP}" | cut -d' ' -f1)"
echo "==> Uploading $(du -h "${ZIP}" | cut -f1) to ${USER_NAME}@${HOST}:/tmp/oulad.zip"
scp -o StrictHostKeyChecking=accept-new "${ZIP}" "${USER_NAME}@${HOST}:/tmp/oulad.zip"

echo "==> Verifying checksum, extracting, fixing ownership (uid 10001 = ML container user)"
ssh "${USER_NAME}@${HOST}" "EXPECTED_SUM='${LOCAL_SUM}' REMOTE_DIR='${REMOTE_DIR}' EXPECTED_FILES='${EXPECTED[*]}' bash -s" <<'REMOTE'
set -euo pipefail
echo "${EXPECTED_SUM}  /tmp/oulad.zip" | sha256sum -c -
command -v unzip >/dev/null || sudo apt-get install -y unzip >/dev/null
sudo mkdir -p "${REMOTE_DIR}"
sudo unzip -oq /tmp/oulad.zip -d "${REMOTE_DIR}"
sudo chown -R 10001:10001 "${REMOTE_DIR}"
for f in ${EXPECTED_FILES}; do
  [[ -s "${REMOTE_DIR}/${f}" ]] || { echo "MISSING or empty: ${f}" >&2; exit 1; }
done
rm -f /tmp/oulad.zip
ls -la "${REMOTE_DIR}"
df -h /opt/learnguard/data | tail -1
REMOTE
echo "==> Done. Next: run the 'ML pipeline on OCI' workflow with mode=force-retrain."
