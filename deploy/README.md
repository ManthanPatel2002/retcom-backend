# Production setup — Oracle Always Free VM + Cloudflare + Tailscale ($0/month)

Plan: workspace `docs/deploy/PLAN.md`. Day-2 operations (deploy, rollback, secrets, restore, logs): workspace
`docs/deploy/RUNBOOK.md`. **Paper trading only**: no broker order code exists, and CI enforces this.

Placeholders: `<domain>` = your domain, `app.<domain>` = the app address, `retcom-vm` = the VM's Tailscale name.
👤 = only you can do this step (account, card, password, DNS).

## 1. Accounts (all free)

1. 👤 **Oracle Cloud** (cloud.oracle.com → Start for free):
   - Pick home region **India West (Mumbai)** or **India South (Hyderabad)**. You can't change it later.
   - A card is needed for the identity check. Always Free resources are not charged.
   - Optional (plan F-D2): Billing → Upgrade to Pay As You Go, then Budgets → create a budget of ₹1 with an email alert.
2. 👤 **Cloudflare** (dash.cloudflare.com): add your domain on the **Free** plan, then change the nameservers at your
   registrar to the two Cloudflare gives you. Cloudflare imports your existing DNS records first; check them before switching.
3. 👤 **Tailscale** (login.tailscale.com, Personal plan): install it on your PC (`curl -fsSL https://tailscale.com/install.sh | sh`
   and `sudo tailscale up`).
4. (Optional) 👤 **UptimeRobot** (free): add an HTTPS monitor for `https://app.<domain>/api/health`.

## 2. Create the VM (👤 Oracle console)

Compute → Instances → Create:
- Image **Canonical Ubuntu 24.04**, shape **VM.Standard.A1.Flex**, **2 OCPU / 12 GB**. This is within Always Free.
  If you see "out of host capacity", retry later.
- Boot volume **100 GB** (Always Free allows 200 GB in total).
- Networking: default VCN with a public subnet and an assigned public IPv4. This is needed only until Tailscale is up.
- SSH key: paste the **public** key of your own admin key (`ssh-keygen -t ed25519 -f ~/.ssh/retcom_admin`).

## 3. Bootstrap (from your PC)

```bash
ssh -i ~/.ssh/retcom_admin ubuntu@<public-ip>
sudo git clone https://github.com/ManthanPatel2002/retcom-backend /tmp/rb   # or scp backend/deploy/vm-setup.sh
sudo bash /tmp/rb/deploy/vm-setup.sh
sudo tailscale up --hostname retcom-vm                 # open the printed link and approve the machine
```

Then 👤 in Oracle → VCN → Security List: **delete the ingress rule for port 22**. After that, SSH only works over
Tailscale (`ssh ubuntu@retcom-vm`).

## 4. Code (as user `retcom`, using read-only deploy keys)

```bash
sudo -iu retcom
for r in frontend backend stock-market; do ssh-keygen -t ed25519 -N '' -f ~/.ssh/deploy_$r -C "retcom-vm $r"; done
cat ~/.ssh/deploy_*.pub
```

👤 For each repo, add its key in GitHub → Settings → Deploy keys (**read-only**). Then:

```bash
cat >> ~/.ssh/config <<'EOF'
Host gh-frontend
  HostName github.com
  IdentityFile ~/.ssh/deploy_frontend
Host gh-backend
  HostName github.com
  IdentityFile ~/.ssh/deploy_backend
Host gh-stock-market
  HostName github.com
  IdentityFile ~/.ssh/deploy_stock-market
EOF
cd /opt/retcom
for r in frontend backend stock-market; do git clone git@gh-$r:ManthanPatel2002/retcom-$r.git $r; done
sudo cp /opt/retcom/backend/deploy/systemd/retcom-*.{service,timer} /etc/systemd/system/ && sudo systemctl daemon-reload
```

## 5. Secrets (👤 you type them; values are never printed or stored in git)

```bash
/opt/retcom/backend/deploy/make-secrets.sh
```

This generates the DB, Redis and JWT secrets, the advisor DB password and the Web Push VAPID pair. It then asks for:
- `PUBLIC_ORIGIN` (`https://app.<domain>`)
- the four Angel One keys
- optionally the OpenRouter key (AI advisor; leave it empty for plain summaries) and the BLS key

