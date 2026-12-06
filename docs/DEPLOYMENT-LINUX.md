# Linux VPS deployment

This guide runs HomeMusic on one Linux server. The Windows/WSL2 reverse-SSH topology remains documented in the main README; this deployment does not use `gateway/tunnel` and does not require a home PC.

## Manual setup on a small VPS

Use [`docker-compose.lite.yml`](../docker-compose.lite.yml) with the production file if Docker is already installed
and TCP 443 is occupied. This starts Hub, Navidrome, the YouTube token helper and Caddy. The browser player,
Yandex Music imports, search, uploads and file management work with this stack. Audio similarity from Embedder
is disabled. Caddy uses TCP 80 for certificates and TCP 8443 for HTTPS.

Create public DNS A records for the Hub and Navidrome hostnames pointing at the VPS. Make TCP 80 and 8443
reachable through the provider firewall. From the repository on your computer, copy the source over SSH:

```bash
SSH_TARGET=dysha@VPS_IP
/usr/bin/ssh -F "$HOME/.ssh/config" -T "$SSH_TARGET" 'mkdir -p "$HOME/homemusic-app"'
tar --exclude=node_modules --exclude=.venv --exclude=__pycache__ --exclude=.env \
  --exclude=hub/data --exclude=hub/app/static --exclude=web/dist -czf - \
  .dockerignore .env.lite.example .env.vps.example config.example.yaml docker-compose.prod.yml \
  docker-compose.lite.yml Caddyfile.lite hub web navidrome \
  | /usr/bin/ssh -F "$HOME/.ssh/config" -T "$SSH_TARGET" 'tar -xzf - -C "$HOME/homemusic-app"'
```

Replace `VPS_IP` with the public address used for your working SSH connection. If that connection requires
a specific identity file, use its `-i` option for these commands and for the tunnel below.

On the VPS, use Compose 2.24.4 or later and prepare the configuration:

If `sudo docker compose version` fails on an x86-64 VPS with Docker already running, install just the Compose
CLI plugin. This can be done while the existing containers are running:

```bash
compose_bin=$(mktemp)
curl -fL https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-x86_64 -o "$compose_bin" &&
  printf '%s  %s\n' dba9d98e1ba5bfe11d88c99b9bd32fc4a0624a30fafe68eea34d61a3e42fd372 "$compose_bin" |
  sha256sum -c - &&
  sudo install -D -m 755 "$compose_bin" /usr/local/lib/docker/cli-plugins/docker-compose
sudo docker compose version
```

```bash
cd ~/homemusic-app
sudo docker compose version
sudo install -d -m 0755 /srv/homemusic/{library,staging,.trash,.backups/navidrome}
umask 077
test -e .env || cp .env.lite.example .env
test -e config.yaml || cp config.example.yaml config.yaml
nano .env
```

Set the two `CADDY_*_HOST` values to your DNS hostnames and the two `PUBLIC_*_URL` values to the corresponding
`https://hostname:8443` URLs. Replace the three `CHANGE_ME_…` values. Generate separate values for
`NAVIDROME_ADMIN_PASSWORD` and `ND_PASSWORDENCRYPTIONKEY` with `openssl rand -hex 32`. Generate
`HUB_SECRET_KEY` with:

```bash
python3 -c 'import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())'
```

Keep `DOWNLOAD_AS_AAC=true` for compact music storage. On a one-core VPS, set `jobs.workers: 2` in
`config.yaml` so an import leaves a worker available for interactive jobs. Define a shortcut for the current
shell, validate the configuration and start Navidrome on loopback:

```bash
hmc() { sudo docker compose -f docker-compose.prod.yml -f docker-compose.lite.yml "$@"; }
hmc config --quiet
hmc up -d --no-build navidrome
```

From your computer, keep `/usr/bin/ssh -F "$HOME/.ssh/config" -NL 14533:127.0.0.1:4533 dysha@VPS_IP` running
in a separate terminal.
Open `http://127.0.0.1:14533` and create the Navidrome administrator using the username and password in `.env`.
Then build and start the compact stack on the VPS:

```bash
hmc --parallel 1 build hub
hmc up -d --no-build --wait --wait-timeout 240
hmc ps
curl -fsS http://127.0.0.1:8080/healthz
```

Open the configured `PUBLIC_HUB_URL` and sign in with the Navidrome credentials. For HTTPS diagnostics,
run `hmc logs --tail=50 caddy`. To update manually, copy the source again and repeat the build and up commands.
The server's `.env`, configured `config.yaml`, music directory and Docker volumes persist across updates.

