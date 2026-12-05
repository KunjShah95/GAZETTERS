#!/usr/bin/env bash
# One-time VPS setup for the gazette service (Ubuntu 22.04 / 24.04, run as root).
#
#   1. Put the code on the server, e.g.  git clone <repo> /opt/gazetters
#      (code only — the CSV, databases and PDFs come from R2, not git).
#   2. Create /opt/gazetters/.env from .env.example: R2_* keys and a long random
#      GAZETTE_API_KEY (LRMS sends it as X-API-Key).
#   3. sudo DOMAIN=gazettes.example.com EMAIL=you@example.com bash deploy/setup_vps.sh
#
# Re-running is safe. Afterwards set in Vercel (LRMS):
#   GAZETTE_API_URL=https://$DOMAIN   GAZETTE_API_KEY=<same key>
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/gazetters}
APP_USER=${APP_USER:-gazette}
DOMAIN=${DOMAIN:-}
EMAIL=${EMAIL:-}

cd "$APP_DIR"
[ -f .env ] || { echo "Create $APP_DIR/.env first (see .env.example)"; exit 1; }
grep -q '^GAZETTE_API_KEY=.\+' .env || { echo "Set GAZETTE_API_KEY in .env (the service is public on the internet)"; exit 1; }

echo "== packages"
apt-get update -y
apt-get install -y python3 python3-venv python3-pip nginx sqlite3
[ -n "$DOMAIN" ] && apt-get install -y certbot python3-certbot-nginx

echo "== user + venv"
id "$APP_USER" >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
mkdir -p data/pdfs portal
chown -R "$APP_USER:$APP_USER" "$APP_DIR"

echo "== pull the index from R2"
sudo -u "$APP_USER" .venv/bin/python r2_store.py check
sudo -u "$APP_USER" .venv/bin/python r2_store.py pull-index

echo "== services"
for unit in gazette-portal.service gazette-monthly.service gazette-monthly.timer; do
  sed -e "s#@APP_DIR@#$APP_DIR#g" -e "s#@APP_USER@#$APP_USER#g" "deploy/$unit" > "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl enable --now gazette-portal.service gazette-monthly.timer
sleep 2
curl -fsS http://127.0.0.1:8000/health && echo

echo "== nginx"
sed -e "s#@DOMAIN@#${DOMAIN:-_}#g" deploy/nginx-gazettes.conf > /etc/nginx/sites-available/gazettes
ln -sf /etc/nginx/sites-available/gazettes /etc/nginx/sites-enabled/gazettes
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx
if [ -n "$DOMAIN" ]; then
  certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos ${EMAIL:+-m "$EMAIL"} --redirect
fi

echo
echo "Done. Portal: ${DOMAIN:+https://$DOMAIN}  Next monthly update:"
systemctl list-timers gazette-monthly.timer --no-pager
