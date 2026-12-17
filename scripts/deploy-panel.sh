#!/bin/bash
# Безопасное обновление панели: бэкап -> проверка синтаксиса -> установка -> рестарт.
# Запускать от root:
#   sudo bash scripts/deploy-panel.sh panel
# В каталоге panel должны лежать app.py и пакет awgweb/.
set -euo pipefail

SRC="${1:-panel}"
PANEL_USER="${PANEL_USER:-root}"
PANEL_PORT="${PANEL_PORT:-51821}"

# Каталог и логин панели по умолчанию берём из установленного systemd-юнита:
# так скрипт работает и для нестандартного пути/логина без правок в репозитории.
UNIT_FILE=/etc/systemd/system/awg-web.service
if [ -z "${PANEL_DIR:-}" ] && [ -r "$UNIT_FILE" ]; then
    PANEL_DIR="$(sed -n 's/^WorkingDirectory=//p' "$UNIT_FILE" | head -n 1 || true)"
fi
PANEL_DIR="${PANEL_DIR:-/opt/awg-web}"
if [ -z "${WEB_USER:-}" ] && [ -r "$UNIT_FILE" ]; then
    WEB_USER="$(sed -n 's/^Environment=WEB_USER=//p' "$UNIT_FILE" | head -n 1 | tr -d '"' || true)"
fi
WEB_USER="${WEB_USER:-admin}"
DEST="$PANEL_DIR/app.py"
TS="$(date +%Y%m%d-%H%M%S)"

if [ "$(id -u)" -ne 0 ]; then
    echo "Ошибка: запускать от root (sudo)" >&2
    exit 1
fi

if [ -d "$SRC" ]; then
    APP_SRC="$SRC/app.py"
    PKG_SRC="$SRC/awgweb"
else
    APP_SRC="$SRC"
    PKG_SRC="$(dirname "$SRC")/awgweb"
fi

if [ ! -f "$APP_SRC" ]; then
    echo "Ошибка: нет файла $APP_SRC" >&2
    exit 1
fi
if [ ! -d "$PKG_SRC" ]; then
    echo "Ошибка: нет пакета $PKG_SRC (нужен каталог panel целиком)" >&2
    exit 1
fi

python3 -m py_compile "$APP_SRC"
TMP_TARGETS="$(mktemp -d)"
trap 'rm -rf "$TMP_TARGETS"' EXIT
python3 - "$PKG_SRC" "$TMP_TARGETS" <<'PY'
import pathlib, py_compile, sys
src, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
for index, path in enumerate(sorted(src.rglob("*.py"))):
    py_compile.compile(str(path), cfile=str(out / f"mod{index}.pyc"), doraise=True)
PY
echo "syntax OK: $APP_SRC + $PKG_SRC"

if [ -f "$DEST" ]; then
    cp -a "$DEST" "$DEST.bak.$TS"
    echo "backup: $DEST.bak.$TS"
fi
if [ -d "$PANEL_DIR/awgweb" ]; then
    cp -a "$PANEL_DIR/awgweb" "$PANEL_DIR/awgweb.bak.$TS"
    echo "backup: $PANEL_DIR/awgweb.bak.$TS"
fi

install -m 0600 -o "$PANEL_USER" -g "$PANEL_USER" "$APP_SRC" "$DEST"
rm -rf "$PANEL_DIR/awgweb"
cp -a "$PKG_SRC" "$PANEL_DIR/awgweb"
find "$PANEL_DIR/awgweb" -name '__pycache__' -type d -prune -exec rm -rf {} +
chown -R "$PANEL_USER:$PANEL_USER" "$PANEL_DIR/awgweb"
find "$PANEL_DIR/awgweb" -type d -exec chmod 0700 {} +
find "$PANEL_DIR/awgweb" -type f -exec chmod 0600 {} +
systemctl restart awg-web.service
sleep 2

BASE="https://127.0.0.1:${PANEL_PORT}"
CODE_NOAUTH="$(curl -sk -o /dev/null -w '%{http_code}' "$BASE/" || true)"
PASS="$(cat "$PANEL_DIR/web.pass" 2>/dev/null || true)"
CODE_AUTH=""
if [ -n "$PASS" ]; then
    CODE_AUTH="$(curl -sk -u "$WEB_USER:$PASS" -o /dev/null -w '%{http_code}' "$BASE/" || true)"
fi

if systemctl is-active --quiet awg-web.service \
   && [ "$CODE_NOAUTH" = "401" ] \
   && { [ -z "$PASS" ] || [ "$CODE_AUTH" = "200" ]; }; then
    echo "OK: панель обновлена и запущена (401 без пароля, 200 с паролем)"
else
    echo "FAILED: панель не отвечает как ожидалось (noauth=$CODE_NOAUTH auth=$CODE_AUTH), откатываю бэкап" >&2
    journalctl -u awg-web.service -n 30 --no-pager >&2 || true
    if [ -f "$DEST.bak.$TS" ]; then
        cp -a "$DEST.bak.$TS" "$DEST"
    fi
    if [ -d "$PANEL_DIR/awgweb.bak.$TS" ]; then
        rm -rf "$PANEL_DIR/awgweb"
        cp -a "$PANEL_DIR/awgweb.bak.$TS" "$PANEL_DIR/awgweb"
    fi
    systemctl restart awg-web.service || true
    exit 1
fi