Backups: on your PC run `age-keygen -o ~/retcom-backup.key`. Keep that file safe and offline. Copy the printed public key
(`age1…`) into `/opt/retcom/secrets/backup-recipient.txt` on the VM. The VM can only encrypt backups, not read them.

Off-VM copy:
1. 👤 Oracle → Object Storage → create bucket `retcom-backups` (private).
2. Profile → Customer secret keys → generate a key.
3. On the VM, create `/opt/retcom/secrets/rclone.conf`:
   ```
   [oci]
   type = s3
   provider = Other
   access_key_id = <key id>
   secret_access_key = <secret>
   endpoint = https://<namespace>.compat.objectstorage.<region>.oraclecloud.com
   region = <region>
   ```
4. Run `chmod 600 /opt/retcom/secrets/rclone.conf`.

## 6. First start

```bash
/opt/retcom/backend/deploy/deploy.sh all          # build, migrations, roles, start, health check
docker compose -p retcom -f /opt/retcom/backend/docker-compose.prod.yml --env-file /opt/retcom/secrets/prod.env \
  exec api python -m retcom.auth create-user --email <you> --name <name>     # 👤 type your password
sudo systemctl enable --now retcom-sync-master.timer retcom-backtest.timer retcom-backup.timer retcom-prune.timer
/opt/retcom/backend/deploy/run-job.sh sync-master                            # first instrument master
```

Stop any local `md serve` on your PC first. Angel One allows one session at a time.

## 7. Cloudflare Tunnel and Access (👤 Cloudflare dashboard → Zero Trust)

1. **Networks → Tunnels → Create tunnel** (cloudflared) named `retcom`. Copy the install command that contains the token and run
   it on the VM (`sudo cloudflared service install <token>`).
2. Public hostname: `app.<domain>` → service `http://127.0.0.1:8080`. Cloudflare creates the DNS record itself.
3. **Access → Applications → Self-hosted**: domain `app.<domain>`, policy *Allow*, include *Emails* = your email.
   Login method: One-time PIN.
4. SSL/TLS: Edge certificates → Always Use HTTPS **on**, Minimum TLS **1.2**, HSTS **on** (no subdomains).
   Security → WAF → managed rules **on**. Rate limiting rule (1 free): path `/api/v1/auth/login`, 10 requests / 1 min / IP → block.

## 8. GitHub auto-deploy (👤 GitHub settings, in each of the 3 repos)

- **Secret `RETCOM_REPO_TOKEN`** (all repos): fine-grained PAT. Resource owner: you. Repositories: retcom-backend and
  retcom-stock-market. Permissions: **Contents: Read-only**. Expiry: 1 year.
- **Tailscale OAuth client**: Tailscale admin → Settings → OAuth clients, scope *Auth Keys: write*, tag `tag:ci`. First add the
  tag to the ACL policy file (`"tagOwners": {"tag:ci": ["autogroup:admin"]}`) and allow `tag:ci` to reach `retcom-vm:22` only.
  Save the client as `TS_OAUTH_CLIENT_ID` and `TS_OAUTH_SECRET` (environment **production**).
- **CI deploy key** (on the VM, user retcom): `ssh-keygen -t ed25519 -N '' -f ~/ci_deploy`, then add it to
  `~/.ssh/authorized_keys` as `command="/opt/retcom/backend/deploy/deploy-gate.sh",restrict <contents of ~/ci_deploy.pub>`.
  Save `~/ci_deploy` (private) as secret `DEPLOY_SSH_KEY`, then **delete it from the VM**.
  Save `ssh-keyscan retcom-vm` (run from your PC over Tailscale) as `DEPLOY_KNOWN_HOSTS`.
- **Variables** (environment production): `DEPLOY_HOST=retcom-vm`, `DEPLOY_ENABLED=true`.

## 9. Advisor agents on your PC (plan D3 a)

```bash
sudo tailscale serve --bg --tcp 5432 tcp://127.0.0.1:5432     # on the VM: Postgres reachable only inside your tailnet
grep ADVISOR_DB_PASSWORD /opt/retcom/secrets/prod.env           # on the VM; type it into your PC's stock-market/.env yourself
```

In your PC's `stock-market/.env`:
`ADVISOR_DATABASE_URL=postgresql+psycopg://advisor_agent:<password>@retcom-vm:5432/retcom`.
Then install the advisor timers from `stock-market/deploy/` as described there.
