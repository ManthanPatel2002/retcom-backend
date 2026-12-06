#!/usr/bin/env bash
# One-time, idempotent bootstrap of the Oracle Always Free Ubuntu 24.04 ARM VM. Run as root:
#   sudo bash vm-setup.sh
# Installs Docker, git, age, rclone, Tailscale, cloudflared; creates user "retcom", /opt/retcom (+ secrets, mode 700),
# swap, unattended security upgrades, SSH hardening, systemd timers. Opens NO inbound port.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run as root"; exit 1; }
export DEBIAN_FRONTEND=noninteractive
HOME_DIR=/opt/retcom

apt-get update -q
apt-get install -yq ca-certificates curl gnupg git age rclone jq unattended-upgrades docker.io docker-compose-v2 docker-buildx
systemctl enable --now docker

# Tailscale (official apt repo)
if ! command -v tailscale >/dev/null; then
  curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg -o /usr/share/keyrings/tailscale-archive-keyring.gpg
  curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.tailscale-keyring.list -o /etc/apt/sources.list.d/tailscale.list
  apt-get update -q && apt-get install -yq tailscale
fi
# cloudflared (official apt repo)
if ! command -v cloudflared >/dev/null; then
  mkdir -p --mode=0755 /usr/share/keyrings
  curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg -o /usr/share/keyrings/cloudflare-main.gpg
  echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main" \
    > /etc/apt/sources.list.d/cloudflared.list
  apt-get update -q && apt-get install -yq cloudflared
fi

# Service user and folders
id retcom >/dev/null 2>&1 || useradd --create-home --shell /bin/bash retcom
usermod -aG docker retcom
install -d -o retcom -g retcom -m 755 "$HOME_DIR"
install -d -o retcom -g retcom -m 700 "$HOME_DIR/secrets" "$HOME_DIR/backups"

# Swap (4 GB) as a safety net
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# Automatic security updates (no automatic reboot during market hours)
cat > /etc/apt/apt.conf.d/52retcom-unattended <<'CONF'
Unattended-Upgrade::Automatic-Reboot "true";
// 21:45 UTC = 03:15 IST: after the backup, far from market hours
Unattended-Upgrade::Automatic-Reboot-Time "21:45";
CONF
timedatectl set-timezone UTC   # store UTC; timers name Asia/Kolkata explicitly

# SSH: keys only
cat > /etc/ssh/sshd_config.d/60-retcom.conf <<'CONF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
X11Forwarding no
AllowAgentForwarding no
CONF
systemctl reload ssh || systemctl reload sshd || true

# Docker log limits for anything outside compose
[ -s /etc/docker/daemon.json ] || echo '{"log-driver":"json-file","log-opts":{"max-size":"10m","max-file":"5"}}' > /etc/docker/daemon.json

# Timers (installed now; enabled after the stack is up: systemctl enable --now retcom-{sync-master,backtest,backup,prune}.timer)
if [ -d "$HOME_DIR/backend/deploy/systemd" ]; then
  cp "$HOME_DIR"/backend/deploy/systemd/retcom-*.{service,timer} /etc/systemd/system/
  systemctl daemon-reload
fi
echo "vm-setup done. Next: tailscale up --ssh=false; then deploy/README.md step 'secrets'."
