#!/bin/bash
# RU-маршруты для таблицы 100.
#
#   update-ru-routes.sh            — скачать список и применить diff (крон/панель)
#   update-ru-routes.sh --restore  — применить сохранённый список без сети (загрузка)
#
# Список хранится в /var/lib/ru-routes и переживает перезагрузку, поэтому
# маршруты восстанавливаются даже если DNS/туннель ещё не поднялись.
# При неудачном скачивании применяется последний удачный список (деградация,
# а не пустая таблица). Запускать от root.

set -u
export LC_ALL=C

MODE="update"
case "${1:-}" in
    ""|--update)  MODE="update" ;;
    --restore)    MODE="restore" ;;
    *) echo "usage: $0 [--restore|--update]" >&2; exit 64 ;;
esac

LOG_FILE="${LOG_FILE:-/var/log/ru-routes-update.log}"
TABLE="${TABLE:-100}"
GATEWAY="${GATEWAY:-192.168.89.1}"
WAN_IF="${WAN_IF:-eth0}"
STATE_DIR="${STATE_DIR:-/var/lib/ru-routes}"
RU_LIST="${RU_LIST:-$STATE_DIR/ru-aggregated.zone}"
RU_URL="${RU_URL:-https://www.ipdeny.com/ipblocks/data/aggregated/ru-aggregated.zone}"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S'): $*" >> "$LOG_FILE"; }
say() { log "$*"; echo "$*"; }

# Защита от одновременного запуска (крон + таймер + ручной запуск).
exec 9>/run/ru-routes-script.lock
if ! flock -n 9; then
    say "уже выполняется другой экземпляр — выходим"
    exit 0
fi

TMP="$(mktemp -d /tmp/ru-routes.XXXXXX)" || exit 1
trap 'rm -rf "$TMP"' EXIT

normalize() {
    sed -e 's/\r$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' "$1" \
        | grep -E '^[0-9]{1,3}(\.[0-9]{1,3}){3}/[0-9]{1,2}$' \
        | sort -u
}

mkdir -p "$STATE_DIR"
chmod 0755 "$STATE_DIR" 2>/dev/null || true

SOURCE="cache"
DEGRADED=0

if [ "$MODE" = "update" ]; then
    log "Starting RU routes update (download)"
    if curl -fsS --max-time 60 --retry 2 --retry-delay 2 "$RU_URL" -o "$TMP/raw" \
       && [ -s "$TMP/raw" ]; then
        normalize "$TMP/raw" > "$TMP/norm"
        if [ -s "$TMP/norm" ]; then
            SOURCE="download"
        else
            say "WARN: no valid networks in downloaded list — используем кэш"
            DEGRADED=1
        fi
    else
        say "WARN: download failed: $RU_URL — используем кэш"
        DEGRADED=1
    fi
else
    log "Restoring RU routes from cache"
fi

if [ "$SOURCE" = "cache" ]; then
    if [ ! -s "$RU_LIST" ]; then
        say "ERROR: нет сохранённого списка $RU_LIST — применять нечего"
        exit 1
    fi
    normalize "$RU_LIST" > "$TMP/norm"
    if [ ! -s "$TMP/norm" ]; then
        say "ERROR: сохранённый список $RU_LIST пуст или испорчен"
        exit 1
    fi
fi

TOTAL=$(wc -l < "$TMP/norm" | tr -d ' ')

# Текущие маршруты через LAN-шлюз в таблице 100.
ip route show table "$TABLE" 2>/dev/null \
    | awk -v gw="$GATEWAY" '{for (i = 1; i < NF; i++) if ($i == "via" && $(i+1) == gw) {print $1; break}}' \
    | grep -E '^[0-9]{1,3}(\.[0-9]{1,3}){3}/[0-9]{1,2}$' \
    | sort -u > "$TMP/cur"

comm -23 "$TMP/norm" "$TMP/cur" > "$TMP/add"
comm -13 "$TMP/norm" "$TMP/cur" > "$TMP/del"

ADD_N=$(wc -l < "$TMP/add" | tr -d ' ')
DEL_N=$(wc -l < "$TMP/del" | tr -d ' ')
UNCHANGED=$((TOTAL - ADD_N))

ADDED=0; ADD_FAIL=0; REMOVED=0; DEL_FAIL=0

# Много маршрутов сразу (первый запуск / восстановление) — пакетно, это в разы
# быстрее, чем 8 тысяч вызовов ip. Малое изменение — по одному, чтобы точно
# посчитать успехи и неудачи.
if [ "$ADD_N" -gt 200 ]; then
    awk -v gw="$GATEWAY" -v ifc="$WAN_IF" -v t="$TABLE" \
        '{print "route replace " $1 " via " gw " dev " ifc " table " t}' "$TMP/add" > "$TMP/batch"
    if ip -batch "$TMP/batch" 2> "$TMP/batch.err"; then
        ADDED=$ADD_N
    else
        ADD_FAIL=$ADD_N
        log "batch add errors: $(grep -c . "$TMP/batch.err" 2>/dev/null || echo '?')"
        head -3 "$TMP/batch.err" >> "$LOG_FILE" 2>/dev/null || true
    fi
else
    while IFS= read -r net; do
        [ -n "$net" ] || continue
        if ip route replace "$net" via "$GATEWAY" dev "$WAN_IF" table "$TABLE" 2>/dev/null; then
            ADDED=$((ADDED + 1))
        else
            ADD_FAIL=$((ADD_FAIL + 1))
        fi
    done < "$TMP/add"
fi

while IFS= read -r net; do
    [ -n "$net" ] || continue
    if ip route del "$net" table "$TABLE" 2>/dev/null; then
        REMOVED=$((REMOVED + 1))
    else
        DEL_FAIL=$((DEL_FAIL + 1))
    fi
done < "$TMP/del"

# Список сохраняем только после успешного скачивания и применения:
# mtime файла — это «список от» в панели.
if [ "$SOURCE" = "download" ]; then
    cp -f "$TMP/norm" "$RU_LIST.tmp" && chmod 0644 "$RU_LIST.tmp" \
        && mv -f "$RU_LIST.tmp" "$RU_LIST"
fi

FAILED=$((ADD_FAIL + DEL_FAIL))
log "Source: $SOURCE, networks: $TOTAL"
if [ "$DEGRADED" -eq 1 ]; then
    say "Added $ADDED RU routes, removed $REMOVED, unchanged $UNCHANGED, failed $FAILED (total $TOTAL, source=cache)"
else
    say "Added $ADDED RU routes, removed $REMOVED, unchanged $UNCHANGED, failed $FAILED (total $TOTAL)"
fi

if [ "$FAILED" -ne 0 ]; then
    exit 2
fi
exit 0
