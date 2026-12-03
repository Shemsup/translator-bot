import os
import socket
import unittest
from unittest.mock import patch

os.environ["DISABLE_BACKGROUND_WORKERS"] = "1"
os.environ["GEMINI_API_KEY"] = "test-key"

def _blocked_network(*args, **kwargs):
    raise AssertionError("network access is blocked in unit tests")

socket.create_connection = _blocked_network
socket.getaddrinfo = _blocked_network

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
        translator_bot.GEMINI_API_PROVIDER = "ai_studio"
        translator_bot.GEMINI_API_BASE_URL_OVERRIDE = ""
        translator_bot.GEMINI_API_BASE_URL = "https://generativelanguage.googleapis.com"
        translator_bot.ADMIN_LOG_TOKEN = "admin-test-token"

    def test_location_error_stops_without_retry_or_history_duplication(self):
        captured_calls = []
        sent_messages = []

        def fake_post(url, headers=None, json=None, timeout=None):
            captured_calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
            return FakeResponse(400, {"error": {"code": 400, "message": "User location is not supported for the API use."}})

        def fake_reply(token, messages):
            sent_messages.append((token, [m.text for m in messages]))

        with patch.object(translator_bot.requests, "post", side_effect=fake_post), \
             patch.object(translator_bot.line_bot_api, "reply_message", side_effect=fake_reply), \
             patch.object(translator_bot.time, "sleep", return_value=None):
            translator_bot.process_text_message("rtok-1", "U123", "发现磺胺残留", "Cgroup99")

        self.assertEqual(len(captured_calls), 1)
        for call in captured_calls:
            self.assertEqual(call["headers"]["x-goog-api-key"], "test-key")
        self.assertEqual(sent_messages, [("rtok-1", ["⚠️ ผู้ให้บริการ AI ปฏิเสธคำขอจากพื้นที่ให้บริการนี้ กรุณาแจ้งผู้ดูแลระบบครับ"])])
        self.assertEqual(translator_bot.chat_sessions_translate["Cgroup99"]["history"], [])
        with translator_bot.chat_log_lock:
            self.assertEqual(list(translator_bot.chat_log_queue), [])

    def test_location_error_leaves_history_untouched_and_sends_provider_error(self):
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

        self.assertEqual(len(captured_calls), 1)
        self.assertEqual(translator_bot.chat_sessions_translate["CgroupEmpty"]["history"], [])
        self.assertEqual(
            sent_messages,
            [("rtok-2", ["⚠️ ผู้ให้บริการ AI ปฏิเสธคำขอจากพื้นที่ให้บริการนี้ กรุณาแจ้งผู้ดูแลระบบครับ"])],
        )
        with translator_bot.chat_log_lock:
            self.assertEqual(list(translator_bot.chat_log_queue), [])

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

    def test_vertex_express_uses_global_endpoint_model_resource_and_key_header(self):
        calls = []

        def fake_post(url, headers=None, json=None, timeout=None):
            calls.append((url, headers, json))
            return FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": "แปลแล้ว"}]}}]})

        translator_bot.GEMINI_API_PROVIDER = "vertex_express"
        translator_bot.GEMINI_API_BASE_URL_OVERRIDE = ""
        translator_bot.GEMINI_API_BASE_URL = "https://aiplatform.googleapis.com"
        with patch.object(translator_bot.requests, "post", side_effect=fake_post):
            result = translator_bot.call_gemini_generate("prompt", [], "ข้อความ")

        self.assertEqual(result, "แปลแล้ว")
        self.assertEqual(calls[0][0], "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-2.5-flash:generateContent")
        self.assertEqual(calls[0][1]["x-goog-api-key"], "test-key")

    def test_vertex_express_404_falls_back_to_secondary_model(self):
        urls = []

        def fake_post(url, headers=None, json=None, timeout=None):
            urls.append(url)
            if len(urls) == 1:
                return FakeResponse(404, {"error": {"message": "Model not found"}})
            return FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": "fallback"}]}}]})

        translator_bot.GEMINI_API_PROVIDER = "vertex_express"
        translator_bot.GEMINI_API_BASE_URL_OVERRIDE = ""
        translator_bot.GEMINI_API_BASE_URL = "https://aiplatform.googleapis.com"
        with patch.object(translator_bot.requests, "post", side_effect=fake_post):
            result = translator_bot.call_gemini_generate("prompt", [], "ทดสอบ")

        self.assertEqual(result, "fallback")
        self.assertTrue(urls[0].endswith("/models/gemini-2.5-flash:generateContent"))
        self.assertTrue(urls[1].endswith("/models/gemini-2.5-flash-lite:generateContent"))

    def test_vertex_express_retries_transient_429_then_503(self):
        urls = []

        def fake_post(url, headers=None, json=None, timeout=None):
            urls.append(url)
            if len(urls) < 3:
                status = 429 if len(urls) == 1 else 503
                return FakeResponse(status, {"error": {"message": "temporary"}})
            return FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": "recovered"}]}}]})

        translator_bot.GEMINI_API_PROVIDER = "vertex_express"
        translator_bot.GEMINI_API_BASE_URL_OVERRIDE = ""
        translator_bot.GEMINI_API_BASE_URL = "https://aiplatform.googleapis.com"
        with patch.object(translator_bot.requests, "post", side_effect=fake_post), \
             patch.object(translator_bot.time, "sleep", return_value=None):
            result = translator_bot.call_gemini_generate("prompt", [], "ทดสอบ")

        self.assertEqual(result, "recovered")
        self.assertEqual(len(urls), 3)

    def test_provider_selection_sets_vertex_default_and_debug_reports_override(self):
        translator_bot.GEMINI_API_PROVIDER = "vertex_express"
        translator_bot.GEMINI_API_BASE_URL_OVERRIDE = ""
        translator_bot.GEMINI_API_BASE_URL = "https://aiplatform.googleapis.com"
        cfg = translator_bot.app.test_client().get("/debug-config", headers={"X-Admin-Token": "admin-test-token"}).get_json()
        self.assertEqual(cfg["GEMINI_API_PROVIDER"], "vertex_express")
        self.assertFalse(cfg["HAS_CUSTOM_GEMINI_BASE_URL"])

        translator_bot.GEMINI_API_BASE_URL_OVERRIDE = "https://example.test"
        translator_bot.GEMINI_API_BASE_URL = "https://example.test"
        cfg = translator_bot.app.test_client().get("/debug-config", headers={"X-Admin-Token": "admin-test-token"}).get_json()
        self.assertTrue(cfg["HAS_CUSTOM_GEMINI_BASE_URL"])

    def test_sensitive_routes_require_header_token_and_do_not_accept_query_token(self):
        client = translator_bot.app.test_client()
        for path in ("/logs", "/debug-config", "/diag-gemini"):
            self.assertEqual(client.get(path).status_code, 404)
            self.assertEqual(client.get(path + "?token=admin-test-token").status_code, 404)
            self.assertEqual(client.get(path, headers={"X-Admin-Token": "wrong"}).status_code, 404)
        with patch.object(translator_bot, "call_gemini_generate", return_value="mock result"):
            self.assertEqual(client.get("/diag-gemini", headers={"X-Admin-Token": "admin-test-token"}).status_code, 200)

    def test_health_does_not_write_request_ip_into_log_buffer(self):
        before = list(translator_bot.log_buffer.buffer)
        response = translator_bot.app.test_client().get("/health", headers={"X-Forwarded-For": "198.51.100.23"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(translator_bot.log_buffer.buffer), before)

    def test_logs_are_plain_text_and_redact_identifiers_and_inbound_text(self):
        translator_bot.log_buffer.buffer.clear()
        translator_bot.log_buffer.buffer.extend([
            "received U123456789 (Target: C987654321)",
            "ข้อความที่ทำความสะอาดแล้ว: private test message",
        ])
        response = translator_bot.app.test_client().get("/logs", headers={"X-Admin-Token": "admin-test-token"})
        self.assertEqual(response.mimetype, "text/plain")
        self.assertNotIn("U123456789", response.get_data(as_text=True))
        self.assertNotIn("C987654321", response.get_data(as_text=True))
        self.assertNotIn("private test message", response.get_data(as_text=True))

    def test_diag_gemini_uses_fixed_mock_probe_and_does_not_touch_sessions_or_logs(self):
        before_translate = dict(translator_bot.chat_sessions_translate)
        before_explain = dict(translator_bot.chat_sessions_explain)
        with translator_bot.chat_log_lock:
            before_logs = list(translator_bot.chat_log_queue)
        with patch.object(translator_bot, "call_gemini_generate", return_value="ข้อความแปลทดสอบ") as call:
            response = translator_bot.app.test_client().get("/diag-gemini", headers={"X-Admin-Token": "admin-test-token"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["ok"], True)
        self.assertNotIn("ข้อความแปลทดสอบ", response.get_data(as_text=True))
        call.assert_called_once_with(
            "Translate the supplied test phrase into Simplified Chinese. Return only the translation.",
            [],
            "TEST PHRASE: shrimp pond water quality is stable.",
        )
        self.assertEqual(translator_bot.chat_sessions_translate, before_translate)
        self.assertEqual(translator_bot.chat_sessions_explain, before_explain)
        with translator_bot.chat_log_lock:
            self.assertEqual(list(translator_bot.chat_log_queue), before_logs)

    def test_diag_gemini_failure_does_not_expose_provider_details(self):
        with patch.object(translator_bot, "call_gemini_generate", side_effect=RuntimeError("raw secret detail")):
            response = translator_bot.app.test_client().get("/diag-gemini", headers={"X-Admin-Token": "admin-test-token"})

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json(), {"ok": False, "error": "Gemini diagnostic failed"})
        self.assertNotIn("raw secret detail", response.get_data(as_text=True))

    def test_transient_retry_count_and_per_request_timeouts_are_bounded(self):
        calls = []

        def fake_post(url, headers=None, json=None, timeout=None):
            calls.append(timeout)
            return FakeResponse(503, {"error": {"message": "temporary"}})

        with patch.object(translator_bot.requests, "post", side_effect=fake_post), \
             patch.object(translator_bot.time, "sleep", return_value=None):
            with self.assertRaises(RuntimeError):
                translator_bot.call_gemini_generate("prompt", [], "sample")

        self.assertEqual(len(calls), 4)
        self.assertEqual(calls, [(2, 8)] * 4)

    def test_translates_both_directions_through_message_entry_point_once(self):
        responses = ["ตรวจพบสารตกค้าง", "池塘水质正常"]
        calls = []
        replies = []

        def fake_post(url, headers=None, json=None, timeout=None):
            calls.append(json["contents"][-1]["parts"][0]["text"])
            return FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": responses.pop(0)}]}}]})

        with patch.object(translator_bot.requests, "post", side_effect=fake_post), \
             patch.object(translator_bot, "reply_to_line", side_effect=lambda token, text, **kwargs: replies.append((token, text)) or True), \
             patch.object(translator_bot, "enqueue_chat_log"):
            translator_bot.process_text_message("th-token", "U123", "发现残留", "Ctranslate")
            translator_bot.process_text_message("zh-token", "U123", "คุณภาพน้ำในบ่อปกติ", "Ctranslate")

        self.assertEqual(calls, ["发现残留", "คุณภาพน้ำในบ่อปกติ"])
        self.assertEqual(replies, [("th-token", "ตรวจพบสารตกค้าง"), ("zh-token", "池塘水质正常")])
        history = translator_bot.chat_sessions_translate["Ctranslate"]["history"]
        self.assertEqual(len(history), 4)
        self.assertEqual([item["role"] for item in history], ["user", "model", "user", "model"])

    def test_log_buffer_does_not_retain_sensitive_multiline_text(self):
        from io import StringIO
        stream = StringIO()
        buffer = translator_bot.LiveLogBuffer(stream)
        canary = "private line\nU123456789 C987654321 document-secret.pdf"
        buffer.write(canary)
        self.assertEqual(list(buffer.buffer), [])
        self.assertEqual(stream.getvalue(), canary)

    def test_webhook_stream_and_protected_logs_omit_multiline_and_identifiers(self):
        from io import StringIO
        event = type("Event", (), {
            "source": type("Source", (), {"user_id": "U123456789", "group_id": "C987654321", "room_id": None})(),
            "reply_token": "reply-secret",
            "message": type("Message", (), {"text": "private first\nprivate second"})(),
        })()
        real_stream = translator_bot.log_buffer.stream
        capture = StringIO()
        translator_bot.log_buffer.stream = capture
        try:
            with patch.object(translator_bot.threading, "Thread"):
                translator_bot.handle_text_message(event)
            response = translator_bot.app.test_client().get("/logs", headers={"X-Admin-Token": "admin-test-token"})
        finally:
            translator_bot.log_buffer.stream = real_stream
        combined = capture.getvalue() + response.get_data(as_text=True)
        for secret in ("private first", "private second", "U123456789", "C987654321", "reply-secret"):
            self.assertNotIn(secret, combined)

    def test_provider_errors_are_generic_in_line_and_safe_in_logs(self):
        cases = [
            (RuntimeError("User location is not supported; https://secret.invalid/?key=secret-key"), "พื้นที่ให้บริการนี้"),
            (RuntimeError("HTTP 400 body contains private multiline\nU123456789 and secret-key"), "ระบบแปลขัดข้องชั่วคราว"),
        ]
        for error, expected in cases:
            replies = []
            with patch.object(translator_bot, "call_gemini_generate", side_effect=error), \
                 patch.object(translator_bot, "reply_to_line", side_effect=lambda token, text, **kwargs: replies.append(text) or True):
                translator_bot.process_text_message("rtok-secret", "U123456789", "private prompt", "C987654321")
            self.assertEqual(len(replies), 1)
            self.assertIn(expected, replies[0])
            for secret in ("secret.invalid", "secret-key", "private multiline", "U123456789", "C987654321", "rtok-secret"):
                self.assertNotIn(secret, replies[0])

    def test_health_and_debug_config_routes(self):
        client = translator_bot.app.test_client()
        health_res = client.get("/health")
        self.assertEqual(health_res.status_code, 200)
        self.assertEqual(health_res.get_data(as_text=True), "OK (2026.12.02.v1)")

        cfg_res = client.get("/debug-config", headers={"X-Admin-Token": "admin-test-token"})
        self.assertEqual(cfg_res.status_code, 200)
        cfg_json = cfg_res.get_json()
        self.assertEqual(cfg_json["PROMPT_VERSION"], "2026.12.02.v1")
        self.assertEqual(cfg_json["GEMINI_MODEL"], "gemini-2.5-flash")
        self.assertEqual(cfg_json["GEMINI_API_PROVIDER"], "ai_studio")


if __name__ == "__main__":
    unittest.main()
