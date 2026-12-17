# Установка AWG Router с нуля

Пошаговая инструкция для чистой **Debian 13 (trixie) arm64** на Raspberry Pi 4.

| | |
|---|---|
| **Назначение** | установка роутера и веб-панели на чистую систему |
| **Аудитория** | администратор с доступом по SSH и `sudo` |
| **Требуется** | Raspberry Pi 4, Debian 13 arm64, upstream-конфиг провайдера, пароль панели |
| **Связанные документы** | [README](../README.md), [OPERATIONS](OPERATIONS.md), [документация](README.md) |

> **Внимание.** Установка меняет сетевую конфигурацию. Если вы подключены к
> роутеру по SSH, не меняйте маршрут по умолчанию и не включайте
> `Table = off`/`Table = auto` необдуманно: можно потерять доступ.
> Делайте бэкапы конфигов перед правками.

## Содержание

- [0. Переменные](#0-переменные)
- [1. Подготовка системы](#1-подготовка-системы)
- [2. Базовые пакеты](#2-базовые-пакеты)
- [3. Установка AmneziaWG](#3-установка-amneziawg)
- [4. Sysctl](#4-sysctl)
- [5. Интерфейсы AmneziaWG](#5-интерфейсы-amneziawg)
- [6. Маршрутизация и NAT](#6-маршрутизация-и-nat)
- [7. RU-маршруты](#7-ru-маршруты)
- [8. Веб-панель](#8-веб-панель)
  - [8.1. Каталог и исходник](#81-каталог-и-исходник)
  - [8.2. Пароль](#82-пароль)
  - [8.3. TLS-сертификат](#83-tls-сертификат)
  - [8.4. Юнит и запуск](#84-юнит-и-запуск)
  - [8.5. Firewall (опционально)](#85-firewall-опционально)
  - [8.6. Константы конфигурации](#86-константы-конфигурации)
  - [8.7. Локальные проверки](#87-локальные-проверки)
- [9. Проверка после установки](#9-проверка-после-установки)
- [10. Первый клиент](#10-первый-клиент)
- [11. Мониторинг, бэкапы и системная гигиена](#11-мониторинг-бэкапы-и-системная-гигиена)
- [12. Откат и удаление](#12-откат-и-удаление)
- [См. также](#см-также)

---

## 0. Переменные

Вынесите параметры своей сети в переменные — дальше они используются в командах.

```bash
# Сеть и адреса
export LAN_IF=eth0
export LAN_GW=192.168.89.1
export LAN_NET=192.168.89.0/24
export ROUTER_IP=192.168.89.245

# VPN
export AWG_PORT=51820
export AWG_SUBNET=10.8.0.0/24
export AWG_SERVER_IP=10.8.0.1/24

# Панель
export PANEL_PORT=51821
export WEB_USER=admin          # логин Basic Auth
export PANEL_USER=root         # владелец файлов панели (сервис работает от root)
export PANEL_DIR=/opt/awg-web  # каталог панели

# RU-маршруты
export RU_TABLE=100
export RU_TABLE_NAME=awg_foreign
```

Проверьте, что `ip -4 addr show "$LAN_IF"` содержит `$ROUTER_IP`, а
`ip route show default` указывает на `$LAN_GW`.

`PANEL_DIR` и `WEB_USER` можно изменить под свою установку; скрипты
`deploy-panel.sh`, `verify.sh` и `awg-backup.sh` берут их из переменных
окружения или из установленного `/etc/systemd/system/awg-web.service`.

---

## 1. Подготовка системы

```bash
sudo apt update
sudo apt full-upgrade -y
sudo apt install -y curl ca-certificates gnupg lsb-release
```

Включите IP forwarding и проверьте время:

```bash
sudo timedatectl set-timezone Europe/Samara   # или ваш часовой пояс
timedatectl
```

---

## 2. Базовые пакеты

```bash
sudo apt install -y \
  python3 python3-flask python3-werkzeug gunicorn \
  qrencode \
  iptables iptables-persistent netfilter-persistent openresolv \
  dkms build-essential linux-headers-rpi-v8
```

- Для Pi 5 / ядра `2712` ставьте `linux-headers-rpi-2712`.
- Если не уверены: `sudo apt install linux-headers-$(uname -r)`.
- `iptables-persistent` при установке спросит, сохранить ли текущие правила —
  ответьте **Yes** (или потом выполните `sudo netfilter-persistent save`).

Проверка:

```bash
python3 --version
gunicorn --version
qrencode --version
```

---

## 3. Установка AmneziaWG

AmneziaWG — форк WireGuard с обфускацией. В этой инсталляции используется
**Amnezia PPA** (Ubuntu `noble`) на Debian 13. Это не официальная поддержка
Debian, но пакеты работают; версия `1.0.20210914`.

### 3.1. Ключ и репозиторий

```bash
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL "https://keyserver.ubuntu.com/pks/lookup?op=get&search=0x4166F2C257290828" \
  | sudo gpg --dearmor -o /etc/apt/keyrings/amnezia-ppa.gpg
sudo chmod 0644 /etc/apt/keyrings/amnezia-ppa.gpg

sudo tee /etc/apt/sources.list.d/amnezia-ppa.sources >/dev/null <<'EOF'
Types: deb
URIs: https://ppa.launchpadcontent.net/amnezia/ppa/ubuntu
Suites: noble
Components: main
Signed-By: /etc/apt/keyrings/amnezia-ppa.gpg
EOF
```

Отпечаток ключа для проверки:

```
75C9 DD72 C799 870E 3105  42E2 4166 F2C2 5729 0828
uid: Launchpad PPA for Iurii Egorov
```

> Альтернатива: официальный установщик
> `https://github.com/bivlked/amneziawg-installer` (`install_amneziawg.sh`)
> сам добавляет PPA, DKMS-модуль, sysctl и apt-хук. Ниже описаны те же шаги
> вручную.

### 3.2. Пакеты и модуль

```bash
sudo apt update
sudo apt install -y amneziawg amneziawg-tools amneziawg-dkms
sudo modprobe amneziawg
lsmod | grep amneziawg
awg --version
```

Ожидается `amneziawg-tools` `1.0.20210914` (или новее) и строка `amneziawg`
в `lsmod`.

Если DKMS не собрался:

```bash
sudo dkms status
sudo dkms autoinstall
sudo modprobe amneziawg
```

### 3.3. Пересборка после обновления ядра

Скопируйте из репозитория:

```bash
sudo install -m 0755 scripts/amneziawg-ensure-module /usr/local/sbin/amneziawg-ensure-module
sudo install -m 0644 systemd/amneziawg-ensure-module.service /etc/systemd/system/
```

Apt-хук и logrotate:

```bash
sudo tee /etc/apt/apt.conf.d/99-amneziawg-post-kernel >/dev/null <<'EOF'
// amneziawg-installer (v5.12.0+): rebuild DKMS module after kernel upgrades.
// Generated by install_amneziawg.sh — do not edit; re-run the installer to refresh.
DPkg::Post-Invoke {"if [ -x /usr/local/sbin/amneziawg-ensure-module ]; then /usr/local/sbin/amneziawg-ensure-module --hook >>/var/log/amneziawg-ensure-module.log 2>&1 || true; fi";};
EOF

sudo tee /etc/logrotate.d/amneziawg-ensure-module >/dev/null <<'EOF'
/var/log/amneziawg-ensure-module.log {
    weekly
    rotate 4
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now amneziawg-ensure-module.service
```

---

## 4. Sysctl

```bash
sudo install -m 0644 config/99-amneziawg-security.conf /etc/sysctl.d/99-amneziawg-security.conf
sudo sysctl --system
```

Проверка:

```bash
sysctl net.ipv4.ip_forward net.ipv4.conf.all.rp_filter \
  net.ipv4.tcp_mtu_probing
# net.ipv4.ip_forward = 1
# net.ipv4.conf.all.rp_filter = 2
# net.ipv4.tcp_mtu_probing = 1
```

Файл включает `ip_forward`, loose `rp_filter=2`, `tcp_mtu_probing=1`,
BBR, буферы и базовое hardening. IPv6 отключён — это осознанно, туннели
IPv4-only.

---

## 5. Интерфейсы AmneziaWG

### 5.1. Каталоги и права

```bash
sudo install -d -m 0750 -o root -g root /etc/amnezia/amneziawg
sudo install -d -m 0700 -o root -g root /etc/amnezia/amneziawg/clients
```

### 5.2. Серверный интерфейс `awg0`

Сгенерируйте ключ сервера и создайте конфиг:

```bash
umask 077
PRIV=$(awg genkey)
sudo tee /etc/amnezia/amneziawg/awg0.conf >/dev/null <<EOF
[Interface]
Address = ${AWG_SERVER_IP}
ListenPort = ${AWG_PORT}
PrivateKey = ${PRIV}
MTU = 1280
EOF
unset PRIV

sudo chmod 600 /etc/amnezia/amneziawg/awg0.conf
sudo chown root:root /etc/amnezia/amneziawg/awg0.conf
```

Пиры в `awg0.conf` добавляет панель. Формат пира:

```ini
# Name = iPhone_Pavel
[Peer]
PublicKey = <публичный ключ клиента>
AllowedIPs = 10.8.0.3/32
```

> На `awg0` **не** ставьте `Table = off`: awg-quick должен добавить маршрут
> на `10.8.0.0/24`.

### 5.3. Upstream-интерфейс `awg1`

Вставьте полный конфиг от VPN-провайдера (Amnezia/WireGuard). Обязательно
добавьте `Table = off` — иначе awg-quick заменит маршрут по умолчанию и
сломает доступ в LAN/SSH.

```bash
sudo tee /etc/amnezia/amneziawg/awg1.conf >/dev/null <<'EOF'
[Interface]
Table = off
Address = <ADDRESS_ОТ_ПРОВАЙДЕРА>/32
PrivateKey = <PRIVATE_KEY_ОТ_ПРОВАЙДЕРА>
Jc = 3
Jmin = 50
Jmax = 100
S1 = 41
S2 = 30
S3 = 15
S4 = 7
H1 = <...>
H2 = <...>
H3 = <...>
H4 = <...>
i1 = <...>

[Peer]
PublicKey = <PUBLIC_KEY_ПРОВАЙДЕРА>
AllowedIPs = 0.0.0.0/0
Endpoint = <HOST>:<PORT>
PersistentKeepalive = 27
EOF

sudo chmod 600 /etc/amnezia/amneziawg/awg1.conf
sudo chown root:root /etc/amnezia/amneziawg/awg1.conf
```

Параметры `Jc/Jmin/Jmax/S1–S4/H1–H4/i1` выдаёт провайдер вместе с ключами.
Если провайдер их не использует, оставьте только стандартные поля.

> Не добавляйте в `awg1.conf` строку `DNS = ...`: `awg-quick` перезапишет
> `/etc/resolv.conf` эксклюзивно резолвером провайдера, и при падении туннеля
> DNS роутера умрёт. Резолверы настраиваются в `/etc/resolvconf.conf` (см. 6.4).

Шаблоны: `config/awg0.conf.example`, `config/awg1.conf.example`.

### 5.4. Запуск

```bash
sudo systemctl enable --now awg-quick@awg1
sudo systemctl enable --now awg-quick@awg0
sudo systemctl status awg-quick@awg0 awg-quick@awg1 --no-pager
awg show
```

`awg1` поднимайте первым, чтобы upstream был готов к моменту маршрутизации.

---

## 6. Маршрутизация и NAT

### 6.1. Именованная таблица

```bash
grep -q "awg_foreign" /etc/iproute2/rt_tables || \
  echo "100 awg_foreign" | sudo tee -a /etc/iproute2/rt_tables
```

### 6.2. Policy-rules и маршруты

```bash
sudo install -m 0755 scripts/awg-apply-rules.sh /usr/local/bin/awg-apply-rules.sh
sudo install -m 0644 systemd/awg-rules.service /etc/systemd/system/awg-rules.service
sudo install -d -m 0755 /etc/systemd/system/awg-quick@awg1.service.d
sudo install -m 0644 systemd/awg-quick@awg1.service.d/after.conf \
  /etc/systemd/system/awg-quick@awg1.service.d/after.conf
sudo systemctl daemon-reload
sudo systemctl enable --now awg-rules.service
```

`awg-rules.service` вызывает идемпотентный скрипт `awg-apply-rules.sh`, который:

- добавляет (или оставляет одно) правило
  `ip rule from 10.8.0.0/24 lookup awg_foreign priority 400`;
- при живом `awg1` ставит `default dev awg1 metric 0 table 100` и
  host-маршруты `1.1.1.1/32`, `8.8.8.8/32` через `awg1`;
- всегда держит `blackhole default metric 1024 table 100` — fail-closed
  страховку: если туннель упал или остановлен, трафик клиентов отбрасывается,
  а не уходит напрямую через `eth0`;
- добавляет `77.88.8.8/32 via <LAN_GW> dev <LAN_IF>` (Yandex DNS напрямую);
- проверяет итоговое состояние и возвращает ненулевой код при ошибке.

Значения по умолчанию: `GATEWAY=192.168.89.1`, `WAN_IF=eth0`, `TABLE=100`,
`TABLE_NAME=awg_foreign`, `TUN=awg1`. Если сеть другая, переопределите их
переменными окружения в юните или отредактируйте скрипт.

- `default dev awg1` в таблице 100 — весь не-RU клиентский трафик в VPN.
- RU-маршруты (шаг 7) добавляются в ту же таблицу через LAN-шлюз.
- `awg-rules.service` имеет `PartOf=awg-quick@awg0.service awg-quick@awg1.service`:
  рестарт/остановка туннеля автоматически переприменяет правила.
- Drop-in `awg-quick@awg1.service.d/after.conf` запускает
  `systemctl --no-block restart awg-rules.service` сразу после поднятия `awg1`.

Проверка:

```bash
ip rule show | grep 400
ip route show table 100 | head
ip route show table 100 | grep -E '^(default|blackhole)'
```

### 6.3. NAT

```bash
sudo iptables -t nat -A POSTROUTING -s "$AWG_SUBNET" -o "$LAN_IF" -j MASQUERADE
sudo iptables -t nat -A POSTROUTING -s "$AWG_SUBNET" -o awg1 -j MASQUERADE

sudo iptables -t mangle -A FORWARD -o awg1 -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --set-mss 1240
sudo iptables -t mangle -A FORWARD -i awg1 -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --set-mss 1240

sudo netfilter-persistent save
```

> `-A` добавляет правило. Если запустить блок повторно, появятся дубликаты.
> Проверяйте `iptables -t nat -S POSTROUTING` и при необходимости удаляйте
> лишние через `-D` (или сразу используйте `-C` перед `-A`).

Готовый пример только с NAT и MSS — `config/rules.v4.example`; полный шаблон
с host-firewall — `config/iptables.rules.v4` (см. 6.5). Правила сохраняются в
`/etc/iptables/rules.v4` и восстанавливаются `netfilter-persistent.service`
при загрузке.

Проверка:

```bash
sudo iptables -t nat -S POSTROUTING
sudo iptables -t mangle -S FORWARD
```

> В рабочей инсталляции `ufw` не установлен; фильтрация — через
> `iptables-persistent`. Если вы включаете ufw, добавьте NAT в
> `/etc/ufw/before.rules` и разрешите forward; иначе клиенты останутся без
> интернета.

### 6.4. DNS вне туннеля

Установите конфигурацию openresolv, чтобы резолверы роутера не зависели от
туннеля:

```bash
sudo install -m 0644 config/resolvconf.conf /etc/resolvconf.conf
sudo resolvconf -u
cat /etc/resolv.conf
```

Домашний шлюз `192.168.89.1` должен быть первым `nameserver`, `1.1.1.1` —
запасным. Проверьте, что в `awg1.conf` нет строки `DNS =`:

```bash
grep -nE '^[[:space:]]*DNS[[:space:]]*=' /etc/amnezia/amneziawg/awg1.conf \
  || echo "DNS= нет — ok"
```

### 6.5. Host-firewall

```bash
sudo cp /etc/iptables/rules.v4 "/root/rules.v4.bak.$(date +%F-%H%M%S)" 2>/dev/null || true
sudo install -m 0644 config/iptables.rules.v4 /etc/iptables/rules.v4
sudo install -m 0644 config/iptables.rules.v6 /etc/iptables/rules.v6
sudo netfilter-persistent reload
```

> **Внимание.** `config/iptables.rules.v4` содержит `INPUT DROP`: SSH `22`,
> HTTP `80` и панель `51821` разрешены только из LAN `192.168.89.0/24` и VPN
> `10.8.0.0/24`, UDP `51820` — из интернета, `FORWARD` — только из
> `10.8.0.0/24`. Проверьте свою подсеть и не применяйте файл удалённо, если не
> уверены в доступе. Если на роутере уже есть правила (docker, ufw и т.п.),
> добавляйте нужные блоки в существующий файл, а не заменяйте его целиком.

Проверка:

```bash
sudo iptables -S INPUT
sudo iptables -t nat -S POSTROUTING
sudo netfilter-persistent save
```

---

## 7. RU-маршруты

```bash
sudo install -m 0755 scripts/update-ru-routes.sh /usr/local/bin/update-ru-routes.sh
sudo /usr/local/bin/update-ru-routes.sh
tail -5 /var/log/ru-routes-update.log
ip route show table 100 | wc -l
```

Скрипт скачивает `https://www.ipdeny.com/ipblocks/data/aggregated/ru-aggregated.zone`,
сравнивает список с текущими маршрутами `via 192.168.89.1` в таблице 100 и
применяет **только разницу**: добавляет новые сети, удаляет исчезнувшие,
неизменённые не трогает. Поэтому нет окна, когда RU-трафик уходит через VPN.

Первый запуск на чистой системе добавляет все ~8.6 тыс. сетей (десятки секунд).
Повторный — обычно 0–десятки изменений и занимает 1–3 секунды; в логе видно
`Added N RU routes, removed M, unchanged K`.

Список сохраняется в `/var/lib/ru-routes/ru-aggregated.zone`, поэтому маршруты
восстанавливаются при загрузке без сети. Установите systemd-юниты:

```bash
sudo install -m 0644 systemd/ru-routes.service /etc/systemd/system/ru-routes.service
sudo install -m 0644 systemd/ru-routes-refresh.service /etc/systemd/system/ru-routes-refresh.service
sudo install -m 0644 systemd/ru-routes-refresh.timer /etc/systemd/system/ru-routes-refresh.timer
sudo systemctl daemon-reload
sudo systemctl enable --now ru-routes.service ru-routes-refresh.timer
```

`ru-routes.service` применяет кэш при загрузке (`--restore`),
`ru-routes-refresh.timer` скачивает новый список каждые 6 часов. Если не
используете таймер, можно оставить cron (от root):

```bash
sudo crontab -e
```

```cron
0 4 * * * flock -n /run/update-ru-routes.lock /usr/local/bin/update-ru-routes.sh >/dev/null 2>&1
```

`flock -n /run/update-ru-routes.lock` защищает от одновременного запуска с
кнопкой в панели; сам скрипт дополнительно берёт `/run/ru-routes-script.lock`.
При неудачном скачивании скрипт применяет последний сохранённый кэш, а старые
маршруты не удаляет.

> В `scripts/update-ru-routes.sh` значения по умолчанию:
> `LOG_FILE=/var/log/ru-routes-update.log`, `TABLE=100`,
> `GATEWAY=192.168.89.1`, `WAN_IF=eth0`,
> `STATE_DIR=/var/lib/ru-routes`,
> `RU_LIST=$STATE_DIR/ru-aggregated.zone`. Их можно переопределить переменными
> окружения, не правя скрипт. `RU_URL` позволяет подменить источник списка
> (например, для теста через `file://`).

---

## 8. Веб-панель

### 8.1. Каталог и исходник

```bash
sudo install -d -m 0700 -o "$PANEL_USER" -g "$PANEL_USER" "$PANEL_DIR"
sudo install -m 0600 -o "$PANEL_USER" -g "$PANEL_USER" panel/app.py "$PANEL_DIR/app.py"
sudo rm -rf "$PANEL_DIR/awgweb"
sudo cp -a panel/awgweb "$PANEL_DIR/awgweb"
sudo chown -R "$PANEL_USER:$PANEL_USER" "$PANEL_DIR/awgweb"
sudo find "$PANEL_DIR/awgweb" -type d -exec chmod 0700 {} +
sudo find "$PANEL_DIR/awgweb" -type f -exec chmod 0600 {} +
```

### 8.2. Пароль

```bash
printf '%s\n' 'ЗАМЕНИТЕ_НА_СВОЙ_ПАРОЛЬ' | sudo tee "$PANEL_DIR/web.pass" >/dev/null
sudo chown "$PANEL_USER:$PANEL_USER" "$PANEL_DIR/web.pass"
sudo chmod 600 "$PANEL_DIR/web.pass"
```

Пароль читается из `WEB_PASSWORD_FILE` (см. юнит). Альтернатива — переменная
`WEB_PASSWORD`, но файл безопаснее: пароль не виден в `systemctl show`.

### 8.3. TLS-сертификат

```bash
sudo install -d -m 0755 -o "$PANEL_USER" -g "$PANEL_USER" "$PANEL_DIR/certs"
sudo openssl req -x509 -newkey rsa:4096 -nodes -days 3650 \
  -keyout "$PANEL_DIR/certs/server.key" -out "$PANEL_DIR/certs/server.crt" \
  -subj "/CN=awg-router" \
  -addext "subjectAltName=IP:${ROUTER_IP},DNS:awg-router.local"
sudo chown "$PANEL_USER:$PANEL_USER" \
  "$PANEL_DIR/certs/server.key" "$PANEL_DIR/certs/server.crt"
sudo chmod 600 "$PANEL_DIR/certs/server.key"
sudo chmod 644 "$PANEL_DIR/certs/server.crt"
```

Сертификат самоподписанный, срок 10 лет. Браузер покажет предупреждение —
это нормально для локальной панели.

### 8.4. Юнит и запуск

```bash
sudo install -m 0644 systemd/awg-web.service /etc/systemd/system/awg-web.service
sudo systemctl daemon-reload
sudo systemctl enable --now awg-web.service
sudo systemctl status awg-web.service --no-pager
```

> В юните указаны `/opt/awg-web` и `WEB_USER=admin`. Если ставите панель в
> другой каталог или используете другой логин, замените пути и `WEB_USER`
> в `systemd/awg-web.service` перед установкой.

Юнит запускает **gunicorn**:

- `--workers 1 --threads 8 --worker-class gthread` — состояние (`rate-limit`,
  кэш MAC, статус RU) живёт в памяти одного процесса; несколько worker'ов
  сломали бы rate-limit и продублировали фоновый поток.
- TLS — напрямую, без reverse-proxy.
- `--timeout 180` — сохранение upstream может занимать до ~60 с.
- `Server: gunicorn` без версии Python/Werkzeug.

Проверка:

```bash
curl -sk -o /dev/null -w '%{http_code}\n' https://127.0.0.1:${PANEL_PORT}/          # 401
curl -sk -u "$WEB_USER:ПАРОЛЬ" -o /dev/null -w '%{http_code}\n' \
  https://127.0.0.1:${PANEL_PORT}/                                                  # 200
```

Для редиректа `http://<роутер>/` → `https://<роутер>:51821/` установите
отдельный сервис:

```bash
sudo install -m 0755 scripts/awg-http-redirect.py /usr/local/bin/awg-http-redirect.py
sudo install -m 0644 systemd/awg-http-redirect.service /etc/systemd/system/awg-http-redirect.service
sudo systemctl daemon-reload
sudo systemctl enable --now awg-http-redirect.service
```

### 8.5. Firewall (опционально)

Если установлен host-firewall из 6.5, отдельно открывать порт панели не нужно.
Если используется ufw:

```bash
sudo ufw allow from "$LAN_NET" to any port "$PANEL_PORT" proto tcp
sudo ufw allow "$AWG_PORT"/udp
```

Порт панели не публикуйте в интернет.

### 8.6. Константы конфигурации

Если ваша сеть отличается от `192.168.89.0/24`, поправьте значения в
`panel/awgweb/core/config.py` (класс `PanelConfig`):

| Поле `PanelConfig` | Значение по умолчанию | Комментарий |
|---|---|---|
| `config_dir` | `/etc/amnezia/amneziawg` | каталог конфигов |
| `awg_conf` | `<config_dir>/awg0.conf` | серверный интерфейс |
| `awg1_conf` | `<config_dir>/awg1.conf` | upstream |
| `clients_dir` | `<config_dir>/clients` | клиентские `.conf` |
| `ru_table` | `100` | таблица RU-маршрутов |
| `ru_gateway` | `192.168.89.1` | LAN-шлюз |
| `ru_list_file` | `/var/lib/ru-routes/ru-aggregated.zone` | кэш скачанного списка |
| `ru_log` | `/var/log/ru-routes-update.log` | лог |
| `ru_script` | `/usr/local/bin/update-ru-routes.sh` | скрипт |
| `ru_lock` | `/run/update-ru-routes.lock` | lock-файл обновления |
| `peer_db` | `/var/lib/awg-web/peers.db` | SQLite-статистика |
| `peer_info_file` | `/var/lib/awg-web/peer-info.json` | кэш MAC |
| `ext_ip_cache_file` | `/var/lib/awg-web/last-external-ip` | последний внешний IP |
| `hs_ok_age` / `hs_err_age` | `180` / `86400` | пороги цвета handshake |
| `iface_services` | `awg0: awg-quick@awg0`, `awg1: awg-quick@awg1` | юниты интерфейсов |
| `subnet_prefix` | `10.8.0.` | подсеть клиентов (`next_ip()` → `10.8.0.2–254`) |
| `dns` / `mtu` | `1.1.1.1` / `1280` | параметры клиентских конфигов |
| `history_step` | `120` | период выборки статистики, с |
| `fail_max` / `fail_window` | `10` / `600` | rate-limit входов |

Внешний IP определяется через `api.ipify.org` / `icanhazip.com` /
`ifconfig.me` с кэшем 600 с; локальный endpoint берётся из LAN-адреса
роутера (`192.168.89.245`), адреса `awg0`/`awg1` исключаются.

> `detect_internal()` важен: при policy-routing `ip route get 1.1.1.1` может
> вернуть `src 10.71.107.82` (адрес `awg1`). Такой адрес нельзя выдавать
> клиенту как локальный endpoint — до туннеля клиент ещё не подключён.
> Функция отбрасывает адреса туннелей и берёт адрес LAN-интерфейса.
> Переопределить можно переменной `INTERNAL_ENDPOINT` (например,
> `INTERNAL_ENDPOINT=192.168.89.245`).

Переменные окружения панели: `WEB_PORT` (51821), `WEB_BIND` (0.0.0.0),
`WEB_USER`, `WEB_PASSWORD`/`WEB_PASSWORD_FILE`, `WEB_TLS_CERT`, `WEB_TLS_KEY`,
`AWG_LISTEN_PORT`, `EXTERNAL_ENDPOINT`, `INTERNAL_ENDPOINT`.

### 8.7. Локальные проверки

Перед установкой или обновлением панели прогоните тесты и линтер на машине
разработчика:

```bash
pytest
ruff check panel tests
```

Ожидается `57 passed` и отсутствие замечаний `ruff`.

---

## 9. Проверка после установки

```bash
# Сервисы
systemctl is-active awg-quick@awg0 awg-quick@awg1 awg-rules.service awg-web.service
systemctl is-active awg-http-redirect.service ru-routes.service
systemctl is-active awg-healthcheck.timer awg-backup.timer ru-routes-refresh.timer

# Интерфейсы и handshake
awg show

# Маршрутизация
ip rule show | grep 400
ip route show table 100 | head -3
sysctl net.ipv4.ip_forward

# NAT
sudo iptables -t nat -S POSTROUTING | grep MASQUERADE

# Панель
curl -sk -o /dev/null -w '%{http_code}\n' "https://127.0.0.1:${PANEL_PORT}/"
journalctl -u awg-web.service -n 20 --no-pager

# Клиенты
ls -1 /etc/amnezia/amneziawg/clients/*.conf 2>/dev/null | wc -l
```

Полный read-only чек-лист: `sudo bash scripts/verify.sh`.

---

## 10. Первый клиент

1. Откройте `https://<ROUTER_IP>:51821`, введите логин/пароль.
2. Нажмите **«+ Создать клиента»**.
3. Переименуйте пира (карандаш) в понятное имя.
4. Нажмите **QR** — откроются два кода: внешний и локальный.
5. Или **`.conf ×2`** — скачается ZIP с `<имя>.conf` и `<имя>-local.conf`.
6. Импортируйте конфиг в AmneziaWG/WireGuard-клиент.
7. Через 10–30 секунд в таблице появится handshake и трафик.

Внешний конфиг использует внешний IP (для подключения из интернета),
локальный — адрес в LAN (для подключения дома). Если внешний IP динамический,
панель кэширует последний известный IP (TTL 600 с) и обновляет его в фоне
(опрос раз в 120 с).

---

## 11. Мониторинг, бэкапы и системная гигиена

### 11.1. Healthcheck и бэкапы

```bash
sudo install -m 0755 scripts/awg-healthcheck.sh /usr/local/bin/awg-healthcheck.sh
sudo install -m 0755 scripts/awg-backup.sh /usr/local/bin/awg-backup.sh
sudo install -m 0644 systemd/awg-healthcheck.service /etc/systemd/system/awg-healthcheck.service
sudo install -m 0644 systemd/awg-healthcheck.timer /etc/systemd/system/awg-healthcheck.timer
sudo install -m 0644 systemd/awg-backup.service /etc/systemd/system/awg-backup.service
sudo install -m 0644 systemd/awg-backup.timer /etc/systemd/system/awg-backup.timer
sudo systemctl daemon-reload
sudo systemctl enable --now awg-healthcheck.timer awg-backup.timer
```

`awg-healthcheck.timer` раз в минуту проверяет `awg1` (ping через туннель и
handshake), таблицу 100 (`default dev awg1` и `blackhole`), число RU-маршрутов
(≥ 1000) и `/healthz` панели. Упавшие компоненты перезапускаются с кулдауном
10 минут; журнал — `/var/log/awg-health.log`. Остановленный вручную туннель
healthcheck не воскрешает. Алерты можно подключить через исполняемый
`/etc/awg-alert.sh` (текст передаётся первым аргументом).

`awg-backup.timer` ежедневно в 03:30 создаёт архив конфигов, клиентов, юнитов,
iptables, sysctl, скриптов и панели в `/var/backups/awg-router/` (хранятся 14
последних, права `600`). Вывоз на другой хост настраивается в
`/etc/awg-backup.env`: `RSYNC_TARGET=user@backup-host:/backups/awg-router`.

### 11.2. Системная гигиена

```bash
sudo apt install -y unattended-upgrades fail2ban fake-hwclock nftables
```

Автообновления безопасности без автоматической перезагрузки:

```bash
sudo tee /etc/apt/apt.conf.d/20auto-upgrades >/dev/null <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF

sudo tee /etc/apt/apt.conf.d/52awg-unattended.conf >/dev/null <<'EOF'
Unattended-Upgrade::Automatic-Reboot "false";
EOF

sudo systemctl enable --now unattended-upgrades.service
```

Постоянный журнал (переживает перезагрузки, ограничен 200 МБ):

```bash
sudo install -d -m 0755 /etc/systemd/journald.conf.d
sudo tee /etc/systemd/journald.conf.d/persistent.conf >/dev/null <<'EOF'
[Journal]
Storage=persistent
SystemMaxUse=200M
EOF
sudo systemctl restart systemd-journald
```

Часы без RTC:

```bash
sudo systemctl enable --now fake-hwclock-load.service fake-hwclock-save.timer
```

fail2ban через nftables (ufw не используется):

```bash
sudo tee /etc/fail2ban/jail.d/amneziawg.conf >/dev/null <<'EOF'
[DEFAULT]
banaction = nftables

[sshd]
enabled = true
EOF
sudo systemctl restart fail2ban
sudo fail2ban-client status sshd
```

---

## 12. Откат и удаление

Перед изменениями сохраните:

```bash
sudo tar czf /root/awg-router-backup-$(date +%F).tgz \
  /etc/amnezia/amneziawg \
  /etc/systemd/system \
  /etc/iptables \
  /etc/sysctl.d/99-amneziawg-security.conf \
  /etc/resolvconf.conf \
  /usr/local/bin \
  /opt/awg-web
```

Остановка:

```bash
sudo systemctl disable --now awg-web.service awg-rules.service awg-http-redirect.service
sudo systemctl disable --now ru-routes.service ru-routes-refresh.timer
sudo systemctl disable --now awg-healthcheck.timer awg-backup.timer
sudo systemctl disable --now awg-quick@awg0 awg-quick@awg1
```

Удаление правил:

```bash
sudo ip rule del from 10.8.0.0/24 lookup awg_foreign priority 400 2>/dev/null || true
sudo iptables -t nat -D POSTROUTING -s 10.8.0.0/24 -o eth0 -j MASQUERADE 2>/dev/null || true
sudo iptables -t nat -D POSTROUTING -s 10.8.0.0/24 -o awg1 -j MASQUERADE 2>/dev/null || true
sudo netfilter-persistent save
```

> Не удаляйте `awg1`, пока не убедились, что доступ к роутеру не зависит от
> VPN. В этой схеме SSH идёт через `eth0`, но проверьте `ip route` перед
> изменениями.

---

## См. также

- [README.md](../README.md) — обзор проекта, архитектура, тесты.
- [OPERATIONS.md](OPERATIONS.md) — эксплуатация, диагностика, обновление панели.
- [docs/README.md](README.md) — навигация по всей документации.
- [AI_PROMPT.md](AI_PROMPT.md) — промт для воссоздания проекта ИИ-агентом.
