# OCI production deployment and recovery

Owner: LearnGuard platform team. Last reviewed: 2026-11-29. Review every 90 days.

Use this runbook to set up and operate the OCI production deployment. A failed deployment can interrupt the service; inspect the release and backup before recovery. Do not use this procedure to recreate infrastructure or rotate database credentials.

## Prerequisites

The existing Ampere VM runs Ubuntu 24.04, Docker Compose, and Oracle Cloud Agent with Compute Instance Run Command enabled. The operator needs OCI IAM administrator access for initial configuration, access to the production GitHub environment and package settings, and local `gh`, OCI CLI, `jq`, and Terraform. Consult the OCI console for instance status and billing. Set these local variables to actual values (do not commit them):

```bash
export GH_REPO=viethung12062005/learnguard-platform
export OCI_INSTANCE_ID=ocid1.instance.oc1.ap-singapore-1.anzwsljrhxe6hcycccrv4vcav6q7rwb7xql4ejrifdavcucoz2pc7remn42a
export OCI_HOST=161.118.219.146 OCI_REGION=ap-singapore-1
```

Expected: no output. Confirm the plugin shows `RUNNING` under the instance's Oracle Cloud Agent tab, and TCP 80/443 are open in the OCI security list and host firewall. CI does not need SSH; keep port 22 closed to CI.

## Operator access through Bastion

An operator with OCI IAM permission to create Bastion sessions can connect without public SSH ingress or a client IP allow-list. Confirm the VM is running and its Bastion Oracle Cloud Agent plugin is enabled and running. Obtain `bastion_id` and `instance_id` from Terraform outputs, and use an existing local SSH key pair; never commit keys or secrets.

Create a managed SSH session for `lgops` with a three-hour lifetime:

```bash
oci bastion session create-managed-ssh --bastion-id '<bastion-id>' --target-resource-id '<instance-id>' --target-os-username lgops --ssh-public-key-file '<path-to-public-key>' --session-ttl-in-seconds 10800
```

Wait until the returned session reaches `ACTIVE`, then retrieve its connection command:

```bash
oci bastion session get --session-id '<session-id>' --query 'data."ssh-metadata".command' --raw-output
```

Run the returned SSH command locally, replacing its private-key placeholder with the matching local private key path. The session expires after three hours; create another session when needed.

## One-time setup

1. An OCI administrator creates a dedicated CI user and API signing key, limits its IAM policy to the required instance and Run Command operations, and records the user OCID, tenancy OCID and fingerprint. Keep the private key in a protected local file. Review the Terraform IAM policy before granting it; test least privilege against the actual compartment.
2. Create the GitHub `production` environment, then set its configuration locally with `gh` (replace the placeholders; the commands change GitHub):

```bash
gh variable set OCI_REGION --env production --body "$OCI_REGION" --repo "$GH_REPO"
gh variable set OCI_INSTANCE_ID --env production --body "$OCI_INSTANCE_ID" --repo "$GH_REPO"
gh variable set OCI_HOST --env production --body "$OCI_HOST" --repo "$GH_REPO"
gh secret set OCI_CI_USER_OCID --env production --repo "$GH_REPO" --body '<ci-user-ocid>'
gh secret set OCI_CI_FINGERPRINT --env production --repo "$GH_REPO" --body '<api-key-fingerprint>'
gh secret set OCI_TENANCY_OCID --env production --repo "$GH_REPO" --body '<tenancy-ocid>'
gh secret set OCI_CI_PRIVATE_KEY --env production --repo "$GH_REPO" < '<path-to-private-key>'
```

Expected: each command exits zero. Verify names without revealing values: `gh variable list --env production --repo "$GH_REPO"` and `gh secret list --env production --repo "$GH_REPO"`.
3. After the first image push, make each package `learnguard-api`, `learnguard-ml`, and `learnguard-fe` public in GitHub package settings. Verify anonymous access to all three digests before deployment. No registry credentials are needed on the VM.
4. The first deployment creates `.env` and generates DB/JWT secrets. Preserve it with the database backup. Set `LLM_API_KEY` separately through an operator-controlled secure channel on the VM: `read -rs LG_KEY; printf '\n'; printf '%s\n' "$LG_KEY" | /opt/learnguard/scripts/oci/set-secret.sh LLM_API_KEY; unset LG_KEY`. Then recreate the API container to load the change. Do **not** embed this key in an OCI Run Command: OCI stores command text. A secure interactive VM channel is required; there is no safe stdin transport in the specified Run Command interface. No LLM key is required for bootstrap.

## Deploy and verify

CI builds ARM64 images and publishes immutable digests to GHCR. The deployment workflow uses OCI Run Command to run the pinned platform revision as `lgops`. The VM fetches the public repository, initializes environment only if absent, invokes the existing backup/migration/deploy/smoke scripts, configures TLS and checks HTTPS. Logs are in `/var/log/learnguard/deploy-<sha>.log`; status is `/var/lib/learnguard/last-deploy.json`.

```bash
curl -fsS https://161-118-219-146.sslip.io/healthz
```

