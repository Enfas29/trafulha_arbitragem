"""Check Telegram entity boundaries and literal legacy delivery, without network."""
import os
import unittest
from unittest.mock import Mock, patch

import paper_v12 as paper


class TelegramTableTests(unittest.TestCase):
    def send(self, message):
        response = Mock(status_code=200)
        response.json.return_value = {"ok": True}
        with patch.dict(os.environ, {"TELEGRAM_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "test-chat"}), \
                patch("requests.post", return_value=response) as post:
            self.assertTrue(paper.send_telegram_notice(message))
        post.assert_called_once()
        return post.call_args.kwargs["json"]

    def test_mobile_tables_survive_emoji_and_literal_market_names(self):
        tables = (
            "Plataforma  Valor €    Odd\nPolymarket    13,26  33,33\nSX Bet      386,74   1,09",
            "Plataforma  Recebido €\nPolymarket       0,00\nSX Bet         415,96",
            "Plataforma  Livre €\nPolymarket   973,06\nSX Bet       948,70",
        )
        message = "🧪 🎾 A & B <FC> _club_ [Yes]\n\n" + "\n\n".join(tables)
        payload = self.send(message)
        self.assertEqual(payload["text"], message)
        self.assertNotIn("parse_mode", payload)
        entities = payload["entities"]
        self.assertEqual(len(entities), 3)
        wire_text = payload["text"].encode("utf-16-le")
        for entity, expected in zip(entities, tables):
            self.assertEqual(entity["type"], "pre")
            start, end = entity["offset"] * 2, (entity["offset"] + entity["length"]) * 2
            self.assertEqual(wire_text[start:end].decode("utf-16-le"), expected)

    def test_old_frozen_message_is_delivered_as_literal_text(self):
        message = "🧪 APOSTA VIRTUAL #1\nA & B <FC> `literal`\nCarteira SX Bet: 1.000,00 €"
        payload = self.send(message)
        self.assertEqual(payload, {"chat_id": "test-chat", "text": message,
                                   "disable_web_page_preview": True})


if __name__ == "__main__":
    unittest.main()
