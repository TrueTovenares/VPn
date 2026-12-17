#!/bin/bash
# Ночной бэкап конфигурации роутера. Запускается awg-backup.timer.
# Складывает в /var/backups/awg-router архив с конфигами AWG, клиентами,
# панелью, сертами, iptables, юнитами и скриптами. Хранит 14 последних.
# Вывоз с роутера: если есть /etc/awg-backup.env с RSYNC_TARGET=user@host:/path,
# архив копируется туда (по SSH-ключу, без пароля).

set -u
umask 077

DEST="${DEST:-/var/backups/awg-router}"
KEEP="${KEEP:-14}"
TS="$(date '+%Y%m%d-%H%M%S')"
UNIT_FILE=/etc/systemd/system/awg-web.service
if [ -z "${PANEL_DIR:-}" ] && [ -r "$UNIT_FILE" ]; then
    PANEL_DIR="$(sed -n 's/^WorkingDirectory=//p' "$UNIT_FILE" | head -n 1 || true)"
fi
PANEL_DIR="${PANEL_DIR:-/opt/awg-web}"

mkdir -p "$DEST"

# Консистентный снимок базы статистики (SQLite online backup): копировать
# файл базы вместе с WAL обычным способом нельзя — можно получить битую базу.
DB=/var/lib/awg-web/peers.db
SNAP="$DEST/.peers-db-snapshot"
rm -f "$SNAP"
if [ -f "$DB" ] && command -v python3 >/dev/null 2>&1; then
    python3 - "$DB" "$SNAP" <<'PY' || rm -f "$SNAP"
import sqlite3, sys
src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close()
src.close()
PY
fi
EXTRA=()
[ -f "$SNAP" ] && EXTRA=("${SNAP#/}")

tmp="$(mktemp "$DEST/.awg-router-$TS.XXXXXX")" || exit 1
trap 'rm -f "$tmp" "$SNAP"' EXIT

tar czf "$tmp" \
    --ignore-failed-read \
    --exclude='*.bak.*' --exclude='__pycache__' --exclude='*.pyc' \
    -C / \
    etc/amnezia/amneziawg \
    etc/iptables \
    etc/resolvconf.conf \
    etc/resolv.conf \
    etc/iproute2/rt_tables \
    etc/sysctl.d/99-amneziawg-security.conf \
    etc/systemd/system/awg-web.service \
    etc/systemd/system/awg-rules.service \
    etc/systemd/system/ru-routes.service \
    etc/systemd/system/ru-routes-refresh.service \
    etc/systemd/system/ru-routes-refresh.timer \
    etc/systemd/system/awg-healthcheck.service \
    etc/systemd/system/awg-healthcheck.timer \
    etc/systemd/system/awg-backup.service \
    etc/systemd/system/awg-backup.timer \
    etc/systemd/system/awg-http-redirect.service \
    etc/systemd/system/awg-quick@awg1.service.d \
    etc/systemd/system/amneziawg-ensure-module.service \
    etc/NetworkManager/conf.d \
    usr/local/bin/update-ru-routes.sh \
    usr/local/bin/awg-apply-rules.sh \
    usr/local/bin/awg-healthcheck.sh \
    usr/local/bin/awg-backup.sh \
    usr/local/bin/awg-http-redirect.py \
    "${PANEL_DIR#/}" \
    "${EXTRA[@]}"

mv -f "$tmp" "$DEST/awg-router-$TS.tgz"
chmod 0600 "$DEST/awg-router-$TS.tgz"
echo "backup: $DEST/awg-router-$TS.tgz ($(du -h "$DEST/awg-router-$TS.tgz" | cut -f1))"

# Ротация.
ls -1t "$DEST"/awg-router-*.tgz 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -f --

# Вывоз, если настроен.
if [ -f /etc/awg-backup.env ]; then
    # shellcheck disable=SC1091
    . /etc/awg-backup.env
    if [ -n "${RSYNC_TARGET:-}" ]; then
        rsync -a --timeout=60 "$DEST/awg-router-$TS.tgz" "$RSYNC_TARGET/" \
            && echo "offsite: $RSYNC_TARGET" \
            || echo "WARN: offsite copy failed ($RSYNC_TARGET)"
    fi
fi
