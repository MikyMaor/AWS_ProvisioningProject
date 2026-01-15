#!/bin/bash
set -euxo pipefail
exec > >(tee -a /var/log/platform-userdata.log) 2>&1

echo "[userdata] start"

yum update -y
yum install -y python3 python3-pip awscli curl

python3 -m pip install --upgrade pip
python3 -m pip install --no-cache-dir boto3 botocore

mkdir -p /opt

echo "[userdata] downloading app.py from s3://__ASSET_BUCKET__/app/app.py"

# Download app.py from S3 (retry because IAM/DNS can take a moment)
ok=0
for i in {1..20}; do
  if aws s3 cp "s3://__ASSET_BUCKET__/app/app.py" /opt/app.py; then
    ok=1
    break
  fi
  echo "[userdata] retry s3 download ($i)..."
  sleep 5
done

if [ "$ok" -ne 1 ]; then
  echo "FATAL: failed to download /opt/app.py from S3 after retries"
  exit 1
fi

# sanity: file not empty
if [ ! -s /opt/app.py ]; then
  echo "FATAL: /opt/app.py is empty"
  ls -la /opt || true
  exit 1
fi

echo "[userdata] app.py downloaded, running syntax check"
python3 -m py_compile /opt/app.py || { echo "FATAL: app.py syntax error"; exit 1; }

echo "[userdata] writing systemd unit"
cat >/etc/systemd/system/platform-app.service <<'UNIT'
[Unit]
Description=Michael AWS Project App
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment=APP_PORT=80
Environment=AWS_REGION=__REGION__
Environment=ASG_NAME=__ASG_NAME__
Environment=TG_ARN=__TG_ARN__
Environment=ASSET_BUCKET=__ASSET_BUCKET__
Environment=ADMIN_TOKEN=__ADMIN_TOKEN__
ExecStart=/usr/bin/python3 /opt/app.py
Restart=always
RestartSec=2
StandardOutput=append:/var/log/platform-app.log
StandardError=append:/var/log/platform-app.log

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable platform-app
systemctl restart platform-app

echo "[userdata] waiting for service..."
sleep 2

# make sure the service is actually running
if ! systemctl is-active --quiet platform-app; then
  echo "FATAL: platform-app is not active"
  systemctl status platform-app --no-pager || true
  journalctl -u platform-app --no-pager | tail -n 200 || true
  exit 1
fi

# quick local health verification (helps catch issues early)
echo "[userdata] checking local health"
if ! curl -fsS http://127.0.0.1/health >/dev/null; then
  echo "FATAL: local /health failed"
  systemctl status platform-app --no-pager || true
  journalctl -u platform-app --no-pager | tail -n 200 || true
  exit 1
fi

echo "[userdata] complete: app is healthy locally."