## Requirements

- Ubuntu 24.04 LTS
- Docker Engine and the Compose plugin
- 2 vCPU, 8 GiB RAM, and at least 80 GiB disk for a small library with the CPU audio embedder
- 4 GiB swap for the CPU embedder
- Two DNS A records pointing to the VPS:
  - `music.example.com` for Navidrome/Subsonic clients
  - `hub.example.com` for the PWA/Hub
- TCP ports 22, 80, and 443 available. Do not publish 4533 or 8080 publicly.

The embedder is optional. Without it, mixes, taste, history, statistics, and the wave still work, but audio-similarity scoring and sound facets are unavailable. On a 4 GiB VPS set `EMBEDDER_URL=` and use the stack without the model.

## Automated setup

The bootstrap is deliberately interactive. It does not alter UFW rules, overwrite an existing `.env`, or replace an operator-managed Caddyfile. Run it as root after DNS has propagated:

```bash
curl -fsSL https://raw.githubusercontent.com/OWNER/REPOSITORY/main/scripts/bootstrap-vps.sh -o /root/bootstrap-vps.sh
chmod 700 /root/bootstrap-vps.sh
/root/bootstrap-vps.sh
```

The script asks for the two hostnames and the HTTPS URL of the fork. It then installs Docker and Caddy, creates `/srv/homemusic-app` and `/srv/homemusic`, creates a 4 GiB swapfile if needed, generates fresh secrets, validates Compose, builds the images, and enables `homemusic.service`.

Do not execute a downloaded script without reviewing or pinning its source. For a fork, replace `OWNER/REPOSITORY` and use a release tag or commit URL when possible.

After it finishes:

```bash
cd /srv/homemusic-app
docker compose -f docker-compose.prod.yml ps
curl -f http://127.0.0.1:8080/healthz
systemctl is-enabled homemusic.service
```

The script prints the generated Navidrome admin password once. Save it securely. The first Navidrome administrator is still created through the Navidrome web UI; use the same username and password as `NAVIDROME_ADMIN_USER` and `NAVIDROME_ADMIN_PASSWORD` in `.env`.

Configure firewall rules only after confirming that a second SSH session can connect:

```bash
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable
ufw status verbose
```

## Manual setup

Clone the fork into the path expected by the systemd unit and create the data directories:

```bash
mkdir -p /srv/homemusic-app
mkdir -p /srv/homemusic/{library,staging,.trash,.backups}
git clone https://github.com/OWNER/REPOSITORY.git /srv/homemusic-app
cd /srv/homemusic-app
cp .env.vps.example .env
cp config.example.yaml config.yaml
chmod 600 .env
```

Edit `.env` before starting:

```env
MUSIC_ROOT=/srv/homemusic
DOWNLOAD_AS_AAC=true
PUBLIC_MUSIC_URL=https://music.example.com
PUBLIC_HUB_URL=https://hub.example.com
ND_PASSWORDENCRYPTIONKEY=<stable random value>
NAVIDROME_ADMIN_USER=admin
NAVIDROME_ADMIN_PASSWORD=<strong password>
HUB_SECRET_KEY=<Fernet key from Fernet.generate_key()>
LASTFM_API_KEY=<optional Last.fm API key>
EMBEDDER_DEVICE=cpu
EMBEDDER_CPU_THREADS=2
EMBEDDER_DOWNLOADS=2
EMBEDDER_CLIP_BATCH=2
EMBEDDER_IDLE_UNLOAD_S=300
```

`HUB_SECRET_KEY` must be a valid Fernet key, not an arbitrary password:

```bash
python3 -c 'import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())'
```

The LLM variables may stay empty. LLM is not used for taste profiles, mixes, the wave, statistics, or audio similarity. `LASTFM_API_KEY` is optional but improves catalog-based recommendations. Navidrome scrobbling additionally uses `ND_LASTFM_APIKEY` and `ND_LASTFM_SECRET`, which are already wired into `docker-compose.prod.yml`.

`DOWNLOAD_AS_AAC=true` saves new provider downloads, including playlist imports, as AAC in `.m4a` at up to
160 kbps (about 4.8 MB for four minutes). AAC files already within that target can keep their audio unchanged.
Set it to `false` to keep source files in their original format. On an existing deployment, edit the server's
`.env` and recreate the Hub to apply the setting. It applies to new downloads. Existing library files and manual
uploads keep their original format.

Validate and start the stack:

```bash
docker compose -f docker-compose.prod.yml config --quiet
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml ps
```

