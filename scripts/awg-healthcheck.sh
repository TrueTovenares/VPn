#!/bin/bash
# Проверка здоровья роутера. Запускается таймером раз в минуту.
#   * awg1: активный ping через туннель; если не проходит и handshake не
#     обновился после попытки -> перезапуск awg-quick@awg1 (кулдаун 10 мин)
#   * таблица 100: пропал default dev awg1 -> перезапуск awg-rules
#   * RU-маршруты: меньше 1000 -> восстановление из кэша
#   * панель: /healthz не 200 -> перезапуск awg-web
# Все действия пишутся в /var/log/awg-health.log (ротация 1 МБ).
# Алерт: если есть исполняемый /etc/awg-alert.sh, он вызывается с текстом.

set -u
LOG=/var/log/awg-health.log
STATE=/run/awg-health
PANEL_URL="https://127.0.0.1:51821/healthz"
HS_FRESH=150          # handshake моложе — туннель установлен
COOLDOWN="${COOLDOWN:-600}"
RU_MIN="${RU_MIN:-1000}"

mkdir -p "$STATE"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"; }

if [ -f "$LOG" ] && [ "$(stat -c %s "$LOG" 2>/dev/null || echo 0)" -gt 1048576 ]; then
    mv -f "$LOG" "$LOG.1"
fi

alert() {
    log "ALERT: $*"
    if [ -x /etc/awg-alert.sh ]; then
        /etc/awg-alert.sh "$*" >/dev/null 2>&1 || true
    fi
}

# Не чаще одного действия на компонент за COOLDOWN секунд.
cooled() {
    local f="$STATE/$1.last" now
    now=$(date +%s)
    if [ -f "$f" ] && [ $((now - $(cat "$f" 2>/dev/null || echo 0))) -lt "$COOLDOWN" ]; then
        return 1
    fi
    echo "$now" > "$f"
    return 0
}

hs_age() {
    local hs now
    hs=$(awg show awg1 latest-handshakes 2>/dev/null | awk '{print $2}' | sort -n | tail -1)
    now=$(date +%s)
    [ -n "${hs:-}" ] && [ "$hs" -gt 0 ] 2>/dev/null || { echo 999999; return; }
    echo $((now - hs))
}

# 1. Туннель: активная проба. Ping сам инициирует handshake, поэтому пара
#    «ping не прошёл, но handshake свежий» = ICMP фильтруется, а не туннель
#    мёртв — в этом случае НЕ перезапускаем (иначе цикл рестартов).
if ip link show awg1 >/dev/null 2>&1; then
    if ping -c 1 -W 3 -I awg1 1.1.1.1 >/dev/null 2>&1; then
        rm -f "$STATE/awg1.last"
    else
        age=$(hs_age)
        if [ "$age" -le "$HS_FRESH" ]; then
            log "awg1: ICMP через туннель не проходит, но handshake ${age}s — не рестартим"
            rm -f "$STATE/awg1.last"
        elif cooled awg1; then
            alert "awg1: туннель не отвечает (handshake ${age}s) — перезапуск"
            systemctl restart awg-quick@awg1.service >>"$LOG" 2>&1 || true
            systemctl restart awg-rules.service >>"$LOG" 2>&1 || true
        fi
    fi
else
    # Интерфейс отсутствует: перезапускаем только если юнит сломался.
    # Если его остановили руками (например, из панели), не воскрешаем —
    # иначе healthcheck будет отменять осознанное действие оператора.
    if systemctl is-failed --quiet awg-quick@awg1.service; then
        if cooled awg1; then
            alert "awg1: юнит в состоянии failed — запуск туннеля"
            systemctl start awg-quick@awg1.service >>"$LOG" 2>&1 || true
            systemctl restart awg-rules.service >>"$LOG" 2>&1 || true
        fi
    else
        log "awg1 остановлен (не failed) — не перезапускаем"
    fi
fi

# 2. Policy-routing: default в таблицу 100 должен указывать в туннель,
#    а blackhole-страховка на случай обрыва — существовать всегда.
if ip link show awg1 >/dev/null 2>&1 \
   && ! ip route show table 100 2>/dev/null | grep -q '^default dev awg1'; then
    if cooled rules; then
        alert "таблица 100 без default dev awg1 — перезапуск awg-rules"
        systemctl restart awg-rules.service >>"$LOG" 2>&1 || true
    fi
elif ! ip route show table 100 2>/dev/null | grep -q '^blackhole default'; then
    if cooled rules; then
        alert "нет blackhole-страховки в таблице 100 — перезапуск awg-rules"
        systemctl restart awg-rules.service >>"$LOG" 2>&1 || true
    fi
else
    rm -f "$STATE/rules.last"
fi

# 3. RU-маршруты.
ru=$(ip route show table 100 2>/dev/null | grep -c ' via 192.168.89.1 ')
if [ "${ru:-0}" -lt "$RU_MIN" ]; then
    if cooled ru; then
        alert "RU-маршрутов мало ($ru) — восстановление из кэша"
        /usr/local/bin/update-ru-routes.sh --restore >>"$LOG" 2>&1 || true
    fi
else
    rm -f "$STATE/ru.last"
fi

# 4. Панель.
code=$(curl -sk -o /dev/null -m 8 -w '%{http_code}' "$PANEL_URL" 2>/dev/null || echo 000)
if [ "$code" != "200" ]; then
    if cooled panel; then
        alert "панель не отвечает (healthz=$code) — перезапуск awg-web"
        systemctl restart awg-web.service >>"$LOG" 2>&1 || true
    fi
else
    rm -f "$STATE/panel.last"
fi

exit 0
