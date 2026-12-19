#!/usr/bin/env bash
# On a dedicated ARM64 EC2 host, run from a persistent, trusted checkout:
# sudo PUBLIC_DOMAIN=research.example.org bash deploy/aws/ec2-bootstrap.sh
set -euo pipefail
[[ $EUID == 0 && $(uname -m) == aarch64 ]] || { echo 'Requires root on ARM64' >&2; exit 1; }
repo=$(cd "$(dirname "$0")/../.." && pwd -P)
[[ $repo =~ ^/[a-zA-Z0-9_./-]+$ && -f $repo/deploy/compose.yaml ]] || exit 1
domain=${PUBLIC_DOMAIN:-}
if [[ -n $domain && ! $domain =~ ^([a-zA-Z0-9-]+\.)+[a-zA-Z]{2,63}$ ]]; then
    echo 'PUBLIC_DOMAIN must be a DNS name without a scheme or port' >&2
    exit 1
fi

# Amazon Linux ships Docker separately from the Compose CLI plugin.
install_plugin() {
    local name=$1 asset=$3 url="https://github.com/docker/$1/releases/download/$2"
    local temp
    temp=$(mktemp -d)
    (
        cd "$temp"
        curl -fsSL --retry 3 "$url/$asset" -o "$asset"
        curl -fsSL --retry 3 "$url/checksums.txt" -o checksums.txt
        awk -v file="$asset" '$2 == file || $2 == "*" file' checksums.txt | sha256sum -c -
        install -Dm755 "$asset" "/usr/local/lib/docker/cli-plugins/docker-$name"
    )
    rm -f "$temp/$asset" "$temp/checksums.txt"
    rmdir "$temp"
}

. /etc/os-release
case "$ID:$VERSION_ID" in
    ubuntu:24.04)
        export DEBIAN_FRONTEND=noninteractive
        apt-get update
        apt-get install -y docker.io docker-compose-v2 docker-buildx python3 snapd
        export PATH="$PATH:/snap/bin"
        if ! command -v aws >/dev/null; then
            systemctl enable --now snapd.socket
            snap install aws-cli --classic
        fi
        ;;
    amzn:2023)
        dnf install -y docker awscli-2 python3
        if ! docker compose version >/dev/null 2>&1; then
            install_plugin compose v2.39.4 docker-compose-linux-aarch64
        fi
        if ! docker buildx version >/dev/null 2>&1; then
            install_plugin buildx v0.25.0 buildx-v0.25.0.linux-arm64
        fi
        ;;
    *) echo 'Expected Ubuntu 24.04 or Amazon Linux 2023' >&2; exit 1 ;;
esac
aws --version
docker compose version
systemctl enable --now docker

# Use allocated blocks on both ext4 and XFS. Never reformat an existing file.
swap=/var/lib/stockmarketagent.swap
if [[ ! -e $swap ]]; then
    (umask 077; dd if=/dev/zero of="$swap" bs=1M count=2048 status=none)
    mkswap "$swap"
fi
[[ -f $swap && ! -L $swap && $(stat -c %s "$swap") == 2147483648 ]] || exit 1
chmod 600 "$swap"
if ! swapon --show=NAME --noheadings | grep -Fxq "$swap"; then
    swapon "$swap"
fi
if ! grep -qE '^/var/lib/stockmarketagent\.swap[[:space:]]' /etc/fstab; then
    printf '%s none swap sw 0 0\n' "$swap" >> /etc/fstab
fi

# Only locally generated material persists on EBS. Use the EC2 instance role
# for SSM each boot. Never pass parameter values through shell arguments.
install -d -m 755 /usr/local/libexec
cat > /usr/local/libexec/stockmarketagent-secrets.py <<'PY'
import ipaddress
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import urllib.request

os.umask(0o077)
state = Path("/var/lib/stockmarketagent/local.json")
runtime = Path("/run/stockmarketagent/runtime.env")


