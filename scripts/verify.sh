#!/bin/bash
# Read-only проверка здоровья AWG Router. Ничего не меняет.
# Запуск: sudo bash scripts/verify.sh
set -u

UNIT_FILE=/etc/systemd/system/awg-web.service
if [ -z "${PANEL_DIR:-}" ] && [ -r "$UNIT_FILE" ]; then
    PANEL_DIR="$(sed -n 's/^WorkingDirectory=//p' "$UNIT_FILE" | head -n 1 || true)"
fi
PANEL_DIR="${PANEL_DIR:-/opt/awg-web}"
PANEL_PORT="${PANEL_PORT:-51821}"
if [ -z "${WEB_USER:-}" ] && [ -r "$UNIT_FILE" ]; then
    WEB_USER="$(sed -n 's/^Environment=WEB_USER=//p' "$UNIT_FILE" | head -n 1 | tr -d '"' || true)"
fi
WEB_USER="${WEB_USER:-admin}"
BASE="https://127.0.0.1:${PANEL_PORT}"
PASS="$(cat "$PANEL_DIR/web.pass" 2>/dev/null || true)"

pass=0
fail=0
ok()  { echo "ok   $1"; pass=$((pass + 1)); }
bad() { echo "FAIL $1"; fail=$((fail + 1)); }
code() { curl -sk -o /dev/null -w '%{http_code}' "$@"; }

echo "== Сервисы =="
for s in awg-quick@awg0 awg-quick@awg1 awg-rules.service awg-web.service awg-http-redirect.service; do
    if systemctl is-active --quiet "$s"; then ok "$s active"; else bad "$s not active"; fi
done
for t in awg-healthcheck.timer awg-backup.timer ru-routes-refresh.timer; do
    if systemctl is-active --quiet "$t"; then ok "$t active"; else bad "$t not active"; fi
done

echo "== Интерфейсы =="
awg show awg0 2>/dev/null | grep -q '^interface:' && ok "awg0 present" || bad "awg0 missing"
awg show awg1 2>/dev/null | grep -q '^interface:' && ok "awg1 present" || bad "awg1 missing"

echo "== Сеть =="
[ "$(sysctl -n net.ipv4.ip_forward 2>/dev/null)" = "1" ] && ok "ip_forward=1" || bad "ip_forward"
ip rule show 2>/dev/null | grep -q 'from 10.8.0.0/24 lookup awg_foreign' \
    && ok "policy rule 400" || bad "policy rule 400"
ip route show table 100 2>/dev/null | grep -q '^default dev awg1' \
    && ok "default via awg1 in table 100" || bad "default via awg1 in table 100"
ip route show table 100 2>/dev/null | grep -q '^blackhole default' \
    && ok "blackhole-страховка в table 100" || bad "blackhole в table 100 (утечка при обрыве)"
grep -q '^nameserver 192\.168\.' /etc/resolv.conf 2>/dev/null \
    && ok "DNS не зависит от туннеля" || bad "в resolv.conf нет LAN-резолвера"
grep -q '^[[:space:]]*DNS[[:space:]]*=' /etc/amnezia/amneziawg/awg1.conf 2>/dev/null \
    && bad "в awg1.conf есть DNS= (перезапишет resolv.conf)" || ok "awg1.conf без DNS="
[ -s /var/lib/ru-routes/ru-aggregated.zone ] \
    && ok "кэш RU-списка на месте" || bad "нет /var/lib/ru-routes/ru-aggregated.zone"
iptables -t nat -S POSTROUTING 2>/dev/null | grep -q 'MASQUERADE' \
    && ok "NAT MASQUERADE" || bad "NAT MASQUERADE"
iptables -t mangle -S FORWARD 2>/dev/null | grep -q 'TCPMSS' \
    && ok "MSS clamping" || bad "MSS clamping"
RU_COUNT="$(ip route show table 100 2>/dev/null | grep -c 'via ')"
[ "$RU_COUNT" -gt 1000 ] && ok "RU routes: $RU_COUNT" || bad "RU routes: $RU_COUNT (мало)"

echo "== Firewall =="
iptables -S INPUT 2>/dev/null | head -1 | grep -q '^-P INPUT DROP' \
    && ok "INPUT policy DROP" || bad "INPUT policy (не DROP)"
iptables -S INPUT 2>/dev/null | grep -q -- '--dport 51820 -j ACCEPT' \
    && ok "UDP 51820 открыт" || bad "UDP 51820 закрыт"
iptables -S INPUT 2>/dev/null | grep -q 'dports 22,80,51821' \
    && ok "22/80/51821 только LAN/VPN" || bad "22/80/51821 не ограничены"
