# Enable MLOps observability on OCI

Owner: LearnGuard MLOps. Last reviewed: 2026-11-29.

Use the existing Ubuntu ARM64 VM and its Compose v2 installation. Run the
commands in a private operator shell on the VM as `lgops`. The application
needs a valid TLS certificate and the deployed revision needs the MLOps
exporter, Prometheus rules and Grafana provisioning files.

## Enable the stack

```bash
cd /opt/learnguard
printf '%s\n' true | scripts/oci/set-secret.sh ENABLE_MLOPS
scripts/oci/bootstrap-app.sh --phase env --host 161-118-219-146.sslip.io
```

Bootstrap creates the directories below. To repair ownership after a restore,
use the listed UID and GID with `sudo chown -R UID:GID DIRECTORY`.

| Directory below `/opt/learnguard/data` | UID:GID |
| --- | --- |
| `mlflow/` (including `artifacts/`) | `10001:10001` |
| `grafana/` | `472:472` |
| `prometheus/` | `65534:65534` |
| `alertmanager/` | `65534:65534` |

The seven services have a combined memory limit of 2,176 MiB. The Prometheus
overlay uses its own host data directory and keeps 30 days of samples. Earlier
samples in the base stack's named volume remain available when that volume is
used again.

## Collect the credentials and sign in

Before starting deployment, read the generated credentials once in a private
interactive VM shell and save them in your password manager. OCI Run Command
stores command output.

```bash
less /opt/learnguard/deploy/digitalocean/.mlops-credentials
```

Run the normal OCI production deployment. It starts the `mlops` services and
the TLS phase attaches the authenticated frontend routes. The ML batch job
uses `http://mlflow:5000` after opt-in.

Use `mlops` and `MLOPS_BASIC_AUTH_PASSWORD` at the browser prompt for both
`https://<host>/grafana/` and `https://<host>/mlflow/`. Grafana then asks
for its own login. Use `admin` and `GRAFANA_ADMIN_PASSWORD` for initial
sign-in. Bootstrap creates the credentials file with mode `0600` when it
generates a missing credential.

Confirm unauthenticated requests get HTTP 401 on both paths.

```bash
host=161-118-219-146.sslip.io
curl -sS -o /dev/null -w '%{http_code}\n' "https://${host}/grafana/"
curl -sS -o /dev/null -w '%{http_code}\n' "https://${host}/mlflow/"
```

Verify the Grafana dashboards load and that Prometheus reports
`up{job="ml-exporter"} == 1`. After a tracked batch run, open
`learnguard-early-warning` in MLflow and check the latest run.

## Add e-mail alert delivery (Gmail SMTP)

Alertmanager sends e-mail through `smtp.gmail.com:587` (STARTTLS). Gmail needs an **App password**
(Google account -> Security -> 2-Step Verification -> App passwords). Never use the account password.
Nothing is stored in git: the three values live in the VM `.env` and the entrypoint renders the
Alertmanager config at container start. Read each value without echoing it, then redeploy (or restart
Alertmanager) so it is recreated with the new environment.

```bash
cd /opt/learnguard
printf '%s\n' 'you@gmail.com' | scripts/oci/set-secret.sh SMTP_USERNAME
printf '%s\n' 'you@gmail.com' | scripts/oci/set-secret.sh ALERT_EMAIL_TO      # comma separated list allowed
read -rs -p 'Gmail app password: ' pw; printf '\n'
printf '%s\n' "$pw" | scripts/oci/set-secret.sh SMTP_PASSWORD; unset pw
cd deploy/digitalocean && docker compose --env-file .env -f docker-compose.prod.yml \
  -f docker-compose.tls.yml -f docker-compose.mlops.yml --profile mlops up -d --force-recreate alertmanager
```

Test the channel without waiting for a real alert (from the VM):

```bash
docker exec lg-alertmanager wget -qO- --post-data='[{"labels":{"alertname":"LGTestMail","severity":"info"}}]' \
  --header='Content-Type: application/json' http://127.0.0.1:9093/api/v2/alerts && echo sent
```

The mail arrives after `group_wait` (30 s). While the three values are empty, alerts remain visible in
the Alertmanager API and in Grafana, and nothing is sent. Outbound port 587 is allowed on OCI (port 25 is not).

## Disable the stack

From `/opt/learnguard/deploy/digitalocean`, stop the monitoring services with
the overlay still loaded. Then set `ENABLE_MLOPS=false` and run the normal OCI
production deployment to reapply the base configuration.

```bash
docker compose --env-file .env -f docker-compose.prod.yml \
  -f docker-compose.tls.yml -f docker-compose.mlops.yml --profile mlops \
  stop mlflow ml-exporter prometheus alertmanager grafana node-exporter cadvisor
printf '%s\n' false | ../../scripts/oci/set-secret.sh ENABLE_MLOPS
```

Check that `/healthz` still returns HTTP 200. The on-disk MLOps state stays
available for a later opt-in.
