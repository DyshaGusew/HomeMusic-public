"""Generate settings for a fresh HomeMusic installation with an existing Caddy."""
import argparse
import base64
import os
import re
import secrets
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("music_root", type=Path, help="Absolute path of a writable directory on the music disk")
parser.add_argument("domain", help="Base domain for music. and navidrome.")
parser.add_argument("--analysis", choices=["off", "cpu"], default="off")
args = parser.parse_args()
root = args.music_root
domain = args.domain.lower()
if not root.is_absolute() or not root.is_dir() or not re.fullmatch(r"/[\w./-]+", str(root)):
    parser.error("Choose an existing absolute directory without spaces or special characters")
if not re.fullmatch(r"(?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,}", domain):
    parser.error("Expected a base domain without a URL scheme")
os.chdir(Path(__file__).resolve().parents[1])
if any(Path(name).exists() for name in (".env", "config.yaml", "Caddyfile.home")):
    parser.error("Already configured. Keep the existing .env, config.yaml and Caddyfile.home.")
for folder in ("library", "staging", ".trash", ".backups/navidrome"):
    (root / folder).mkdir(parents=True, exist_ok=True)

settings = {
    "MUSIC_ROOT": str(root.resolve()),
    "DOWNLOAD_AS_AAC": "false",
    "PUBLIC_MUSIC_URL": f"https://navidrome.{domain}",
    "PUBLIC_HUB_URL": f"https://music.{domain}",
    "ND_PASSWORDENCRYPTIONKEY": secrets.token_hex(16),
    "NAVIDROME_ADMIN_PASSWORD": secrets.token_hex(20),
    "HUB_SECRET_KEY": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
    "EMBEDDER_URL": "" if args.analysis == "off" else "http://embedder:8090",
    "EMBEDDER_TOKEN": secrets.token_hex(32),
}
profile = "home" if args.analysis == "off" else "night"
env = f"COMPOSE_FILE=docker-compose.prod.yml:docker-compose.{profile}.yml"
env += "\nEMBEDDER_HOURS=01-06\n"
for line in Path(".env.vps.example").read_text().splitlines():
    key = line.partition("=")[0]
    env += (f"{key}={settings[key]}" if key in settings else line) + "\n"
cfg = Path("config.example.yaml").read_text().replace("  workers: 3", "  workers: 4")
cfg = cfg.replace("  max_parallel: 2", "  max_parallel: 3")
caddy = Path("Caddyfile").read_text().split("music.example.com", 1)[1]
caddy = f"navidrome.{domain}" + caddy.replace("hub.example.com", f"music.{domain}")
os.umask(0o077)
for name, content in ((".env", env), ("config.yaml", cfg), ("Caddyfile.home", caddy)):
    with Path(name).open("x") as f:
        f.write(content)
print("Created .env, config.yaml and Caddyfile.home. Create the Navidrome admin over SSH before publishing.")
