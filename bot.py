#!/usr/bin/env python3
"""Свой Telegram-бот для копирования трейдеров Hyperliquid на OKX.

Работает на вашем сервере рядом со службой торговли (vendor/autotrade_live.py)
и слушается только вас (TG_OWNER_ID). Через него вы:
- добавляете и удаляете трейдеров (адреса Hyperliquid 0x…) — бот торгует
  только по ним;
- включаете и выключаете торговлю («Старт» / «Стоп»);
- смотрите состояние: капитал, позиции, сделки, ошибки;
- получаете сообщения о входах, выходах и сбоях;
- обновляете программу (только по вашей кнопке).

Ключ OKX боту не нужен и ему не передаётся: он лежит только у службы
торговли (/etc/copytrade.env). Бот лишь пишет в каталог данных выбор
владельца (switch.json, kept_added.json, kept_removed.json) и читает оттуда
состояние службы.

Бесплатно, «как есть», без гарантий — см. README.md.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

APP = os.path.dirname(os.path.abspath(__file__))
WALLET = re.compile(r"0x[0-9a-fA-F]{40}")
ALIVE_MS = 120_000          # служба пишет state.json не реже раза в минуту
POLL_EVENTS_SEC = 5         # как часто смотреть новые строки журнала службы
TRADERS_MAX = 50            # трейдеров в списке — не больше (служба опрашивает их по кругу)

DISCLAIMER = (
    "⚠️ Прежде чем начать\n\n"
    "Программа бесплатная и даётся «как есть», без каких-либо гарантий.\n\n"
    "• Торговля фьючерсами может привести к потере всех средств на счёте.\n"
    "• Сервер, ключ OKX, выбор трейдеров, запуск и остановка — ваши; автор "
    "программы не управляет вашим счётом и не видит ваших ключей.\n"
    "• Автор не отвечает за убытки, ошибки программы и сбои бирж.\n"
    "• Налоги и соблюдение правил OKX и законов вашей страны — на вас.\n\n"
    "Нажимая «Принимаю», вы подтверждаете, что понимаете это."
)

BTN_ADD, BTN_LIST, BTN_START, BTN_STOP, BTN_STATUS, BTN_UPDATE = (
    "➕ Добавить трейдера", "📋 Трейдеры", "▶️ Старт", "⏹ Стоп", "📊 Состояние", "🔄 Обновить")
BUTTONS = (BTN_ADD, BTN_LIST, BTN_START, BTN_STOP, BTN_STATUS, BTN_UPDATE)
KEYBOARD = {"keyboard": [[{"text": BTN_STATUS}], [{"text": BTN_ADD}, {"text": BTN_LIST}],
                         [{"text": BTN_START}, {"text": BTN_STOP}], [{"text": BTN_UPDATE}]],
            "resize_keyboard": True, "is_persistent": True}

# Строки журнала службы, о которых стоит написать сразу.
NOTIFY = ("вход ", "закрыта ", "закрываю позицию", "ключ OKX", "сбой", "стоп-кран", "не отвечает",
          "снова отвечает", "ордер не принят", "вслед за трейдером", "не приня", "нет ключа")


# ── файлы каталога данных ────────────────────────────────────────────────────

def read_json(path: str, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path: str, obj: Any) -> None:
    """Атомарно и только владельцу (600)."""
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def stamps(data: str, name: str) -> dict[str, int]:
    got = read_json(os.path.join(data, name), {})
    return {w: int(t) for w, t in got.items() if isinstance(w, str) and isinstance(t, (int, float))} \
        if isinstance(got, dict) else {}


def saved(data: str) -> list[str]:
    """Сохранённые трейдеры — как их видит служба (kept_rows): добавлен позже,
    чем удалён."""
    added, removed = stamps(data, "kept_added.json"), stamps(data, "kept_removed.json")
    return sorted((w for w, t in added.items() if t > removed.get(w, -1)), key=lambda w: added[w])


def add_trader(data: str, wallet: str, now_ms: int) -> str:
    """Добавить трейдера: '' — добавлен; иначе причина отказа."""
    w = wallet.strip()
    if not WALLET.fullmatch(w):
        return "Это не адрес Hyperliquid: нужен 0x и 40 знаков 0–9, a–f."
    w = w.lower()
    have = saved(data)
    if w in have:
        return "Этот трейдер уже в списке."
    if len(have) >= TRADERS_MAX:
        return f"В списке уже {TRADERS_MAX} трейдеров — сначала удалите кого-нибудь."
    added = stamps(data, "kept_added.json")
    added[w] = max(now_ms, stamps(data, "kept_removed.json").get(w, 0) + 1)
    write_json(os.path.join(data, "kept_added.json"), added)
    return ""


def remove_trader(data: str, wallet: str, now_ms: int) -> bool:
    w = wallet.lower()
    if w not in saved(data):
        return False
    removed = stamps(data, "kept_removed.json")
    removed[w] = max(now_ms, stamps(data, "kept_added.json").get(w, 0))
    write_json(os.path.join(data, "kept_removed.json"), removed)
    return True


def is_on(data: str) -> bool:
    got = read_json(os.path.join(data, "switch.json"), {})
    return isinstance(got, dict) and got.get("on") is True


def set_on(data: str, on: bool, now_ms: int) -> None:
    write_json(os.path.join(data, "switch.json"), {"on": on, "at": now_ms // 1000})


def accepted(data: str) -> bool:
    return os.path.exists(os.path.join(data, "accepted.json"))


# ── тексты ───────────────────────────────────────────────────────────────────

def short(w: str) -> str:
    return f"{w[:6]}…{w[-4:]}" if len(w) > 12 else w


def num(v: Any) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if x == x and abs(x) != float("inf") else 0.0


def money(v: float, sign: bool = False) -> str:
    s = f"{v:+,.2f}" if sign else f"{v:,.2f}"
    return s.replace(",", " ") + " $"


def trades(data: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        with open(os.path.join(data, "live", "trades.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    t = json.loads(line)
                except ValueError:
                    continue
                if isinstance(t, dict):
                    out.append(t)
    except OSError:
        pass
    return out


def status_text(data: str, now_ms: int) -> str:
    st = read_json(os.path.join(data, "live", "state.json"), None)
    lines = [f"Торговля: {'▶️ включена' if is_on(data) else '⏹ остановлена'}"]
    if not isinstance(st, dict):
        lines.append("Служба торговли ещё не записала состояние — проверьте через минуту.")
        return "\n".join(lines)
    beat = int(num(st.get("heartbeat")))
    alive = beat > 0 and now_ms - beat < ALIVE_MS
    lines.append("Служба: ✅ работает" if alive else "Служба: ❌ не отвечает (sudo systemctl status copytrade)")
    if st.get("error"):
        lines.append(f"Ошибка: {str(st['error'])[:300]}")
    kp = st.get("key_problem")
    if isinstance(kp, dict) and kp.get("why"):
        lines.append(f"OKX не принимает ордера: {str(kp['why'])[:300]}")
    lines.append(f"Капитал OKX: {money(num(st.get('equity')))}" + (" (демо-счёт)" if st.get("simulated") else ""))
    sc = st.get("scan")
    if isinstance(sc, dict):
        lines.append(f"Опрос трейдеров: в круге {int(num(sc.get('wallets')))}, с копиями {int(num(sc.get('hot')))}"
                     + ("" if sc.get("ok") is not False else " — Hyperliquid не ответил"))
    opens = [o for o in st.get("opens") or [] if isinstance(o, dict)]
    lines.append(f"\nПозиции бота: {len(opens)}")
    for o in opens:
        lines.append(f"• {o.get('inst')} {'лонг' if num(o.get('side')) > 0 else 'шорт'} — {money(num(o.get('upl')), True)}"
                     f", трейдер {short(str(o.get('wallet') or '?'))}")
    done = trades(data)
    if done:
        lines.append(f"\nСделок: {len(done)}, итог {money(sum(num(t.get('pnl')) for t in done), True)}")
        for t in done[-5:]:
            lines.append(f"• {t.get('inst')} {'лонг' if num(t.get('side')) > 0 else 'шорт'} "
                         f"{money(num(t.get('pnl')), True)} — {t.get('why', '')}")
    else:
        lines.append("\nЗакрытых сделок пока нет.")
    sk = st.get("last_skip")
    if isinstance(sk, dict) and sk.get("why"):
        lines.append(f"\nПоследний пропуск: {str(sk['why'])[:200]}")
    return "\n".join(lines)


def list_text(data: str) -> tuple[str, list[list[dict[str, str]]]]:
    have = saved(data)
    if not have:
        return ("Трейдеров нет — бот не входит в сделки.\nНажмите «➕ Добавить трейдера» и пришлите адрес 0x…", [])
    stats = read_json(os.path.join(data, "kept.json"), {})
    rows = {r.get("wallet"): r for r in (stats.get("kept") or []) if isinstance(r, dict)} if isinstance(stats, dict) else {}
    lines = [f"Трейдеров: {len(have)} (бот входит только по их сделкам)"]
    buttons = []
    for w in have:
        r = rows.get(w) or {}
        lines.append(f"• {w}\n  с ботом: сделок {int(num(r.get('trades')))}, итог {money(num(r.get('pnl')), True)}")
        buttons.append([{"text": f"🗑 Удалить {short(w)}", "callback_data": f"rm:{w}"}])
    return "\n".join(lines), buttons


def new_events(data: str, seen: str) -> tuple[list[str], str]:
    """Новые строки журнала службы после seen (последняя уже отправленная) —
    только важные (NOTIFY). → (отправить, новая отметка)."""
    st = read_json(os.path.join(data, "live", "state.json"), None)
    ev = [e for e in (st.get("events") or []) if isinstance(e, str)] if isinstance(st, dict) else []
    if not ev:
        return [], seen
    # Первый запуск (отметки нет) — старое не пересылаем; отметка ушла из журнала
    # (больше 50 новых строк) — весь журнал.
    fresh = ev[ev.index(seen) + 1:] if seen in ev else ([] if not seen else ev)
    return [e for e in fresh if any(k in e for k in NOTIFY)], ev[-1]


# ── Telegram ─────────────────────────────────────────────────────────────────

class Telegram:
    def __init__(self, token: str) -> None:
        self.base = f"https://api.telegram.org/bot{token}/"

    def __call__(self, method: str, **params: Any) -> Any:
        req = urllib.request.Request(self.base + method, data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        timeout = int(params.get("timeout", 0)) + 15
        with urllib.request.urlopen(req, timeout=timeout) as r:
            got = json.loads(r.read())
        if not got.get("ok"):
            raise RuntimeError(str(got.get("description"))[:200])
        return got.get("result")


class Bot:
    def __init__(self, api: Callable[..., Any], owner: int, data: str,
                 clock: Callable[[], float] = time.time, app: str = APP) -> None:
        self.api, self.owner, self.data, self.clock, self.app = api, owner, data, clock, app
        self.waiting = False   # ждём адрес трейдера после «Добавить»
        got = read_json(os.path.join(data, "bot_seen.json"), {})
        self.seen = str(got.get("last") or "") if isinstance(got, dict) else ""

    def now_ms(self) -> int:
        return int(self.clock() * 1000)

    def say(self, text: str, inline: list[list[dict[str, str]]] | None = None) -> None:
        markup = {"inline_keyboard": inline} if inline else KEYBOARD
        self.api("sendMessage", chat_id=self.owner, text=text[:4000], reply_markup=markup,
                 disable_web_page_preview=True)

    def handle(self, upd: dict[str, Any]) -> bool:
        """Одно обновление Telegram; True — нужно перезапуститься (обновление)."""
        cb = upd.get("callback_query")
        if isinstance(cb, dict):
            if (cb.get("from") or {}).get("id") != self.owner:
                return False
            self.api("answerCallbackQuery", callback_query_id=cb.get("id"))
            return self.on_button(str(cb.get("data") or ""))
        msg = upd.get("message")
        if not isinstance(msg, dict) or (msg.get("from") or {}).get("id") != self.owner \
                or (msg.get("chat") or {}).get("id") != self.owner:
            return False   # чужим — молчим
        text = str(msg.get("text") or "").strip()
        if not accepted(self.data):
            self.say(DISCLAIMER, [[{"text": "✅ Принимаю", "callback_data": "accept"}]])
            return False
        if self.waiting and text not in BUTTONS:
            self.waiting = False
            m = WALLET.search(text)   # адрес можно прислать и ссылкой (…/0x…)
            cand = m.group(0) if m else text
            why = add_trader(self.data, cand, self.now_ms())
            self.say(why or f"✅ Трейдер {cand.lower()} добавлен. Бот входит по его новым позициям, пока "
                            "торговля включена.")
            return False
        self.waiting = False
        if text == BTN_ADD:
            self.waiting = True
            self.say("Пришлите адрес трейдера на Hyperliquid (0x и 40 знаков).")
        elif text == BTN_LIST:
            body, buttons = list_text(self.data)
            self.say(body, buttons or None)
        elif text == BTN_START:
            set_on(self.data, True, self.now_ms())
            self.say("▶️ Торговля включена: бот входит по новым позициям ваших трейдеров."
                     + ("" if saved(self.data) else "\nНо трейдеров пока нет — добавьте их."))
        elif text == BTN_STOP:
            set_on(self.data, False, self.now_ms())
            self.say("⏹ Торговля остановлена: новых входов нет; открытые позиции бот ведёт вслед за "
                     "трейдерами до их выхода.")
        elif text == BTN_UPDATE:
            return self.update()
        elif text == BTN_STATUS or text in ("/start", "/status"):
            self.say(status_text(self.data, self.now_ms()))
        else:
            self.say("Выберите действие кнопками внизу.")
        return False

    def on_button(self, data: str) -> bool:
        if data == "accept":
            write_json(os.path.join(self.data, "accepted.json"), {"at": self.now_ms()})
            self.say("Спасибо. Добавьте трейдеров («➕ Добавить трейдера») и нажмите «▶️ Старт».")
        elif data.startswith("rm:") and accepted(self.data):
            w = data[3:]
            self.say(f"🗑 Трейдер {short(w)} удалён: новых входов по нему нет; его открытую копию бот "
                     "доведёт до конца." if remove_trader(self.data, w, self.now_ms()) else "Этого трейдера уже нет в списке.")
        return False

    def update(self) -> bool:
        """Обновить программу из репозитория (git pull): служба торговли
        перезапустится сама, когда увидит новый код; бот — следом."""
        try:
            # Без вопросов логина: репозиторий закрыт — отказ сразу, а не ожидание ввода.
            got = subprocess.run(["git", "-C", self.app, "pull", "--ff-only"], capture_output=True, text=True,
                                 timeout=120, check=False, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        except (OSError, subprocess.SubprocessError) as e:
            self.say(f"Обновить не вышло: {e}")
            return False
        out = (got.stdout + got.stderr).strip()[-500:]
        if got.returncode != 0:
            self.say(f"Обновить не вышло — новой версии не получить (нет сети или обновления больше не "
                     f"раздаются). Программа работает как прежде, ничего не сломано.\n{out}")
            return False
        if "Already up to date" in out or "Уже актуально" in out:
            self.say("Обновлений нет — у вас последняя версия.")
            return False
        self.say("🔄 Обновлено. Служба торговли и бот перезапускаются сами (позиции на бирже не трогаются).")
        return True

    def notify(self) -> None:
        sent, self.seen = new_events(self.data, self.seen)
        for line in sent[-10:]:
            self.say("🔔 " + line)
        write_json(os.path.join(self.data, "bot_seen.json"), {"last": self.seen})


def main() -> int:
    token, owner = os.environ.get("TG_BOT_TOKEN", ""), os.environ.get("TG_OWNER_ID", "")
    data = os.environ.get("COPYTRADE_DIR", "/var/lib/copytrade")
    if not token or not owner.isdigit():
        print("нет TG_BOT_TOKEN или TG_OWNER_ID (в /etc/copytrade-bot.env)", flush=True)
        return 1
    os.umask(0o077)
    os.makedirs(os.path.join(data, "live"), exist_ok=True)
    api = Telegram(token)
    bot = Bot(api, int(owner), data)
    offset, last_notify = 0, 0.0
    print("[BOT] запущен", flush=True)
    while True:
        try:
            ups = api("getUpdates", offset=offset, timeout=POLL_EVENTS_SEC,
                      allowed_updates=["message", "callback_query"])
            for u in ups or []:
                offset = max(offset, int(u.get("update_id", 0)) + 1)
                if bot.handle(u):
                    api("getUpdates", offset=offset, timeout=0)   # подтвердить, чтобы после рестарта не повторить
                    return 0
            if time.time() - last_notify >= POLL_EVENTS_SEC:
                last_notify = time.time()
                if accepted(data):
                    bot.notify()
        except (OSError, RuntimeError, ValueError, urllib.error.URLError) as e:
            print(f"[BOT] сбой: {str(e)[:200]}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