Expected: `ok`, HTTP 200, with a trusted certificate. First issuance briefly stops frontend while certbot binds port 80. TLS renewals use the mounted webroot. Staging certificates are untrusted and are for issuance tests only.

## Rollback and pause

`deploy-do.sh` invokes rollback for its guarded migration, health and smoke failures. Check its log and previous image digests before invoking `scripts/cd/rollback-do.sh --compose-dir /opt/learnguard/deploy/digitalocean` as `lgops` through a secret-free Run Command. Expected: rollback exits zero and HTTPS health returns 200. Database migrations may require a separate restore; do not assume image rollback reverses schema changes. Escalate failed recovery to the platform owner and OCI support.

Pause or resume the VM only via a reviewed Terraform plan changing `infra/oci` variable `vm_enabled`; the operator applies through the infrastructure workflow. Check whether the implementation stops or destroys the instance before approving any plan, and confirm reserved IP and data volume retention. Recheck HTTPS after resume.

## Cost and troubleshooting

Monitor OCI billing and Always Free eligibility, including Ampere OCPU/memory and block-volume totals across the tenancy. Configure an OCI budget alert and appropriate service quotas; a budget alert does not enforce a spending cap. Review limits and current usage in OCI before adding resources.

- **Out of host capacity:** retry later or request OCI support; do not create extra paid resources without review.
- **Certificate errors:** verify public DNS, port 80 and `certbot` logs; use staging while testing and respect Let's Encrypt issuance limits. Verify the timer and deploy hook before relying on automatic renewal.
- **Run Command unavailable:** verify the plugin is RUNNING, agent connectivity, instance IAM and compartment permissions. Read the command execution state; a local polling timeout does not prove the remote command stopped. A command stuck in `ACCEPTED` with `poll ... 404 NotAuthorizedOrNotFound` in `/var/log/oracle-cloud-agent/plugins/runcommand/runcommand.log` means the VM does not match the Run Command dynamic group (it must match the instance OCID); after fixing IAM run `sudo snap restart oracle-cloud-agent`, because the agent's circuit breaker waits hours before retrying.
- **SSH closed:** Run Command uses the OCI API and agent, so CI has no need for SSH ingress. Restore access only under the operator's separate access policy.

## Pre-auth Basic Auth (until JWT auth ships)

The deployed backend has no authentication (no `/auth/*` routes; `AUTH_REQUIRED` is not read), so the whole HTTPS site, including `/api/*`, sits behind one nginx Basic Auth realm (`deploy/docker/preauth-basic.inc`). `/healthz` stays open, and requests from `127.0.0.1` on the VM are exempt so smoke tests keep working. Remove the `include` in `nginx.fe.tls.conf` and the two mounts in `docker-compose.tls.yml` once BE-08/BE-09 are live.

`bootstrap-app.sh --phase env` creates the credentials on the first deploy and never rotates them. They live in `/opt/learnguard/preauth/` (outside `deploy/`, which `run-deploy.sh` rsyncs with `--delete-after`). Read them once over SSH as `lgops`, store them in a password manager, and do not paste them into chat, issues or CI logs:

```bash
sudo -u lgops cat /opt/learnguard/preauth/credentials
```

Expected: `PREAUTH_USER=learnguard` and `PREAUTH_PASSWORD=<32 hex>`. Verify from any machine:

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://161-118-219-146.sslip.io/api/predictions/stats   # 401
curl -s -o /dev/null -w '%{http_code}\n' https://161-118-219-146.sslip.io/healthz                  # 200
```

To rotate, delete `/opt/learnguard/preauth/credentials` on the VM and deploy again (a new password is generated and the htpasswd rewritten); `docker exec lg-frontend nginx -s reload` is not needed because nginx re-reads the file per request. Because the browser caches Basic Auth per realm, close the tab or use a private window after a rotation.

## Application accounts (advisor and admin)

Nothing is set by hand. On every deploy `bootstrap-app.sh --phase env` generates `JWT_SECRET` (first `.env` only, via `init-prod-secrets.sh`) and a random password for `advisor@learnguard.vn` and `admin@learnguard.vn` (override the emails with `SEED_ADVISOR_EMAIL` / `SEED_ADMIN_EMAIL` in `.env`). It keeps the passwords in `.env` and in `/opt/learnguard/deploy/digitalocean/.app-accounts` (0600, one `email:password` per line), and `run-deploy.sh` then runs the idempotent `seed-users` job; accounts that already exist are skipped. Values are never printed to the deploy log, which OCI Run Command stores.

Read them once over SSH as `lgops`, keep them in a password manager, and do not paste them into chat, issues or CI logs:

```bash
sudo -u lgops cat /opt/learnguard/deploy/digitalocean/.app-accounts
```

To rotate a password, set the new value with `scripts/oci/set-secret.sh SEED_ADMIN_PASSWORD` (same for advisor), set `SEED_FORCE=true`, run `docker compose --profile ops run --rm seed-users`, set `SEED_FORCE=false`, and update the matching line in `.app-accounts`. The deploy fails if `seed-users` fails, so merge the backend pin that contains `learnguard_backend.seed_users` before this change reaches a release.