Install Caddy after replacing the example hostnames in [`Caddyfile`](../Caddyfile):

```bash
cp Caddyfile /etc/caddy/Caddyfile
caddy validate --config /etc/caddy/Caddyfile
systemctl reload caddy
```

Install the boot unit:

```bash
cp homemusic.service /etc/systemd/system/homemusic.service
systemctl daemon-reload
systemctl enable --now homemusic.service
```

The containers bind their host ports to loopback only. Caddy serves HTTPS and obtains certificates automatically when DNS and ports 80/443 are correct.

## First login and library

1. Open the music hostname and create the first Navidrome administrator.
2. Use the same credentials in Hub at the Hub hostname.
3. Upload music through Hub or copy it to `/srv/homemusic/library` using SFTP/SCP.
4. Navidrome scans hourly; Hub also requests scans after imports.
5. The CPU embedder loads lazily. On a 2-vCPU VPS, keep imports, light-audio transcoding, and initial embedding from running at the same time.

Check the embedder without exposing its port:

```bash
docker compose -f docker-compose.prod.yml exec embedder python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8090/healthz').read().decode())"
```

`loaded: false` while idle is expected. A loaded CPU model reports `device: cpu` and `dim: 512`. The repository has no benchmark result for a particular VPS CPU; measure before promising processing time.

## Updates and backups

### Deploy from GitHub Actions

The [Production workflow](../.github/workflows/production.yml) tests pull requests targeting `prod`. Merging
`master` into `prod` triggers deployment after a fresh test run on the resulting commit. The VPS must already be
set up using this guide.

Create a `production` environment under **Settings → Environments** in the GitHub repository. Add these environment secrets:

| Secret | Value |
| --- | --- |
| `DEPLOY_HOST` | SSH hostname or IP of the VPS |
| `DEPLOY_USER` | SSH account with access to `/srv/homemusic-app`, its configuration files, and Docker |
| `DEPLOY_SSH_KEY` | Private key for a dedicated CI SSH keypair, with its public key in the account's `authorized_keys` |
| `DEPLOY_KNOWN_HOSTS` | The VPS host key line from a trusted `known_hosts` entry or verified against the server's host key |

For a nonstandard SSH port, add the environment variable `DEPLOY_PORT` in GitHub and use a `[hostname]:port`
entry in `DEPLOY_KNOWN_HOSTS`. The VPS checkout's `origin` must point to this fork and be readable by the SSH account.
The VPS SSH port must be reachable from the GitHub-hosted runner. If using a non-root account, give it access to
the existing checkout and configuration before enabling the workflow.

The workflow builds images before recreating the containers, using the existing `.env`, `config.yaml`, music
directory and Docker volumes. The containers may be briefly unavailable while they are recreated. For the result
and readiness checks, open **Actions → Production → Deploy to the VPS**. To retry the current `prod` commit,
rerun the workflow or use **Run workflow** and select `prod` once the workflow is also present on the default branch.

### Manual update

```bash
cd /srv/homemusic-app
(
  set -e
  flock -w 900 9
  git fetch origin refs/heads/prod
  git switch --no-overwrite-ignore --detach FETCH_HEAD
  docker compose -f docker-compose.prod.yml build
  docker compose -f docker-compose.prod.yml up -d --force-recreate --wait --wait-timeout 240
) 9>"$(git rev-parse --git-path homemusic-deploy.lock)"
```

Back up both the bind-mounted music data and Docker volumes. The Navidrome and Hub local backups are not protection against VPS disk loss. Store copies on another server or object storage. Never commit `.env`, music, cookies, or API keys.

The `embedder-models` volume contains downloaded model weights and can consume several gigabytes. Monitor disk and RAM:

```bash
df -h /
free -h
docker system df
docker compose -f docker-compose.prod.yml ps
```

## Troubleshooting

- `apt` returns 404: refresh or replace a stale Ubuntu mirror before installing Docker.
- Caddy certificate errors: verify both A records, TCP 80/443, and that no other service owns those ports.
- Hub login returns a Fernet error: regenerate `HUB_SECRET_KEY` with the command above and recreate Hub.
- Wave says there is nothing to start from: listen to tracks or choose seed artists; imported files alone do not create taste events.
- YouTube/Yandex warnings are provider/IP limitations. They are not required for local library playback, and may require a proxy or alternative source.
- CPU embedder causes memory pressure: set `EMBEDDER_URL=` and recreate the Hub, or move to a VPS with more RAM/GPU.
