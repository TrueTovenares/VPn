#!/bin/bash
# Идемпотентно применяет policy-routing для клиентов awg0:
#   * ip rule 400: from 10.8.0.0/24 lookup awg_foreign
#   * default dev awg1 в таблице 100 (весь не-RU трафик — в туннель)
#   * пинок DNS 1.1.1.1/8.8.8.8 на awg1 (для самого роутера)
# Запускается из awg-rules.service при старте и при перезапуске awg0/awg1
# (PartOf), поэтому после рестарта туннеля маршруты восстанавливаются сами.
# Возвращает 0 только если итоговое состояние проверено.

set -u
GATEWAY="${GATEWAY:-192.168.89.1}"
WAN_IF="${WAN_IF:-eth0}"
TABLE="${TABLE:-100}"
TABLE_NAME="${TABLE_NAME:-awg_foreign}"
TUN="${TUN:-awg1}"

log() { logger -t awg-rules "$*" 2>/dev/null || true; }
fail=0

# 1. Правило: ровно одно, с приоритетом 400. Если оно уже есть, не трогаем —
# удалять и добавлять заново значит на мгновение пустить клиентов напрямую.
rule_count() {
    ip rule show | grep -c "from 10.8.0.0/24 lookup ${TABLE_NAME}"
}
n="$(rule_count)"
if [ "$n" -eq 0 ]; then
    if ! ip rule add from 10.8.0.0/24 lookup "$TABLE_NAME" priority 400; then
        log "не удалось добавить ip rule 400"
        fail=1
    fi
elif [ "$n" -gt 1 ]; then
    # Дубли: оставляем одно правило, остальные удаляем.
    for _ in $(seq 1 $((n - 1))); do
        ip rule del from 10.8.0.0/24 lookup "$TABLE_NAME" 2>/dev/null || break
    done
    log "удалены дубли ip rule (было $n)"
fi

# 2. Default в таблицу 100 — только когда туннель реально существует.
#    Резервный blackhole с большей метрикой: если awg-quick down/упал и dev-
#    маршрут исчез, трафик клиентов НЕ проваливается напрямую в eth0 (утечка
#    мимо VPN), а отбрасывается до восстановления туннеля.
if ip link show "$TUN" >/dev/null 2>&1; then
    ip route replace default dev "$TUN" metric 0 table "$TABLE" || { log "default $TUN в таблицу $TABLE не добавлен"; fail=1; }
    ip route replace 1.1.1.1/32 dev "$TUN" || fail=1
    ip route replace 8.8.8.8/32 dev "$TUN" || fail=1
else
    log "интерфейс $TUN отсутствует — только blackhole (fail-closed), без выхода напрямую"
fi
ip route replace blackhole default metric 1024 table "$TABLE" \
    || { log "blackhole default в таблицу $TABLE не добавлен"; fail=1; }

# 3. Yandex DNS напрямую через домашний шлюз (исторический пинок).
ip route replace 77.88.8.8/32 via "$GATEWAY" dev "$WAN_IF" || true

# 4. Проверка результата.
ip rule show | grep -q "lookup ${TABLE_NAME}" || { log "проверка: ip rule отсутствует"; fail=1; }
if ip link show "$TUN" >/dev/null 2>&1 \
   && ! ip route show table "$TABLE" | grep -q "^default dev ${TUN}"; then
    log "проверка: default dev $TUN отсутствует в таблице $TABLE"
    fail=1
fi
ip route show table "$TABLE" | grep -q '^blackhole default' \
    || { log "проверка: blackhole default отсутствует"; fail=1; }

[ "$fail" -eq 0 ] && log "правила применены: rule 400, default dev $TUN в table $TABLE"
exit "$fail"