def publish(path, text):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(text)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def public_ipv4():
    base = "http://169.254.169.254/latest/"
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(base + "api/token", method="PUT",
        headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
    with client.open(request, timeout=5) as response:
        token = response.read().decode()
    request = urllib.request.Request(base + "meta-data/public-ipv4",
        headers={"X-aws-ec2-metadata-token": token})
    with client.open(request, timeout=5) as response:
        return str(ipaddress.IPv4Address(response.read().decode().strip()))


names = {
    "/stockmarketagent/v3/openai-api-key": "OPENAI_API_KEY",
    "/stockmarketagent/v3/admin-master-key": "V3_ADMIN_MASTER_KEY",
    "/stockmarketagent/v3/auth-signing-secret": "V3_AUTH_SIGNING_SECRET",
}
result = subprocess.run(
    ["aws", "ssm", "get-parameters", "--region", "ap-northeast-1", "--with-decryption",
     "--names", *names, "--output", "json"], check=True, stdout=subprocess.PIPE,
    timeout=120,
)
values = {names[item["Name"]]: item["Value"] for item in json.loads(result.stdout)["Parameters"]}
if set(values) != set(names.values()) or any(not v.strip() for v in values.values()):
    raise SystemExit("Incomplete SSM parameters")
if len(values["V3_ADMIN_MASTER_KEY"].strip()) < 16 or len(values["V3_AUTH_SIGNING_SECRET"].strip()) < 32:
    raise SystemExit("Invalid access-key settings")

# Keep optional SEC access independent of the required parameters and their IAM grants.
values["SEC_EDGAR_USER_AGENT"] = ""
try:
    agent = subprocess.run(
        ["aws", "ssm", "get-parameters", "--region", "ap-northeast-1", "--with-decryption",
         "--names", "/stockmarketagent/v3/sec-edgar-user-agent", "--output", "json"],
        check=True, capture_output=True, timeout=15,
    )
except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
    print("Optional SEC configuration unavailable. SEC collection disabled.")
else:
    parameters = json.loads(agent.stdout)["Parameters"]
    if parameters:
        values["SEC_EDGAR_USER_AGENT"] = parameters[0]["Value"].strip()

# Keep optional US EOD market price enablement fail-closed by default and independent of required parameters.
values["V3_DEV_MARKET_PRICE_ENABLED"] = ""
try:
    market_price = subprocess.run(
        ["aws", "ssm", "get-parameters", "--region", "ap-northeast-1", "--with-decryption",
         "--names", "/stockmarketagent/v3/dev-market-price-enabled", "--output", "json"],
        check=True, capture_output=True, timeout=15,
    )
except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
    print("Optional US EOD market price configuration unavailable. US EOD collection disabled.")
else:
    parameters = json.loads(market_price.stdout)["Parameters"]
    if parameters:
        values["V3_DEV_MARKET_PRICE_ENABLED"] = parameters[0]["Value"].strip()

domain = os.environ.get("PUBLIC_DOMAIN") or public_ipv4().replace(".", "-") + ".sslip.io"
values["PUBLIC_DOMAIN"] = domain
values["WEB_ORIGIN"] = "https://" + domain
if not state.exists():
    publish(state, json.dumps({
        "POSTGRES_PASSWORD": secrets.token_hex(32),
        "MINIO_ACCESS_KEY": secrets.token_hex(10),
        "MINIO_SECRET_KEY": secrets.token_hex(20),
    }))
local = json.loads(state.read_text())
for key in ("POSTGRES_PASSWORD", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY"):
    values[key] = local[key]
values["DATABASE_URL"] = (
    "postgresql+asyncpg://stock_assistant:" + values["POSTGRES_PASSWORD"]
    + "@postgres:5432/stock_assistant"
)
# Compose expands dollar signs in double-quoted values.
if any(any(c in value for c in "\0\r\n") for value in values.values()):
    raise SystemExit("Expected single-line settings")
publish(runtime, "".join(
    key + "=" + json.dumps(value.replace("$", "$$"), ensure_ascii=False) + "\n"
    for key, value in values.items()
))
PY

cat > /etc/systemd/system/stockmarketagent-secrets.service <<UNIT
[Unit]
Description=Prepare StockMarketAgent runtime settings
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
RuntimeDirectory=stockmarketagent
RuntimeDirectoryMode=0700
StateDirectory=stockmarketagent
StateDirectoryMode=0700
UMask=0077
Environment=PUBLIC_DOMAIN=$domain
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/snap/bin
Environment=AWS_PAGER= AWS_MAX_ATTEMPTS=6
Environment=AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null
ExecStart=/usr/bin/python3 -I /usr/local/libexec/stockmarketagent-secrets.py
TimeoutStartSec=180

[Install]
WantedBy=multi-user.target
UNIT

compose="/usr/bin/docker compose --env-file /run/stockmarketagent/runtime.env -p sma_cloud -f deploy/compose.yaml -f deploy/compose.cloud.yaml"
cat > /etc/systemd/system/stockmarketagent.service <<UNIT
[Unit]
Description=StockMarketAgent cloud stack
Requires=docker.service stockmarketagent-secrets.service
After=docker.service stockmarketagent-secrets.service
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=$repo
Environment=COMPOSE_DISABLE_ENV_FILE=1 COMPOSE_PARALLEL_LIMIT=1
ExecStartPre=$compose config --quiet
ExecStartPre=$compose stop caddy web api worker scheduler
ExecStart=$compose up -d --build --wait
ExecStop=$compose stop
TimeoutStartSec=45min
TimeoutStopSec=180

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable stockmarketagent-secrets.service stockmarketagent.service
systemctl restart stockmarketagent-secrets.service stockmarketagent.service
