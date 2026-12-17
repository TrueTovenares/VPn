# Эксплуатация, диагностика и обслуживание

Краткий справочник по повседневной работе с AWG Router.

| | |
|---|---|
| **Назначение** | ежедневная проверка, диагностика проблем, бэкапы и обновления |
| **Аудитория** | владелец и администратор роутера |
| **Требуется** | SSH-доступ к роутеру и `sudo` |
| **Связанные документы** | [README](../README.md), [INSTALL](INSTALL.md), [документация](README.md) |

## Содержание

- [1. Быстрая проверка состояния](#1-быстрая-проверка-состояния)
- [2. Логи](#2-логи)
- [3. Панель: поведение и ограничения](#3-панель-поведение-и-ограничения)
- [4. Типовые проблемы](#4-типовые-проблемы)
  - [4.1. Панель отвечает 401](#41-панель-отвечает-401)
  - [4.2. Панель отвечает 429](#42-панель-отвечает-429)
  - [4.3. Панель не открывается или connection refused](#43-панель-не-открывается-или-connection-refused)
  - [4.4. Клиент подключён, но нет handshake](#44-клиент-подключён-но-нет-handshake)
  - [4.5. `awg1` не поднимается или нет handshake провайдера](#45-awg1-не-поднимается-или-нет-handshake-провайдера)
  - [4.6. Клиенты подключаются, но интернета нет](#46-клиенты-подключаются-но-интернета-нет)
  - [4.7. Российские сайты идут через VPN](#47-российские-сайты-идут-через-vpn)
  - [4.8. После обновления ядра пропал VPN](#48-после-обновления-ядра-пропал-vpn)
  - [4.9. QR не открывается (500)](#49-qr-не-открывается-500)
  - [4.10. Переименование отклонено](#410-переименование-отклонено)
  - [4.11. Панель медленно открывается](#411-панель-медленно-открывается)
  - [4.12. Растёт journal/логи](#412-растёт-journalлоги)
  - [4.13. После входа панель снова просит пароль (iOS/Safari)](#413-после-входа-панель-снова-просит-пароль-iossafari)
  - [4.14. Пропал DNS или у клиентов «нет интернета» при живом RU](#414-пропал-dns-или-у-клиентов-нет-интернета-при-живом-ru)
  - [4.15. После смены LAN пропал SSH/панель](#415-после-смены-lan-пропал-sshпанель)
- [5. Бэкапы](#5-бэкапы)
- [6. Обновление панели](#6-обновление-панели)
- [7. Смена пароля панели](#7-смена-пароля-панели)
- [8. Замена TLS-сертификата](#8-замена-tls-сертификата)
- [9. Обновление системы](#9-обновление-системы)
- [10. Мониторинг и самовосстановление](#10-мониторинг-и-самовосстановление)
- [11. Безопасность](#11-безопасность)
- [См. также](#см-также)

---

## 1. Быстрая проверка состояния

```bash
# Все сервисы
systemctl is-active awg-quick@awg0 awg-quick@awg1 awg-rules.service awg-web.service
systemctl is-active awg-http-redirect.service ru-routes.service
systemctl is-active awg-healthcheck.timer awg-backup.timer ru-routes-refresh.timer

# Интерфейсы, handshake, трафик
awg show

# Policy-rule и таблица RU
ip rule show | grep 400
ip route show table 100 | head -5
ip route show table 100 | wc -l

# NAT и MSS
sudo iptables -t nat -S POSTROUTING | grep MASQUERADE
sudo iptables -t mangle -S FORWARD | grep TCPMSS

# Панель
curl -sk -o /dev/null -w '%{http_code}\n' https://127.0.0.1:51821/
```

Полный read-only чек-лист:

```bash
sudo bash scripts/verify.sh
```

---

## 2. Логи

| Что | Команда / файл |
|---|---|
| Панель (gunicorn, запросы, ошибки) | `journalctl -u awg-web.service -f` |
| Интерфейс `awg0` | `journalctl -u awg-quick@awg0 -f` |
| Интерфейс `awg1` | `journalctl -u awg-quick@awg1 -f` |
| Правила маршрутизации | `journalctl -u awg-rules.service` |
| Пересборка DKMS | `journalctl -u amneziawg-ensure-module.service` |
| Healthcheck | `/var/log/awg-health.log` |
| RU-обновления | `/var/log/ru-routes-update.log` |
| DKMS-хук apt | `/var/log/amneziawg-ensure-module.log` |
| Ошибки панели за час | `journalctl -u awg-web.service --since -1h \| grep -iE 'traceback\|error'` |

Gunicorn пишет access-log в journal: IP, пользователь, метод, путь, код, размер,
User-Agent. Пароль в лог не попадает.

---

## 3. Панель: поведение и ограничения

- **Авторизация** — HTTP Basic. Логин задаётся `WEB_USER` (по умолчанию
  `admin`), пароль читается из `WEB_PASSWORD_FILE` (по умолчанию
  `/opt/awg-web/web.pass`, права `600`).
- **Иконки** — `GET /favicon.ico` и `/apple-touch-icon*` отдаются без
  авторизации (`204`). iOS Safari запрашивает их отдельным процессом без
  Basic-кредов; если ответить `401`, появляется второе окно пароля сразу
  после успешного входа.
- **CSRF** — скрытое поле `csrf` во всех POST-формах; токен детерминированно
  выводится из пароля.
- **Rate-limit** — 10 неудачных попыток за 600 секунд на IP → `429` +
  `Retry-After: 600`. Счётчик хранится в памяти процесса и сбрасывается
  рестартом `awg-web.service`.
- **Автообновление** — страница опрашивает `/api/status`, `/api/peers`,
  `/api/ru` каждые 10 секунд, `/api/logs` — каждые 30 секунд.
- **Журнал и проблемы** (главная) — карточка «Журнал и проблемы»: сбойные
  юниты (`systemctl --failed`) и хвосты `/var/log/awg-health.log` +
  `/var/log/ru-routes-update.log`. Системный журнал и логи других служб здесь
  не дублируются — для них есть `journalctl`. Цвет бейджа: зелёный «чисто»,
  жёлтый «есть ошибки», красный «есть сбои».
- **Страница пира** (`/peer/<имя>`, клик по имени в таблице) — handshake,
  endpoint, MAC, счётчики и скорость, график трафика с выбором периода
  (1 ч, 6 ч, 24 ч, 7 д, 30 д, всё время), суммы за каждый период, параметры
  пира, файлы конфигов с QR и скачиванием, переименование и удаление.
- **Статистика трафика** хранится в SQLite `/var/lib/awg-web/peers.db`
  (таблицы `peers` и `peer_samples`: внешний ключ `peer_id` + индекс по
  `(peer_id, ts)`), поэтому переживает перезапуски панели и роутера.
  Выборка снимается раз в ~2 минуты и хранится всё время; длинные периоды
  агрегируются в SQL по часам. Бэкап базы входит в ночной архив (SQLite
  online backup). При удалении пира его статистика удаляется каскадно.
- **История скорости на главной** — график по всем пирам: наведение
  подсвечивает серию и показывает имя/скорости, остальные линии тускнеют,
  клик по линии или легенде открывает карточку пира. Данные отдаёт
  `/api/traffic?period=...`, обновление раз в минуту.
- **Handshake** — зелёный ≤ 180 с, оранжевый ≤ 24 ч, красный > 24 ч,
  серый «нет». В таблице цвет применяется к тексту и точке, в карточках —
  к рамке и фону (`stale-warn` / `stale-err`).
- **MAC** — берётся из ARP (`ip neigh`) только для клиентов локальной сети,
  кэш `/var/lib/awg-web/peer-info.json` (TTL 120 с, обновление раз в 45 с).
  Для внешних клиентов MAC недоступен — прочерк.
- **Внешний IP** — определяется через `api.ipify.org` / `icanhazip.com` /
  `ifconfig.me`, кэш 600 с, фоновый опрос раз в 120 с, fallback в
  `/var/lib/awg-web/last-external-ip`.
- **Локальный endpoint** — `detect_internal()` берёт адрес LAN-интерфейса и
  **исключает адреса `awg0`/`awg1`**. Иначе `ip route get 1.1.1.1` вернул бы
  `src 10.71.107.82`, и локальный конфиг клиента указывал бы на адрес внутри
  туннеля, недоступный до подключения. Переопределяется `INTERNAL_ENDPOINT`.
- **QR** — `qrencode`, страница с двумя кодами; **конфиги** — ZIP с двумя
  файлами (`<имя>.conf` и `<имя>-local.conf`).
- **Upstream** — редактор `awg1.conf`: проверка `awg-quick strip`,
  автодобавление `Table = off`, бэкап `awg1.conf.bak.<timestamp>`, рестарт
  `awg1`, ожидание handshake 25 с, откат при неудаче.
- **Перезагрузка RPi** — кнопка в шапке, команда `systemctl reboot --no-block`.

---

## 4. Типовые проблемы

### 4.1. Панель отвечает 401

- Неверный логин/пароль. Логин задан в `WEB_USER` (по умолчанию
  `admin`).
- Проверьте файл:
  ```bash
  sudo cat /opt/awg-web/web.pass
  sudo systemctl restart awg-web.service
  ```
- Если пароль меняли — рестарт обязателен: он читается при старте процесса.

### 4.2. Панель отвечает 429

Слишком много неудачных попыток с вашего IP. Подождите 10 минут или
сбросьте счётчик рестартом:

```bash
sudo systemctl restart awg-web.service
```

### 4.3. Панель не открывается или connection refused

```bash
sudo systemctl status awg-web.service --no-pager
sudo journalctl -u awg-web.service -n 50 --no-pager
ss -ltnp | grep 51821
```

Частые причины:

- не установлен `gunicorn` или не тот путь в `ExecStart`;
- нет/просрочен сертификат или неверные права на `server.key`;
- порт занят другим процессом;
- синтаксическая ошибка в `app.py` или модулях `awgweb/` — проверьте:
  `sudo python3 -m compileall -q /opt/awg-web`.

### 4.4. Клиент подключён, но нет handshake

```bash
awg show awg0
sudo journalctl -u awg-quick@awg0 -n 30 --no-pager
```

Проверьте:

- клиент импортировал именно тот конфиг (внешний/локальный endpoint);
- в локальном конфиге `Endpoint` — LAN-адрес роутера (`192.168.89.245`), а не
  `10.71.107.82` (адрес `awg1`) и не `0.0.0.0`;
- UDP `51820` доступен извне (проброс порта на домашнем роутере);
- `PublicKey` клиента совпадает с пиром в `awg0.conf`;
- `AllowedIPs` клиента — `10.8.0.X/32`, без пересечений;
- время на клиенте корректно (сильно сбитые часы ломают handshake).

Если локальный конфиг содержит `Endpoint = 10.71.107.82:51820`, он создан
старой версией панели (до исправления `detect_internal()`). Удалите такого
клиента и создайте заново — новый конфиг получит LAN-адрес.

### 4.5. `awg1` не поднимается или нет handshake провайдера

```bash
sudo systemctl status awg-quick@awg1 --no-pager
sudo journalctl -u awg-quick@awg1 -n 50 --no-pager
awg show awg1
```

Проверьте:

- `Table = off` присутствует;
- `Endpoint`, ключи и параметры обфускации (`Jc/Jmin/Jmax/S1–S4/H1–H4/i1`)
  совпадают с выданными провайдером;
- провайдер не сменил сервер;
- исходящий UDP не блокируется провайдером интернета.

### 4.6. Клиенты подключаются, но интернета нет

Проверьте по порядку:

```bash
sysctl net.ipv4.ip_forward                       # 1
ip rule show | grep 400                          # from 10.8.0.0/24 lookup awg_foreign
ip route show table 100 | head                   # default dev awg1
sudo iptables -t nat -S POSTROUTING | grep MASQUERADE
```

Частые причины:

- не сохранён NAT (`netfilter-persistent save`);
- нет policy-rule или `awg-rules.service` не запущен;
- в таблице 100 нет `default dev awg1`;
- клиентский DNS недоступен (в конфиге клиента `DNS` указывает на резолвер,
  доступный только через туннель).

### 4.7. Российские сайты идут через VPN

```bash
tail -20 /var/log/ru-routes-update.log
ip route show table 100 | grep -c 'via 192.168.89.1'
```

Если маршрутов мало/нет — восстановите из локального кэша (сеть не нужна):

```bash
sudo /usr/local/bin/update-ru-routes.sh --restore
```

Список хранится в `/var/lib/ru-routes/ru-aggregated.zone` и переживает
перезагрузку; `ru-routes.service` применяет его при старте (без сети), поэтому
таблица 100 не остаётся пустой, даже если туннель/DNS ещё не поднялись.
Скачивание нового списка делает `ru-routes-refresh.timer` каждые 6 часов
(и вручную — `update-ru-routes.sh`). При неудачном скачивании применяется
последний удачный кэш, старые маршруты не удаляются.

Причина сбоя может быть в недоступности `ipdeny.com`; проверьте
`curl -I https://www.ipdeny.com/ipblocks/data/aggregated/ru-aggregated.zone`.
Обновление инкрементальное: неизменённые маршруты не удаляются, поэтому
RU-трафик не проваливается в VPN. Обычно 1–3 с; полная заливка — только на
чистой системе. В логе смотрите строку
`Added N RU routes, removed M, unchanged K`.

### 4.8. После обновления ядра пропал VPN

DKMS-модуль не собрался под новое ядро.

```bash
dkms status
sudo systemctl status amneziawg-ensure-module.service --no-pager
sudo dkms autoinstall
sudo modprobe amneziawg
```

Если не помогает — установите заголовки под текущее ядро и перезагрузитесь:

```bash
sudo apt install linux-headers-$(uname -r)
sudo reboot
```

### 4.9. QR не открывается (500)

```bash
command -v qrencode || sudo apt install -y qrencode
```

### 4.10. Переименование отклонено

Имя должно соответствовать `^[\w-]{1,32}$`: буквы (включая кириллицу), цифры,
`_`, `-`, до 32 символов. Имя не должно совпадать с существующим.

### 4.11. Панель медленно открывается

Первый запрос после старта может занять ~0.6 с: панель определяет внешний IP.
Далее ~0.2 с. Если все провайдеры (`api.ipify.org`, `icanhazip.com`,
`ifconfig.me`) недоступны, используется последний известный IP из
`/var/lib/awg-web/last-external-ip`.

### 4.12. Растёт journal/логи

```bash
sudo journalctl --disk-usage
sudo journalctl --vacuum-time=14d
```

`/var/log/ru-routes-update.log` и `/var/log/amneziawg-ensure-module.log`
ротируются (второй — через logrotate). При необходимости добавьте logrotate
для RU-лога.

### 4.13. После входа панель снова просит пароль (iOS/Safari)

Симптом: пароль принят, страница открылась, но сразу появляется второе окно.

Причина: Safari на iOS запрашивает `/favicon.ico` и `/apple-touch-icon*.png`
отдельным процессом (`NetworkingExtension`) без Basic-кредов. Если ответить
`401` с `WWW-Authenticate`, браузер показывает второе окно пароля.

Проверка:

```bash
curl -sk -D - -o /dev/null https://192.168.89.245:51821/favicon.ico \
  | tr -d '\r' | head -5
```

Должно быть `204 No Content` и **не** должно быть `WWW-Authenticate`.
В актуальной версии панели (пакет `awgweb`) эти пути публичные; если у вас
старая версия — обновите панель:

```bash
sudo bash scripts/deploy-panel.sh panel
```

### 4.14. Пропал DNS или у клиентов «нет интернета» при живом RU

Проверьте резолверы роутера:

```bash
cat /etc/resolv.conf
getent hosts ya.ru
```

В этой инсталляции `/etc/resolv.conf` не привязан к туннелю:
`/etc/resolvconf.conf` задаёт `192.168.89.1` первым и `1.1.1.1` запасным.
В `awg1.conf` **не должно быть** строки `DNS = ...` — иначе `awg-quick`
перепишет резолверы эксклюзивно и при падении туннеля DNS умрёт.

Если у клиентов нет интернета, а RU-сайты открываются — смотрите таблицу 100:

```bash
ip route show table 100 | grep -E '^(default|blackhole)'
```

Норма: `default dev awg1` + `blackhole default metric 1024`. Если остался
только blackhole — туннель лежит; трафик клиентов намеренно отбрасывается
(fail-closed), чтобы не утекал напрямую мимо VPN. Поднимите туннель:

```bash
sudo systemctl start awg-quick@awg1
sudo systemctl restart awg-rules
```

### 4.15. После смены LAN пропал SSH/панель

Firewall разрешает `22` и `51821` только из `192.168.89.0/24` и `10.8.0.0/24`.
Если LAN переехал, добавьте новую подсеть (с консоли или через VPN):

```bash
sudo iptables -I INPUT 5 -s 192.168.88.0/24 -p tcp -m multiport --dports 22,51821 -j ACCEPT
sudo netfilter-persistent save
```

Проверка перед сохранением — `sudo iptables -S INPUT`. Не сохраняйте правила,
пока не убедились, что SSH с нового адреса работает.

---

## 5. Бэкапы

Бэкап делает `awg-backup.timer` ежедневно в 03:30 в `/var/backups/awg-router/`
(14 последних архивов, права `600`). В архив входят конфиги AWG, клиенты,
iptables, sysctl, юниты, скрипты, панель с сертами и снимок SQLite-базы.

```bash
sudo systemctl start awg-backup.service     # сделать сейчас
ls -lt /var/backups/awg-router | head
```

Вывоз с роутера (опционально): создайте `/etc/awg-backup.env`:

```bash
RSYNC_TARGET=user@backup-host:/backups/awg-router
```

и настройте SSH-ключ без пароля — архив будет копироваться туда же.

Ручной бэкап (если нужно всё и сразу):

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

Восстановление:

```bash
sudo tar xzf /root/awg-router-backup-YYYY-MM-DD.tgz -C /
sudo systemctl daemon-reload
sudo sysctl --system
sudo netfilter-persistent reload
sudo systemctl restart awg-quick@awg1 awg-quick@awg0 awg-rules.service awg-web.service
```

> В архиве лежат приватные ключи и пароль панели. Храните его с правами `600`
> и не выкладывайте в git/облако без шифрования.

---

## 6. Обновление панели

Перед деплоем локально прогоните проверки:

```bash
pytest
ruff check panel tests
```

Затем скопируйте каталог `panel/` и скрипт на роутер (с Mac; замените
`user` на своего SSH-пользователя):

```bash
scp -r panel scripts/deploy-panel.sh user@192.168.89.245:/tmp/
ssh user@192.168.89.245 \
  'echo <пароль_sudo> | sudo -S -p "" bash /tmp/deploy-panel.sh /tmp/panel'
```

Если репозиторий уже есть на роутере, достаточно выполнить там:

```bash
sudo bash scripts/deploy-panel.sh panel
```

Скрипт:

1. делает бэкап текущего `app.py` и пакета `awgweb/` → `*.bak.<timestamp>`;
2. проверяет синтаксис `app.py` и всех модулей `awgweb/`;
3. устанавливает `app.py` с правами `600` и владельцем `root` (или
   `PANEL_USER`), копирует пакет `awgweb/` (включая шаблоны);
4. перезапускает `awg-web.service` и проверяет `401` без пароля и `200`
   с паролем; при неудаче откатывает бэкап.

Каталог и логин для проверок скрипт берёт из переменных `PANEL_DIR` /
`WEB_USER` или из установленного `/etc/systemd/system/awg-web.service`
(по умолчанию `/opt/awg-web` и `admin`).

Ручной откат:

```bash
sudo cp -a /opt/awg-web/app.py.bak.<timestamp> /opt/awg-web/app.py
sudo rm -rf /opt/awg-web/awgweb
sudo cp -a /opt/awg-web/awgweb.bak.<timestamp> /opt/awg-web/awgweb
sudo systemctl restart awg-web.service
```

После обновления прогоните `sudo bash scripts/verify.sh`.

---

## 7. Смена пароля панели

```bash
printf '%s\n' 'НОВЫЙ_ПАРОЛЬ' | sudo tee /opt/awg-web/web.pass >/dev/null
sudo chown root:root /opt/awg-web/web.pass
sudo chmod 600 /opt/awg-web/web.pass
sudo systemctl restart awg-web.service
```

Рестарт также сбрасывает rate-limit. CSRF-токен изменится автоматически
(он выводится из пароля), старые открытые формы нужно обновить.

---

## 8. Замена TLS-сертификата

```bash
sudo openssl req -x509 -newkey rsa:4096 -nodes -days 3650 \
  -keyout /opt/awg-web/certs/server.key \
  -out /opt/awg-web/certs/server.crt \
  -subj "/CN=awg-router" \
  -addext "subjectAltName=IP:192.168.89.245,DNS:awg-router.local"
sudo chown root:root /opt/awg-web/certs/server.key /opt/awg-web/certs/server.crt
sudo chmod 600 /opt/awg-web/certs/server.key
sudo chmod 644 /opt/awg-web/certs/server.crt
sudo systemctl restart awg-web.service
```

Если меняете IP роутера — обновите SAN и юнит/конфиги.

---

## 9. Обновление системы

Security-обновления ставятся автоматически (`unattended-upgrades`, раз в сутки),
авторебут выключен. Ядро и остальное — вручную:

```bash
sudo apt update
sudo apt full-upgrade -y
sudo reboot
```

Часы при загрузке восстанавливаются из `/etc/fake-hwclock.data` (RTC нет),
затем `systemd-timesyncd` синхронизирует их по NTP. Журнал хранится в
`/var/log/journal` (`Storage=persistent`, до 200 МБ), поэтому после перезагрузки
доступна история прошлых загрузок:

```bash
journalctl --list-boots
journalctl -b -1 -p warning
```

После перезагрузки проверьте:

```bash
systemctl is-active awg-quick@awg0 awg-quick@awg1 awg-rules.service awg-web.service
awg show
sudo bash scripts/verify.sh
```

`amneziawg-ensure-module.service` пересоберёт DKMS-модуль под новое ядро,
apt-хук сделает это заранее при установке пакетов ядра.

---

## 10. Мониторинг и самовосстановление

`awg-healthcheck.timer` запускает `/usr/local/bin/awg-healthcheck.sh` раз в
минуту. Проверки и действия:

| Что | Условие | Действие |
|---|---|---|
| awg1 | ping через туннель не проходит и handshake не обновился | `restart awg-quick@awg1` + `awg-rules` |
| awg1 | юнит в `failed` | `start awg-quick@awg1` |
| таблица 100 | нет `default dev awg1` при живом интерфейсе | `restart awg-rules` |
| таблица 100 | нет blackhole-страховки | `restart awg-rules` |
| RU | меньше 1000 маршрутов | `update-ru-routes.sh --restore` |
| панель | `/healthz` не 200 | `restart awg-web` |

Действия ограничены кулдауном 10 минут на компонент; журнал —
`/var/log/awg-health.log` (ротация 1 МБ). Остановленный вручную туннель
healthcheck не воскрешает.

Алерты (опционально): положите исполняемый `/etc/awg-alert.sh`, он получит
текст первым аргументом. Пример для Telegram:

```bash
#!/bin/bash
TOKEN=...; CHAT=...
curl -s --max-time 5 "https://api.telegram.org/bot$TOKEN/sendMessage" \
  -d chat_id="$CHAT" -d text="awg-router: $*" >/dev/null
```

`scripts/verify.sh` остаётся read-only проверкой для ручного запуска:

```bash
sudo bash scripts/verify.sh
```

---

## 11. Безопасность

- **Host-firewall включён**: `INPUT DROP`, SSH `22`, HTTP-редирект `80` и панель
  `51821` — только из `192.168.89.0/24` и VPN `10.8.0.0/24`, UDP `51820` — из
  интернета (клиенты), `FORWARD` — только из `10.8.0.0/24`.
  Шаблон: `config/iptables.rules.v4`.
  Если поменялся LAN — обновите правила, иначе потеряете SSH:

  ```bash
  sudo iptables -S INPUT
  sudo netfilter-persistent save
  ```

- **fail2ban** банит через nftables (`banaction = nftables`); старый `ufw`-
  бэкенд не работал, потому что ufw удалён.
- `unattended-upgrades` ставит только security-обновления; авторебут выключен
  (`Automatic-Reboot "false"`), ядро применяется после ручной перезагрузки.
- Панель пока работает от `root` — это известное ограничение; вынос в
  отдельного пользователя с sudoers — следующий шаг.
- Панель не публикуйте в интернет; доступ — из LAN или через VPN.
- Пароль — длинный, уникальный; файл `web.pass` — `600`.
- TLS самоподписанный: это защищает канал от пассивного прослушивания,
  но не от подмены. Для строгой проверки добавьте свой CA в доверенные.
- Приватные ключи (`awg0.conf`, `awg1.conf`, `clients/*.conf`,
  `certs/server.key`) — только `600`, владелец `root`.
- Старые артефакты установщика из `/root/awg` упакованы в
  `/root/awg-installer-archive-*.tgz` (`600`).
- Бэкапы содержат секреты — храните их зашифрованными.

---

## См. также

- [README.md](../README.md) — обзор проекта, архитектура, тесты.
- [INSTALL.md](INSTALL.md) — установка с нуля.
- [docs/README.md](README.md) — навигация по всей документации.
- [AI_DISCLOSURE.md](../AI_DISCLOSURE.md) — участие ИИ и проверка.
