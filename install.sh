#!/usr/bin/env bash
# Установка copytrade-bot на свой сервер (Debian или Ubuntu), от root:
#
#     curl -fsSL https://raw.githubusercontent.com/vadymdota2-rgb/bot/main/install.sh | bash        # вошли как root
#     curl -fsSL https://raw.githubusercontent.com/vadymdota2-rgb/bot/main/install.sh | sudo bash   # иначе
#
# Что делает: ставит python3 и git; заводит системного пользователя copytrade;
# кладёт программу в /opt/copytrade-bot; спрашивает ключ OKX (только права
# «Торговля»), токен вашего Telegram-бота и ваш номер в Telegram; пишет их в
# /etc/copytrade.env и /etc/copytrade-bot.env (только root, 600); запускает
# две службы: copytrade (торговля) и copytrade-bot (ваш Telegram-бот).
# Повторный запуск — переустановка: прежние ключи можно оставить.
#
# Бесплатно, «как есть», без гарантий — см. README.md.
set -euo pipefail

REPO="${COPYTRADE_REPO:-https://github.com/vadymdota2-rgb/bot.git}"
APP=/opt/copytrade-bot
DATA=/var/lib/copytrade
RUN_AS=copytrade
ENV_TRADE=/etc/copytrade.env
ENV_BOT=/etc/copytrade-bot.env

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
die() { printf '\n\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "Нужны права root: добавьте sudo — curl -fsSL https://raw.githubusercontent.com/vadymdota2-rgb/bot/main/install.sh | sudo bash"
command -v systemctl >/dev/null || die "Нужен Linux с systemd (Debian 12/13 или Ubuntu 22.04+)."
# Вопросы — с клавиатуры, даже когда сам скрипт пришёл через curl | bash.
exec 3</dev/tty || die "Нет терминала для вопросов: запустите скрипт в консоли сервера."

say "1/5. Пакеты: python3, git"
apt-get update -qq
apt-get install -y -qq python3 git ca-certificates >/dev/null
# Точные часы: OKX отклоняет запросы, когда часы сервера ушли больше чем на 30 с.
timedatectl set-ntp true 2>/dev/null || true
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || die "Нужен Python 3.10 или новее."

say "2/5. Пользователь $RUN_AS и программа в $APP"
id -u "$RUN_AS" >/dev/null 2>&1 || useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin "$RUN_AS"
if [ -d "$APP/.git" ]; then
    # Новой версии не получить (нет сети, репозиторий закрыт) — ставим с той, что есть.
    runuser -u "$RUN_AS" -- env GIT_TERMINAL_PROMPT=0 git -C "$APP" pull --ff-only -q \
        || echo "Новую версию не получить — переустановка с уже скачанной."
else
    GIT_TERMINAL_PROMPT=0 git clone -q --depth 1 "$REPO" "$APP" || die "Программу не скачать: нет сети или доступа к репозиторию."
fi
chown -R "$RUN_AS:$RUN_AS" "$APP"
install -d -m 700 -o "$RUN_AS" -g "$RUN_AS" "$DATA" "$DATA/live"
# Пустая «база бота»: отбора кандидатов нет — торговля только по вашим трейдерам.
runuser -u "$RUN_AS" -- python3 - "$DATA/empty.db" <<'PY'
import sqlite3, sys
con = sqlite3.connect(sys.argv[1])
con.execute("CREATE TABLE IF NOT EXISTS hl_fills (tid INTEGER PRIMARY KEY, wallet TEXT, coin TEXT, ts INTEGER, "
            "dir_code INTEGER, flat INTEGER, closed_pnl_nanos INTEGER, start_pos_nanos INTEGER, sz TEXT, side TEXT, "
            "px TEXT, account_value_nanos INTEGER)")
con.commit()
con.close()
PY

ask() {   # ask <вопрос> <переменная> [скрыто]
    local v=""
    while [ -z "$v" ]; do
        if [ "${3:-}" = hidden ]; then read -r -s -p "$1: " v <&3; echo; else read -r -p "$1: " v <&3; fi
        v="$(printf '%s' "$v" | tr -d '[:space:]')"
    done
    printf -v "$2" '%s' "$v"
}

say "3/5. Ключ OKX"
keep=""
if [ -s "$ENV_TRADE" ]; then read -r -p "Ключ OKX уже введён. Оставить прежний? [Y/n] " keep <&3; fi
if [ "${keep,,}" = n ] || [ ! -s "$ENV_TRADE" ]; then
    echo "Создайте ключ API в OKX: права — только «Торговля» (без вывода!), привязка к IP этого сервера."
    echo "IP сервера: $(curl -fsS -4 --max-time 5 https://api.ipify.org 2>/dev/null || echo 'не узнать — посмотрите в панели хостинга')"
    ask "API key" OKX_KEY
    ask "Secret key (ввод не виден)" OKX_SECRET hidden
    ask "Passphrase (ввод не виден)" OKX_PASS hidden
    demo=""
    read -r -p "Это ключ демо-счёта OKX (учебные деньги)? [y/N] " demo <&3
    umask 077
    printf 'OKX_API_KEY=%s\nOKX_API_SECRET=%s\nOKX_API_PASSPHRASE=%s\n' "$OKX_KEY" "$OKX_SECRET" "$OKX_PASS" > "$ENV_TRADE"
    if [ "${demo,,}" = y ]; then echo 'OKX_SIMULATED=1' >> "$ENV_TRADE"; fi
    unset OKX_KEY OKX_SECRET OKX_PASS
fi
chown root:root "$ENV_TRADE"; chmod 600 "$ENV_TRADE"

say "4/5. Ваш Telegram-бот"
keep=""
if [ -s "$ENV_BOT" ]; then read -r -p "Бот уже настроен. Оставить прежний? [Y/n] " keep <&3; fi
if [ "${keep,,}" = n ] || [ ! -s "$ENV_BOT" ]; then
    echo "Создайте бота у @BotFather в Telegram (/newbot) и пришлите сюда его токен."
    echo "Свой номер в Telegram узнайте у @userinfobot (цифры, «Id»)."
    ask "Токен бота (ввод не виден)" TG_TOKEN hidden
    ask "Ваш номер в Telegram" TG_OWNER
    [[ "$TG_OWNER" =~ ^[0-9]+$ ]] || die "Номер в Telegram — только цифры."
    umask 077
    printf 'TG_BOT_TOKEN=%s\nTG_OWNER_ID=%s\n' "$TG_TOKEN" "$TG_OWNER" > "$ENV_BOT"
    unset TG_TOKEN
fi
chown root:root "$ENV_BOT"; chmod 600 "$ENV_BOT"

say "5/5. Службы"
cat > /etc/systemd/system/copytrade.service <<UNIT
[Unit]
Description=copytrade: копирование трейдеров Hyperliquid на OKX
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_AS
Group=$RUN_AS
WorkingDirectory=$DATA
EnvironmentFile=$ENV_TRADE
Environment=PYTHONDONTWRITEBYTECODE=1
# Как у службы автоторговли Wallet Tracker: код обновился — служба выходит сама,
# systemd поднимает новую; больше 550 МБ — сама перезапускается (предел — 768 МБ).
ExecStart=/usr/bin/python3 -I $APP/vendor/autotrade_live.py --db $DATA/empty.db --dir $DATA
Restart=always
RestartSec=10
UMask=0077
MemoryMax=768M
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
PrivateDevices=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
SystemCallArchitectures=native
CapabilityBoundingSet=
LockPersonality=yes
ReadWritePaths=$DATA

[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/systemd/system/copytrade-bot.service <<UNIT
[Unit]
Description=copytrade-bot: ваш Telegram-бот управления
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_AS
Group=$RUN_AS
EnvironmentFile=$ENV_BOT
Environment=COPYTRADE_DIR=$DATA
Environment=PYTHONDONTWRITEBYTECODE=1
WorkingDirectory=$DATA
ExecStart=/usr/bin/python3 -I $APP/bot.py
Restart=always
RestartSec=5
UMask=0077
MemoryMax=150M
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
PrivateDevices=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
SystemCallArchitectures=native
CapabilityBoundingSet=
LockPersonality=yes
ReadWritePaths=$DATA $APP

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable -q copytrade copytrade-bot
systemctl restart copytrade copytrade-bot

say "Готово."
echo "Откройте своего бота в Telegram и нажмите /start."
echo "Состояние служб: systemctl status copytrade copytrade-bot"
echo "Журнал торговли: journalctl -u copytrade -f"
