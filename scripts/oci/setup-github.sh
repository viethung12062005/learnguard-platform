#!/usr/bin/env bash
# One-time operator script: configure the GitHub Environment `production` for the OCI CI/CD pipeline.
# Run it ONCE from your own terminal (needs `gh auth login` and the Terraform outputs of infra/oci).
#   bash scripts/oci/setup-github.sh [--repo OWNER/REPO] [--ci-key ~/.oci/learnguard_ci_api_key.pem]
# Secrets are read from files / Terraform outputs and are never printed.
set -euo pipefail

REPO="viethung12062005/learnguard-platform"
CI_KEY="${HOME}/.oci/learnguard_ci_api_key.pem"
TF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../infra/oci" && pwd)"
TENANCY_OCID="ocid1.tenancy.oc1..aaaaaaaaw3kuc56n5oocu7ctdxir67lgokknuq2slnwaz4ko7noyjt54rodq"
OCI_REGION="ap-singapore-1"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --ci-key) CI_KEY="$2"; shift 2 ;;
    -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

command -v gh >/dev/null || { echo "gh is required" >&2; exit 1; }
command -v terraform >/dev/null || export PATH="${HOME}/.local/bin:${PATH}"
[[ -r "${CI_KEY}" ]] || { echo "CI private key not readable: ${CI_KEY}" >&2; exit 1; }

tf_out() { (cd "${TF_DIR}" && terraform output -raw "$1"); }
INSTANCE_ID="$(tf_out instance_id)"
HOST_IP="$(tf_out public_ip)"
CI_USER_OCID="$(tf_out ci_user_ocid)"
CI_FINGERPRINT="$(tf_out ci_api_key_fingerprint)"

echo "==> Creating/updating environment 'production' on ${REPO}"
OWNER_ID="$(gh api user --jq .id)"
gh api -X PUT "repos/${REPO}/environments/production" \
  -F "reviewers[][type]=User" -F "reviewers[][id]=${OWNER_ID}" \
  -F "deployment_branch_policy[protected_branches]=false" \
  -F "deployment_branch_policy[custom_branch_policies]=true" --silent
# Only `main` may deploy (ignore error if the policy already exists).
gh api -X POST "repos/${REPO}/environments/production/deployment-branch-policies" \
  -f name=main -f type=branch --silent 2>/dev/null || true

echo "==> Variables"
gh variable set OCI_REGION      --env production --repo "${REPO}" --body "${OCI_REGION}"
gh variable set OCI_HOST        --env production --repo "${REPO}" --body "${HOST_IP}"
gh variable set OCI_INSTANCE_ID --env production --repo "${REPO}" --body "${INSTANCE_ID}"

echo "==> Secrets (values not printed)"
gh secret set OCI_TENANCY_OCID    --env production --repo "${REPO}" --body "${TENANCY_OCID}"
gh secret set OCI_CI_USER_OCID    --env production --repo "${REPO}" --body "${CI_USER_OCID}"
gh secret set OCI_CI_FINGERPRINT  --env production --repo "${REPO}" --body "${CI_FINGERPRINT}"
gh secret set OCI_CI_PRIVATE_KEY  --env production --repo "${REPO}" < "${CI_KEY}"

echo "==> Done. Current state:"
gh variable list --env production --repo "${REPO}"
gh secret list   --env production --repo "${REPO}"
