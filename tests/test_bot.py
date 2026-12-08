"""Telegram-бот управления: только владелец, предупреждение до начала,
трейдеры — так, как их видит служба торговли, «Старт»/«Стоп», состояние,
уведомления и обновление.

    python3 -m unittest discover -s tests
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "vendor"))
import autotrade_live as lv  # noqa: E402
import bot  # noqa: E402

OWNER = 777
A = "0x" + "a" * 40
B = "0xB" + "b" * 39
NOW = 1_800_000_000.0


def msg(text, who=OWNER, chat=None):
    return {"message": {"from": {"id": who}, "chat": {"id": chat if chat is not None else who}, "text": text}}


def button(data, who=OWNER):
    return {"callback_query": {"id": "c1", "from": {"id": who}, "data": data}}


class BotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = self.tmp.name
        os.makedirs(os.path.join(self.data, "live"))
        self.sent = []
        self.t = [NOW]

        def api(method, **kw):
            self.sent.append((method, kw))
            return True
        self.bot = bot.Bot(api, OWNER, self.data, clock=lambda: self.t[0], app=self.data)

    def texts(self):
        return [kw["text"] for m, kw in self.sent if m == "sendMessage"]

    def accept(self):
        self.bot.handle(button("accept"))
        self.sent.clear()

    def test_strangers_ignored(self):
        self.bot.handle(msg("/start", who=5))
        self.bot.handle(msg("/start", who=OWNER, chat=-100))   # в чужой группе — тоже нет
        self.bot.handle(button("accept", who=5))
        self.assertEqual(self.sent, [])
        self.assertFalse(bot.accepted(self.data))

    def test_disclaimer_first_then_menu(self):
        self.bot.handle(msg(bot.BTN_START))
        self.assertIn("«как есть»", self.texts()[0])
        self.assertFalse(bot.is_on(self.data), "до согласия — ничего не включается")
        self.bot.handle(button("accept"))
        self.assertTrue(bot.accepted(self.data))
        self.assertEqual(os.stat(os.path.join(self.data, "accepted.json")).st_mode & 0o777, 0o600)

    def test_add_list_remove_as_service_sees_it(self):
        self.accept()
        self.bot.handle(msg(bot.BTN_ADD))
        self.bot.handle(msg("не адрес"))
        self.assertIn("Это не адрес", self.texts()[-1])
        self.bot.handle(msg(bot.BTN_ADD))
        self.bot.handle(msg(f"https://app.hyperliquid.xyz/explorer/address/{B}"))
        self.assertIn("добавлен", self.texts()[-1])
        self.bot.handle(msg(bot.BTN_ADD))
        self.bot.handle(msg(A))
        self.bot.handle(msg(bot.BTN_ADD))
        self.bot.handle(msg(A))
        self.assertIn("уже в списке", self.texts()[-1])
        self.assertEqual(bot.saved(self.data), [B.lower(), A], "в нижнем регистре, по порядку добавления")
        self.assertEqual(sorted(lv.kept_rows(self.data)), sorted([A, B.lower()]), "служба видит тех же")
        self.bot.handle(msg(bot.BTN_LIST))
        _, kw = self.sent[-1]
        self.assertEqual(len(kw["reply_markup"]["inline_keyboard"]), 2)
        self.t[0] += 1
        self.bot.handle(button(f"rm:{A}"))
        self.assertIn("удалён", self.texts()[-1])
        self.assertEqual(bot.saved(self.data), [B.lower()])
        self.assertEqual(sorted(lv.kept_rows(self.data)), [B.lower()], "служба тоже больше не торгует с ним")
        self.bot.handle(button(f"rm:{A}"))
        self.assertIn("уже нет", self.texts()[-1])
        self.t[0] += 1
        self.bot.handle(msg(bot.BTN_ADD))
        self.bot.handle(msg(A))
        self.assertIn(A, lv.kept_rows(self.data), "снова добавлен — снова торгует")

    def test_traders_limit(self):
        for i in range(bot.TRADERS_MAX):
            self.assertEqual(bot.add_trader(self.data, f"0x{i:040x}", 1000 + i), "")
        self.assertIn("уже", bot.add_trader(self.data, A, 5000))

    def test_start_stop(self):
        self.accept()
        self.bot.handle(msg(bot.BTN_START))
        self.assertTrue(bot.is_on(self.data))
        self.assertIn("трейдеров пока нет", self.texts()[-1])
        self.assertTrue(lv.Trader.is_on(mock.Mock(switch=os.path.join(self.data, "switch.json"))), "служба видит «Старт»")
        self.bot.handle(msg(bot.BTN_STOP))
        self.assertFalse(bot.is_on(self.data))

    def test_status(self):
        self.accept()
        self.bot.handle(msg(bot.BTN_STATUS))
        self.assertIn("ещё не записала", self.texts()[-1])
        st = {"heartbeat": int(NOW * 1000) - 10_000, "equity": 1234.5, "error": "",
              "key_problem": {"why": "ключу закрыт рынок"}, "scan": {"wallets": 3, "hot": 1, "ok": True},
              "opens": [{"inst": "BTC-USDT-SWAP", "side": 1, "upl": 12.3, "wallet": A}, "мусор"],
              "last_skip": {"why": "цена хуже 0,7 %"}}
        with open(os.path.join(self.data, "live", "state.json"), "w", encoding="utf-8") as f:
            json.dump(st, f)
        with open(os.path.join(self.data, "live", "trades.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"inst": "ETH-USDT-SWAP", "side": -1, "pnl": 5.5, "why": "трейдер вышел"}) + "\n{испорчено\n")
        text = bot.status_text(self.data, int(NOW * 1000))
        for part in ("работает", "1 234.50 $", "ключу закрыт рынок", "в круге 3", "Позиции бота: 1",
                     "BTC-USDT-SWAP лонг — +12.30 $", "Сделок: 1, итог +5.50 $", "цена хуже 0,7 %"):
            self.assertIn(part, text)
        self.assertIn("не отвечает", bot.status_text(self.data, int(NOW * 1000) + bot.ALIVE_MS))

    def test_notify_only_new_important(self):
        path = os.path.join(self.data, "live", "state.json")

        def events(*ev):
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"events": list(ev)}, f)
        events("2026 вход BTC лонг", "2026 сохранённые трейдеры — …")
        self.bot.notify()
        self.assertEqual(self.texts(), [], "первый запуск — старое не пересылаем")
        events("2026 вход BTC лонг", "2026 сохранённые трейдеры — …", "2026 закрыта BTC лонг: трейдер вышел",
               "2026 трейдеры на сутки: 0 из 0", "2026 ключ OKX не принят: 50113")
        self.bot.notify()
        self.assertEqual(self.texts(), ["🔔 2026 закрыта BTC лонг: трейдер вышел", "🔔 2026 ключ OKX не принят: 50113"])
        again = bot.Bot(lambda *a, **k: None, OWNER, self.data)
        self.assertEqual(again.seen, "2026 ключ OKX не принят: 50113", "отметка переживает перезапуск")

    def test_update(self):
        self.accept()
        for out, code, want, restart in (("Already up to date.", 0, "Обновлений нет", False),
                                         ("Fast-forward\n bot.py | 2 +-", 0, "Обновлено", True),
                                         ("fatal: not a git repository", 128, "не вышло", False)):
            with mock.patch.object(bot.subprocess, "run",
                                   return_value=subprocess.CompletedProcess([], code, out, "")):
                self.assertEqual(self.bot.handle(msg(bot.BTN_UPDATE)), restart, out)
            self.assertIn(want, self.texts()[-1])


if __name__ == "__main__":
    unittest.main()
