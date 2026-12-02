import os
import unittest
from unittest.mock import patch

os.environ["DISABLE_BACKGROUND_WORKERS"] = "1"
os.environ["GEMINI_API_KEY"] = "test-key"

import translator_bot


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class TranslatorBotTest(unittest.TestCase):
    def setUp(self):
        translator_bot.chat_sessions_translate.clear()
        translator_bot.chat_sessions_explain.clear()
        with translator_bot.chat_log_lock:
            translator_bot.chat_log_queue.clear()
        translator_bot.GEMINI_API_KEY = "test-key"
        translator_bot.GEMINI_MODEL = "gemini-2.5-flash"
        translator_bot.GEMINI_FALLBACK_MODEL = "gemini-2.5-flash-lite"

    def test_retries_location_error_with_fresh_connection_and_translates(self):
        captured_calls = []
        sent_messages = []

        def fake_post(url, headers=None, json=None, timeout=None):
            captured_calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
            if len(captured_calls) <= 2:
                return FakeResponse(400, {"error": {"code": 400, "message": "User location is not supported for the API use."}})
            return FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": "ตรวจพบสารตกค้างซัลฟาครับ"}]}, "finishReason": "STOP"}]})

        def fake_reply(token, messages):
            sent_messages.append((token, [m.text for m in messages]))

        with patch.object(translator_bot.requests, "post", side_effect=fake_post), \
             patch.object(translator_bot.line_bot_api, "reply_message", side_effect=fake_reply), \
             patch.object(translator_bot.time, "sleep", return_value=None):
            translator_bot.process_text_message("rtok-1", "U123", "发现磺胺残留", "Cgroup99")

        self.assertEqual(len(captured_calls), 3)
        for call in captured_calls:
            self.assertEqual(call["headers"]["Connection"], "close")
            self.assertEqual(call["headers"]["x-goog-api-key"], "test-key")
        self.assertEqual(sent_messages, [("rtok-1", ["ตรวจพบสารตกค้างซัลฟาครับ"])])
        self.assertEqual(
            translator_bot.chat_sessions_translate["Cgroup99"]["history"],
            [
                {"role": "user", "parts": [{"text": "发现磺胺残留"}]},
                {"role": "model", "parts": [{"text": "ตรวจพบสารตกค้างซัลฟาครับ"}]},
            ],
        )

    def test_exhausted_location_retries_leaves_history_untouched_and_sends_thai_message(self):
        captured_calls = []
        sent_messages = []

        def fake_post(url, headers=None, json=None, timeout=None):
            captured_calls.append(url)
            return FakeResponse(400, {"error": {"code": 400, "message": "User location is not supported for the API use."}})

        def fake_reply(token, messages):
            sent_messages.append((token, [m.text for m in messages]))

        with patch.object(translator_bot.requests, "post", side_effect=fake_post), \
             patch.object(translator_bot.line_bot_api, "reply_message", side_effect=fake_reply), \
             patch.object(translator_bot.time, "sleep", return_value=None):
            translator_bot.process_text_message("rtok-2", "U123", "สวัสดี", "CgroupEmpty")

        self.assertEqual(len(captured_calls), 5)
        self.assertEqual(translator_bot.chat_sessions_translate["CgroupEmpty"]["history"], [])
        self.assertEqual(
            sent_messages,
            [("rtok-2", ["⚠️ เครือข่ายเซิร์ฟเวอร์แปลภาษาขัดข้องชั่วคราว กรุณาส่งข้อความนี้อีกครั้งครับ"])],
        )

    def test_falls_back_to_secondary_model_on_404(self):
        captured_urls = []
        sent_messages = []

        def fake_post(url, headers=None, json=None, timeout=None):
            captured_urls.append(url)
            if len(captured_urls) == 1:
                return FakeResponse(404, {"error": {"message": "Model not found"}})
            return FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": "แปลด้วยโมเดลสำรอง"}]}, "finishReason": "STOP"}]})

        def fake_reply(token, messages):
            sent_messages.append((token, [m.text for m in messages]))

        with patch.object(translator_bot.requests, "post", side_effect=fake_post), \
             patch.object(translator_bot.line_bot_api, "reply_message", side_effect=fake_reply), \
             patch.object(translator_bot.time, "sleep", return_value=None):
            translator_bot.process_text_message("rtok-3", "U123", "Hello", "CgroupFallback")

        self.assertEqual(len(captured_urls), 2)
        self.assertTrue(captured_urls[0].endswith("/v1beta/models/gemini-2.5-flash:generateContent"))
        self.assertTrue(captured_urls[1].endswith("/v1beta/models/gemini-2.5-flash-lite:generateContent"))
        self.assertEqual(sent_messages, [("rtok-3", ["แปลด้วยโมเดลสำรอง"])])

    def test_health_and_debug_config_routes(self):
        client = translator_bot.app.test_client()
        health_res = client.get("/health")
        self.assertEqual(health_res.status_code, 200)
        self.assertEqual(health_res.get_data(as_text=True), "OK (2026.12.02.v1)")

        cfg_res = client.get("/debug-config")
        self.assertEqual(cfg_res.status_code, 200)
        cfg_json = cfg_res.get_json()
        self.assertEqual(cfg_json["PROMPT_VERSION"], "2026.12.02.v1")
        self.assertEqual(cfg_json["GEMINI_MODEL"], "gemini-2.5-flash")


if __name__ == "__main__":
    unittest.main()