nft list ruleset 2>/dev/null | grep -q 'f2b-table' \
    && ok "fail2ban nftables активен" || true
fail2ban-client status sshd >/dev/null 2>&1 \
    && ok "fail2ban jail sshd" || bad "fail2ban jail не отвечает"
grep -q '^banaction *= *nftables' /etc/fail2ban/jail.d/amneziawg.conf 2>/dev/null \
    && ok "jail banaction=nftables" || bad "fail2ban всё ещё смотрит в ufw"

echo "== Обновления и время =="
systemctl is-enabled --quiet unattended-upgrades.service \
    && ok "unattended-upgrades включён" || bad "unattended-upgrades выключен"
grep -q 'Unattended-Upgrade "1"' /etc/apt/apt.conf.d/20auto-upgrades 2>/dev/null \
    && ok "автообновления включены" || bad "нет 20auto-upgrades"
grep -q 'Automatic-Reboot "false"' /etc/apt/apt.conf.d/52awg-unattended.conf 2>/dev/null \
    && ok "авторебут выключен" || bad "авторебут не выключен"
systemctl is-enabled --quiet fake-hwclock-load.service \
    && ok "часы восстанавливаются при старте" || bad "fake-hwclock не включён"
grep -q '^Storage=persistent' /etc/systemd/journald.conf.d/persistent.conf 2>/dev/null \
    && ok "журнал persistent" || bad "журнал не persistent"

echo "== Панель =="
[ "$(code "$BASE/")" = "401" ] && ok "no auth -> 401" || bad "no auth -> 401"
[ "$(code "$BASE/healthz")" = "200" ] && ok "healthz -> 200" || bad "healthz -> 200"
[ "$(code http://127.0.0.1/)" = "301" ] && ok "HTTP :80 -> 301" || bad "HTTP :80 редирект"
REDIR="$(curl -s -o /dev/null -w '%{redirect_url}' http://127.0.0.1/ 2>/dev/null || true)"
case "$REDIR" in https://*:51821/*) ok "редирект на HTTPS-панель" ;; *) bad "редирект ведёт на $REDIR" ;; esac
if [ -n "$PASS" ]; then
    [ "$(code -u "$WEB_USER:$PASS" "$BASE/")" = "200" ] \
        && ok "auth -> 200" || bad "auth -> 200"
else
    bad "web.pass пуст или недоступен"
fi
curl -sk -D - -o /dev/null "$BASE/" 2>/dev/null | tr -d '\r' \
    | grep -qi '^Server: gunicorn$' && ok "Server: gunicorn" || bad "Server header"
curl -sk -D - -o /dev/null "$BASE/" 2>/dev/null | tr -d '\r' \
    | grep -qi '^X-Content-Type-Options: nosniff' && ok "nosniff" || bad "nosniff"
[ "$(code "$BASE/favicon.ico")" = "204" ] && ok "favicon 204" || bad "favicon 204"
[ "$(code "$BASE/apple-touch-icon.png")" = "204" ] \
    && ok "apple-touch-icon 204" || bad "apple-touch-icon 204"
if curl -sk -D - -o /dev/null "$BASE/favicon.ico" 2>/dev/null | tr -d '\r' \
    | grep -qi '^WWW-Authenticate:'; then
    bad "favicon с WWW-Authenticate (iOS попросит пароль)"
else
    ok "favicon без WWW-Authenticate"
fi

echo "== Файлы =="
[ -f "$PANEL_DIR/app.py" ] && ok "app.py" || bad "app.py"
[ -f "$PANEL_DIR/web.pass" ] && ok "web.pass" || bad "web.pass"
[ -f "$PANEL_DIR/certs/server.crt" ] && ok "server.crt" || bad "server.crt"
[ -f "$PANEL_DIR/certs/server.key" ] && ok "server.key" || bad "server.key"
CLIENTS="$(ls -1 /etc/amnezia/amneziawg/clients/*.conf 2>/dev/null | wc -l)"
if [ $((CLIENTS % 2)) -eq 0 ]; then ok "client files: $CLIENTS (чётное)"; else bad "client files: $CLIENTS (нечётное)"; fi

echo "== Ошибки в журнале за 15 минут =="
if journalctl -u awg-web.service --since "-15 min" --no-pager 2>/dev/null \
    | grep -qiE 'traceback|critical|exception'; then
    bad "есть ошибки в журнале awg-web"
else
    ok "журнал awg-web чист"
fi

echo
echo "PASS=$pass FAIL=$fail"
if [ "$fail" -eq 0 ]; then
    echo "ALL GREEN"
    exit 0
else
    echo "THERE ARE FAILURES"
    exit 1
fi
