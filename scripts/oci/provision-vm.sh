#!/usr/bin/env bash
# One-time (idempotent) provisioning of an OCI A1 Ubuntu 24.04 VM whose cloud-init `runcmd` aborted early
# (the old runcmd used `set -o pipefail` under /bin/sh=dash). Equivalent to infra/oci/cloud-init.yaml runcmd.
# Run it from your laptop, no file copy needed:
#   ssh lgops@<HOST> 'sudo bash -s' < scripts/oci/provision-vm.sh
# Safe to re-run. Never formats a volume that already has a filesystem.
set -euo pipefail

DATA_ROOT="/opt/learnguard/data"
VOL="/dev/oracleoci/oraclevdb"
OPERATOR="lgops"
log() { printf '[provision] %s\n' "$*"; }

[[ "$(id -u)" -eq 0 ]] || { echo "run as root (sudo bash -s)" >&2; exit 1; }

log "1/8 swap (2G)"
if [[ ! -f /swapfile ]]; then
  fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
fi
chmod 600 /swapfile
blkid /swapfile 2>/dev/null | grep -q 'TYPE="swap"' || mkswap /swapfile >/dev/null
swapon --show=NAME --noheadings | grep -qx '/swapfile' || swapon /swapfile
grep -qs '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
printf 'vm.swappiness=10\n' > /etc/sysctl.d/99-learnguard-swap.conf
sysctl -p /etc/sysctl.d/99-learnguard-swap.conf >/dev/null || true

log "2/8 Docker Engine + Compose (arm64)"
if ! command -v docker >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -y >/dev/null
  apt-get install -y ca-certificates curl gnupg ufw fail2ban jq rsync git >/dev/null
  mkdir -p /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor --yes -o /etc/apt/keyrings/docker.gpg
  chmod a+r /etc/apt/keyrings/docker.gpg
  . /etc/os-release
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -y >/dev/null
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin >/dev/null
fi
if [[ ! -f /etc/docker/daemon.json ]]; then
  mkdir -p /etc/docker
  cat > /etc/docker/daemon.json <<'JSON'
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "10m", "max-file": "5" },
  "live-restore": true
}
JSON
fi
usermod -aG docker "${OPERATOR}"
systemctl enable --now docker
docker --version

log "3/8 host firewall: drop OCI's REJECT-all iptables policy, use ufw"
iptables -P INPUT ACCEPT
iptables -F INPUT
ip6tables -F INPUT || true
systemctl disable --now netfilter-persistent >/dev/null 2>&1 || true
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow 22/tcp >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
ufw --force enable >/dev/null
systemctl enable --now fail2ban >/dev/null

log "4/8 data volume -> ${DATA_ROOT}"
mkdir -p "${DATA_ROOT}"
for _ in $(seq 1 30); do [[ -e "${VOL}" ]] && break; sleep 2; done
if [[ -e "${VOL}" ]]; then
  blkid "${VOL}" >/dev/null 2>&1 || mkfs.ext4 -F "${VOL}" >/dev/null
  UUID_VAL="$(blkid -s UUID -o value "${VOL}")"
  grep -qs " ${DATA_ROOT} " /etc/fstab || \
    echo "UUID=${UUID_VAL} ${DATA_ROOT} ext4 defaults,nofail,discard,noatime 0 2" >> /etc/fstab
  mountpoint -q "${DATA_ROOT}" || mount "${DATA_ROOT}"
else
  echo "ERROR: ${VOL} not found: data volume is not attached" >&2
  exit 1
fi

log "5/8 directory tree"
mkdir -p /opt/learnguard/{certs,deploy/digitalocean,deploy/docker,deploy/db,deploy/ml,deploy/releases,scripts/cd,scripts/do,scripts/oci} \
         /var/www/certbot /var/log/learnguard /var/lib/learnguard
mkdir -p "${DATA_ROOT}"/{oulad,backups}
mkdir -p "${DATA_ROOT}"/artifacts/{ingestion_m1,feature_snapshot_m2,preprocessing-runs,model-runs,model-releases,prediction-batches,evaluations,drift-reports}
chown -R "${OPERATOR}:${OPERATOR}" /opt/learnguard /var/log/learnguard /var/lib/learnguard
chown -R 10001:10001 "${DATA_ROOT}/oulad" "${DATA_ROOT}/artifacts"

log "6/8 systemd timers (ML batch weekly, DB backup daily)"
systemctl daemon-reload
for t in learnguard-ml-batch.timer learnguard-db-backup.timer; do
  if [[ -f "/etc/systemd/system/${t}" ]]; then systemctl enable --now "${t}" >/dev/null; else log "WARN: ${t} not found (cloud-init write_files missing)"; fi
done

log "7/8 sudoers for Run Command (ocarun -> lgops only)"
if [[ ! -f /etc/sudoers.d/90-ocarun-lgops ]]; then
  echo 'ocarun ALL=(lgops) NOPASSWD: /bin/bash' > /etc/sudoers.d/90-ocarun-lgops
  chmod 0440 /etc/sudoers.d/90-ocarun-lgops
fi
visudo -c >/dev/null

log "8/8 verification"
printf 'swap      : %s\n' "$(swapon --show=SIZE --noheadings | head -1)"
printf 'docker    : %s\n' "$(docker --version)"
printf 'compose   : %s\n' "$(docker compose version --short)"
printf 'ufw       : %s\n' "$(ufw status | head -1)"
printf 'iptables  : %s\n' "$(iptables -S INPUT | head -1)"
printf 'data vol  : %s\n' "$(df -h "${DATA_ROOT}" | tail -1 | awk '{print $2" total, "$4" free"}')"
log "OK. VM is ready for the pipeline."
