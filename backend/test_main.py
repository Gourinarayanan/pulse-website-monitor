import asyncio
import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import httpx
from sqlalchemy import create_engine, func, select

os.environ["DATABASE_URL"] = f"sqlite:///./pulse-test-{uuid.uuid4().hex}.db"
os.environ["GEMINI_API_KEY"] = ""
os.environ["GROQ_API_KEY"] = ""

import main


class PulseApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)
        main.engine.dispose()
        database_path = Path(main.DATABASE_URL.removeprefix("sqlite:///"))
        if database_path.exists():
            database_path.unlink()

    def setUp(self):
        with main.SessionLocal() as db:
            db.query(main.Notification).delete()
            db.query(main.Incident).delete()
            db.query(main.Check).delete()
            db.query(main.Website).delete()
            db.commit()

    def test_health_endpoint(self):
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})

    def test_cors_allows_production_and_local_frontend_origins(self):
        origins = (
            "https://pulse-website-monitor.vercel.app",
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        )
        for origin in origins:
            with self.subTest(origin=origin):
                response = self.client.get("/api/health", headers={"Origin": origin})
                self.assertEqual(response.headers.get("access-control-allow-origin"), origin)
                self.assertNotIn("access-control-allow-credentials", response.headers)

    def test_cors_preflight_allows_api_methods_and_headers_without_wildcards(self):
        response = self.client.options(
            "/api/websites",
            headers={
                "Origin": "https://pulse-website-monitor.vercel.app",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,authorization",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers.get("access-control-allow-origin"),
            "https://pulse-website-monitor.vercel.app",
        )
        self.assertIn("POST", response.headers.get("access-control-allow-methods", ""))
        allowed_headers = response.headers.get("access-control-allow-headers", "").lower()
        self.assertIn("content-type", allowed_headers)
        self.assertIn("authorization", allowed_headers)
        self.assertNotIn("access-control-allow-credentials", response.headers)

    def test_cors_rejects_unconfigured_origins(self):
        response = self.client.get(
            "/api/health",
            headers={"Origin": "https://untrusted.example"},
        )
        self.assertNotIn("access-control-allow-origin", response.headers)

    async def record_successful_check(self, website_id, url):
        with main.SessionLocal() as db:
            db.add(main.Check(
                website_id=website_id,
                status="UP",
                response_ms=321.5,
                http_status=200,
                error=None,
            ))
            db.commit()

    def add_test_website(self, url="https://pulse-test.example"):
        with patch.object(main, "_perform_check", self.record_successful_check):
            response = self.client.post("/api/websites", json={"url": url})
        self.assertEqual(response.status_code, 201)
        return response.json()["id"]

    def manual_check_with_status(self, website_id, http_status):
        class FakeClient:
            def __init__(self, status_code):
                self.status_code = status_code

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_value, traceback):
                return False

            async def get(self, url):
                return SimpleNamespace(status_code=self.status_code)

        with patch.object(main.httpx, "AsyncClient", return_value=FakeClient(http_status)):
            return self.client.post(f"/api/websites/{website_id}/check")

    def test_status_classification_boundaries(self):
        self.assertEqual(main.classify_http_status(200, 999.9, 1000), "UP")
        self.assertEqual(main.classify_http_status(200, 1000, 1000), "SLOW")
        self.assertEqual(main.classify_http_status(399, 10, 1000), "UP")
        self.assertEqual(main.classify_http_status(404, 10, 1000), "DOWN")

    def test_response_time_formatting_avoids_float_artifacts(self):
        self.assertEqual(main._format_response_time(1172.000000004802), "1.17 s")
        self.assertEqual(main._format_response_time(1469), "1.47 s")
        self.assertEqual(main._format_response_time(1455), "1.46 s")
        self.assertEqual(main._format_response_time(321.5), "322 ms")
        self.assertEqual(main._format_response_time(999.9), "1,000 ms")
        self.assertEqual(main._format_response_time(float("nan")), "not recorded")

    def test_simultaneous_checks_for_one_monitor_are_coalesced(self):
        calls = []

        async def delayed_check(website_id, url):
            calls.append((website_id, url))
            await asyncio.sleep(0.02)

        async def run_checks():
            await asyncio.gather(
                main.check_website(999, "https://pulse-test.example"),
                main.check_website(999, "https://pulse-test.example"),
            )

        with patch.object(main, "_perform_check", delayed_check):
            asyncio.run(run_checks())

        self.assertEqual(len(calls), 1)

    def test_scheduled_failure_does_not_stop_other_monitors(self):
        with main.SessionLocal() as db:
            websites = [
                main.Website(url="https://scheduled-one.example"),
                main.Website(url="https://scheduled-two.example"),
            ]
            db.add_all(websites)
            db.commit()
            website_ids = [website.id for website in websites]

        calls = []

        async def fail_one_check(website_id, url):
            calls.append(website_id)
            if website_id == website_ids[0]:
                raise RuntimeError("test-only failure")

        with patch.object(main, "_perform_check", fail_one_check):
            with self.assertLogs("pulse", level="ERROR") as logged:
                asyncio.run(main.check_all())

        self.assertEqual(set(calls), set(website_ids))
        self.assertIn("Scheduled check failed", logged.output[0])

    def test_timeout_and_connection_failures_are_saved_as_down(self):
        with main.SessionLocal() as db:
            timeout_site = main.Website(url="https://timeout-test.example")
            connection_site = main.Website(url="https://connection-test.example")
            db.add_all([timeout_site, connection_site])
            db.commit()
            sites = [(timeout_site.id, timeout_site.url), (connection_site.id, connection_site.url)]

        class FakeClient:
            def __init__(self, outcome):
                self.outcome = outcome

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_value, traceback):
                return False

            async def get(self, url):
                if isinstance(self.outcome, Exception):
                    raise self.outcome
                return SimpleNamespace(status_code=self.outcome)

        outcomes = [
            (sites[0], httpx.TimeoutException("test timeout")),
            (sites[1], httpx.ConnectError("test connection failure")),
        ]
        for (website_id, url), outcome in outcomes:
            with patch.object(main.httpx, "AsyncClient", return_value=FakeClient(outcome)):
                asyncio.run(main._perform_check(website_id, url))

        with main.SessionLocal() as db:
            timeout_check = db.query(main.Check).filter_by(website_id=sites[0][0]).one()
            connection_check = db.query(main.Check).filter_by(website_id=sites[1][0]).one()
        self.assertEqual(timeout_check.status, "DOWN")
        self.assertIsNotNone(timeout_check.response_ms)
        self.assertIn("timed out", timeout_check.error)
        self.assertEqual(connection_check.status, "DOWN")
        self.assertIsNone(connection_check.response_ms)
        self.assertIsNone(connection_check.http_status)

    def test_connection_error_identifies_an_expired_ssl_certificate(self):
        cause = main.ssl.SSLCertVerificationError(1, "certificate has expired")
        error = httpx.ConnectError("SSL: CERTIFICATE_VERIFY_FAILED")
        error.__cause__ = cause

        self.assertEqual(
            main._connection_error_description(error),
            "The website's SSL certificate has expired.",
        )

    def test_down_persists_one_incident_until_manual_check_recovers(self):
        website_id = self.add_test_website()

        first_down = self.manual_check_with_status(website_id, 503)
        self.assertEqual(first_down.status_code, 200)
        down_alerts = self.client.get("/api/notifications").json()
        self.assertEqual(down_alerts["unread_count"], 1)
        self.assertEqual(down_alerts["active_incident_count"], 1)
        self.assertEqual(down_alerts["notifications"][0]["type"], "DOWN")
        self.assertIn("HTTP 503 - Service Unavailable", down_alerts["notifications"][0]["message"])

        repeated_down = self.manual_check_with_status(website_id, 503)
        self.assertEqual(repeated_down.status_code, 200)
        still_down = self.client.get("/api/notifications").json()
        self.assertEqual(still_down["unread_count"], 1)
        self.assertEqual(len(self.client.get("/api/incidents?status=active").json()), 1)

        recovered = self.manual_check_with_status(website_id, 200)
        self.assertEqual(recovered.status_code, 200)
        after_recovery = self.client.get("/api/notifications").json()
        self.assertEqual(after_recovery["unread_count"], 1)
        self.assertEqual(after_recovery["active_incident_count"], 0)
        self.assertEqual([item["type"] for item in after_recovery["notifications"]], ["DOWN"])
        incidents = self.client.get("/api/incidents?status=resolved").json()
        self.assertEqual(len(incidents), 1)
        self.assertIsNotNone(incidents[0]["resolved_at"])
        self.assertGreaterEqual(incidents[0]["duration_seconds"], 0)

        down_id = after_recovery["notifications"][0]["id"]
        self.assertTrue(self.client.patch(f"/api/notifications/{down_id}/read").json()["is_read"])
        self.assertEqual(self.client.get("/api/notifications").json()["unread_count"], 0)
        self.manual_check_with_status(website_id, 503)
        self.assertEqual(self.client.post("/api/notifications/read-all").json()["marked_read"], 1)
        self.assertEqual(self.client.get("/api/notifications?unread_only=true").json()["notifications"], [])

    def test_notification_can_be_deleted_without_deleting_its_incident(self):
        website_id = self.add_test_website()
        self.manual_check_with_status(website_id, 503)
        notification = self.client.get("/api/notifications").json()["notifications"][0]

        deleted = self.client.delete(f"/api/notifications/{notification['id']}")

        self.assertEqual(deleted.status_code, 204)
        remaining = self.client.get("/api/notifications").json()
        self.assertEqual(remaining["notifications"], [])
        self.assertEqual(remaining["unread_count"], 0)
        self.assertEqual(remaining["active_incident_count"], 1)
        self.assertEqual(len(self.client.get("/api/incidents/active").json()), 1)
        self.assertEqual(self.client.delete(f"/api/notifications/{notification['id']}").status_code, 404)

    def test_down_duration_reminder_is_sent_once(self):
        website_id = self.add_test_website()
        self.manual_check_with_status(website_id, 503)

        with main.SessionLocal() as db:
            incident = db.scalar(
                main.select(main.Incident).where(
                    main.Incident.website_id == website_id,
                    main.Incident.status == "ACTIVE",
                )
            )
            incident.started_at = datetime.now(timezone.utc) - timedelta(minutes=6)
            db.commit()

        with patch.object(main, "DOWN_ALERT_AFTER_SECONDS", 300):
            self.manual_check_with_status(website_id, 503)
            self.manual_check_with_status(website_id, 503)

        notifications = self.client.get("/api/notifications?limit=100").json()["notifications"]
        self.assertEqual(sum(item["type"] == "DOWN_REMINDER" for item in notifications), 1)
        self.assertEqual(len(self.client.get("/api/incidents/active").json()), 1)

    def test_slow_checks_do_not_create_notifications_or_incidents(self):
        website_id = self.add_test_website()

        with patch.object(main, "SLOW_MS", 0):
            self.manual_check_with_status(website_id, 200)
            self.manual_check_with_status(website_id, 200)
        notifications = self.client.get("/api/notifications?limit=100").json()["notifications"]
        self.assertEqual(notifications, [])
        self.assertEqual(len(self.client.get("/api/incidents/active").json()), 0)

    def test_down_incident_resolves_silently_when_check_recovers_to_slow(self):
        website_id = self.add_test_website()
        self.manual_check_with_status(website_id, 503)

        with patch.object(main, "SLOW_MS", 0):
            self.manual_check_with_status(website_id, 200)

        website = next(
            item for item in self.client.get("/api/websites").json()
            if item["id"] == website_id
        )
        self.assertEqual(website["status"], "SLOW")
        self.assertEqual(len(self.client.get("/api/incidents/active").json()), 0)
        resolved = self.client.get("/api/incidents?status=resolved").json()
        self.assertEqual(len(resolved), 1)
        self.assertEqual(
            [item["type"] for item in self.client.get("/api/notifications?limit=100").json()["notifications"]],
            ["DOWN"],
        )

    def test_down_after_recovery_creates_a_new_incident(self):
        website_id = self.add_test_website()
        self.manual_check_with_status(website_id, 503)
        self.manual_check_with_status(website_id, 200)
        self.manual_check_with_status(website_id, 503)

        incidents = self.client.get("/api/incidents").json()
        down_notifications = [
            item for item in self.client.get("/api/notifications?limit=100").json()["notifications"]
            if item["type"] == "DOWN"
        ]
        self.assertEqual(len(incidents), 2)
        self.assertEqual(sum(item["status"] == "ACTIVE" for item in incidents), 1)
        self.assertEqual(len(down_notifications), 2)
        self.assertNotEqual(down_notifications[0]["incident_id"], down_notifications[1]["incident_id"])

    def test_multiple_failures_and_database_persistence(self):
        first_id = self.add_test_website("https://first-test.example")
        second_id = self.add_test_website("https://second-test.example")
        self.manual_check_with_status(first_id, 503)
        self.manual_check_with_status(second_id, 502)

        self.assertEqual(len(self.client.get("/api/incidents/active").json()), 2)
        notifications = self.client.get("/api/notifications?limit=100").json()["notifications"]
        self.assertEqual(sum(item["type"] == "DOWN" for item in notifications), 2)

        restarted_engine = create_engine(
            main.DATABASE_URL,
            connect_args={"check_same_thread": False},
        )
        try:
            with restarted_engine.connect() as connection:
                incident_count = connection.execute(
                    select(func.count()).select_from(main.Incident)
                ).scalar_one()
                notification_count = connection.execute(
                    select(func.count()).select_from(main.Notification)
                ).scalar_one()
            self.assertEqual(incident_count, 2)
            self.assertEqual(notification_count, 2)
        finally:
            restarted_engine.dispose()

        self.assertEqual(self.client.delete(f"/api/websites/{first_id}").status_code, 204)
        remaining = self.client.get("/api/incidents?status=all").json()
        removed_site_incident = next(item for item in remaining if item["website_url"] == "https://first-test.example")
        self.assertIsNone(removed_site_incident["website_id"])
        self.assertEqual(
            len(self.client.get("/api/notifications").json()["notifications"]),
            2,
        )

    def test_removal_waits_for_an_in_flight_check(self):
        with main.SessionLocal() as db:
            website = main.Website(url="https://remove-test.example")
            db.add(website)
            db.commit()
            website_id = website.id

        async def run_check_and_remove():
            started = asyncio.Event()
            finish = asyncio.Event()
            calls = []

            async def delayed_check(check_website_id, url):
                calls.append(check_website_id)
                started.set()
                await finish.wait()

            with patch.object(main, "_perform_check", delayed_check):
                check_task = asyncio.create_task(main.check_website(website_id, "https://remove-test.example"))
                await started.wait()
                delete_task = asyncio.create_task(main.delete_website(website_id))
                await asyncio.sleep(0.01)
                await main.check_website(website_id, "https://remove-test.example")
                self.assertFalse(delete_task.done())
                finish.set()
                await asyncio.gather(check_task, delete_task)
            self.assertEqual(calls, [website_id])

        asyncio.run(run_check_and_remove())
        with main.SessionLocal() as db:
            self.assertIsNone(db.get(main.Website, website_id))

    def test_add_duplicate_manual_check_history_and_remove(self):
        with patch.object(main, "_perform_check", self.record_successful_check):
            added = self.client.post("/api/websites", json={"url": "https://pulse-test.example"})
        self.assertEqual(added.status_code, 201)
        website_id = added.json()["id"]

        duplicate = self.client.post("/api/websites", json={"url": "https://pulse-test.example/"})
        self.assertEqual(duplicate.status_code, 409)

        with patch.object(main, "_perform_check", self.record_successful_check):
            checked = self.client.post(f"/api/websites/{website_id}/check")
        self.assertEqual(checked.status_code, 200)

        listing = self.client.get("/api/websites")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()[0]["status"], "UP")
        self.assertEqual(len(listing.json()[0]["checks"]), 2)

        since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        history = self.client.get(f"/api/websites/{website_id}/checks", params={"since": since})
        self.assertEqual(history.status_code, 200)
        self.assertEqual(len(history.json()), 2)

        removed = self.client.delete(f"/api/websites/{website_id}")
        self.assertEqual(removed.status_code, 204)
        self.assertEqual(self.client.get("/api/websites").json(), [])

    def test_uptime_is_calculated_from_saved_checks(self):
        now = datetime.now(timezone.utc)
        with main.SessionLocal() as db:
            website = main.Website(url="https://uptime-test.example")
            db.add(website)
            db.flush()
            db.add_all([
                main.Check(website_id=website.id, checked_at=now - timedelta(minutes=3), status="UP", response_ms=120, http_status=200),
                main.Check(website_id=website.id, checked_at=now - timedelta(minutes=2), status="SLOW", response_ms=1200, http_status=200),
                main.Check(website_id=website.id, checked_at=now - timedelta(minutes=1), status="DOWN", response_ms=80, http_status=503),
            ])
            db.commit()

        site = self.client.get("/api/websites").json()[0]
        self.assertEqual(site["uptime_percent"], 66.67)
        self.assertEqual(site["status"], "DOWN")

    def test_chart_history_includes_records_beyond_dashboard_sample(self):
        now = datetime.now(timezone.utc)
        with main.SessionLocal() as db:
            website = main.Website(url="https://history-test.example")
            db.add(website)
            db.flush()
            website_id = website.id
            db.add_all([
                main.Check(
                    website_id=website_id,
                    checked_at=now - timedelta(minutes=index),
                    status="UP",
                    response_ms=100 + index,
                    http_status=200,
                )
                for index in range(510)
            ])
            db.commit()

        since = (now - timedelta(days=7)).isoformat()
        recent = self.client.get("/api/websites").json()[0]["checks"]
        history = self.client.get(
            f"/api/websites/{website_id}/checks",
            params={"since": since},
        ).json()
        self.assertEqual(len(recent), 500)
        self.assertEqual(len(history), 510)

    def test_ai_fallback_is_readable_and_includes_exact_observation(self):
        website_id = self.add_test_website()
        response = self.client.post(f"/api/websites/{website_id}/explain")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["source"], "fallback")
        self.assertIn("response time 322 ms", body["explanation"])
        self.assertEqual(body["check"]["response_ms"], 321.5)
        self.assertIn("monitored URL", body["explanation"])
        self.assertNotIn("{'website'", body["explanation"])

    def test_ai_fallback_explains_expired_ssl_certificate(self):
        website_id = self.add_test_website()
        connection_error = httpx.ConnectError(
            "SSL: CERTIFICATE_VERIFY_FAILED",
            request=httpx.Request("GET", "https://pulse-test.example"),
        )
        connection_error.__cause__ = main.ssl.SSLCertVerificationError(1, "certificate has expired")
        with main.SessionLocal() as db:
            check = db.scalar(main.select(main.Check).where(main.Check.website_id == website_id))
            check.status = "DOWN"
            check.response_ms = None
            check.http_status = None
            check.error = main._connection_error_description(connection_error)
            check_id = check.id
            db.commit()

        response = self.client.post(
            f"/api/websites/{website_id}/explain",
            params={"check_id": check_id},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["source"], "fallback")
        self.assertIn("SSL certificate has expired", body["explanation"])
        self.assertIn("renew the certificate", body["explanation"])

    def test_ai_explanation_uses_requested_historical_check(self):
        website_id = self.add_test_website()
        with main.SessionLocal() as db:
            original_check = db.scalar(
                main.select(main.Check).where(main.Check.website_id == website_id)
            )
            latest_check = main.Check(
                website_id=website_id,
                checked_at=original_check.checked_at + timedelta(seconds=1),
                status="SLOW",
                response_ms=1469.000000001,
                http_status=200,
            )
            db.add(latest_check)
            db.commit()
            original_check_id = original_check.id
            latest_check_id = latest_check.id

        response = self.client.post(
            f"/api/websites/{website_id}/explain",
            params={"check_id": original_check_id},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["check"]["id"], original_check_id)
        self.assertNotEqual(body["check"]["id"], latest_check_id)
        self.assertIn("response time 322 ms", body["explanation"])
        self.assertNotIn("1.47 s", body["explanation"])

    def test_gemini_path_uses_configured_model_and_preserves_exact_observation(self):
        website_id = self.add_test_website()
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GROQ_API_KEY": ""}):
            with patch("google.genai.Client") as gemini_client:
                gemini_client.return_value.models.generate_content.return_value.text = (
                    "The server responded in 999 ms. The server reported 503. "
                    "Try another page to see whether it is also affected."
                )
                response = self.client.post(f"/api/websites/{website_id}/explain")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["source"], "gemini")
        self.assertIn("response time 322 ms", body["explanation"])
        self.assertEqual(body["check"]["response_ms"], 321.5)
        self.assertNotIn("999 ms", body["explanation"])
        self.assertNotIn("503", body["explanation"])
        self.assertIn("Try another page", body["explanation"])
        gemini_client.return_value.models.generate_content.assert_called_once()
        self.assertEqual(
            gemini_client.call_args.kwargs["http_options"].timeout,
            main.GEMINI_TIMEOUT_MS,
        )
        self.assertEqual(
            gemini_client.return_value.models.generate_content.call_args.kwargs["model"],
            "gemini-3.6-flash",
        )

    def test_ai_provider_failures_log_status_without_exposing_error_details(self):
        website_id = self.add_test_website()
        gemini_failure = RuntimeError("sensitive Gemini response")
        gemini_failure.code = 403
        groq_failure = RuntimeError("sensitive Groq response")
        groq_failure.status_code = 503
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key", "GROQ_API_KEY": "groq-test-key"}):
            with patch("google.genai.Client") as gemini_client:
                gemini_client.return_value.models.generate_content.side_effect = gemini_failure
                with patch(
                    "main._generate_groq_explanation",
                    new=AsyncMock(side_effect=groq_failure),
                ):
                    with self.assertLogs("pulse", level="WARNING") as captured:
                        response = self.client.post(f"/api/websites/{website_id}/explain")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["source"], "fallback")
        self.assertTrue(any("HTTP 403" in message for message in captured.output))
        self.assertTrue(any("HTTP 503" in message for message in captured.output))
        self.assertFalse(any("sensitive" in message for message in captured.output))

    def test_groq_request_uses_configured_chat_completion_model(self):
        request = {}

        class FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"choices": [{"message": {"content": "Check another page."}}]}

        class FakeAsyncClient:
            def __init__(self, timeout):
                request["timeout"] = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_value, traceback):
                return False

            async def post(self, url, *, headers, json):
                request.update(url=url, headers=headers, payload=json)
                return FakeResponse()

        with patch.object(main.httpx, "AsyncClient", FakeAsyncClient):
            text = asyncio.run(main._generate_groq_explanation("groq-test-key", "Explain the check."))

        self.assertEqual(text, "Check another page.")
        self.assertEqual(request["url"], "https://api.groq.com/openai/v1/chat/completions")
        self.assertEqual(request["headers"], {"Authorization": "Bearer groq-test-key"})
        self.assertEqual(request["payload"]["model"], "openai/gpt-oss-20b")
        self.assertEqual(request["payload"]["max_completion_tokens"], 512)
        self.assertEqual(request["payload"]["reasoning_effort"], "low")
        self.assertEqual(request["payload"]["messages"], [{"role": "user", "content": "Explain the check."}])

    def test_groq_is_used_when_gemini_generation_fails(self):
        website_id = self.add_test_website()
        gemini_failure = RuntimeError("temporary Gemini outage")
        gemini_failure.code = 503
        groq_text = "Try another page to see whether it is also affected."

        with patch.dict(os.environ, {"GEMINI_API_KEY": "gemini-test-key", "GROQ_API_KEY": "groq-test-key"}):
            with patch("google.genai.Client") as gemini_client:
                gemini_client.return_value.models.generate_content.side_effect = gemini_failure
                with patch(
                    "main._generate_groq_explanation",
                    new=AsyncMock(return_value=groq_text),
                ) as groq_generate:
                    response = self.client.post(f"/api/websites/{website_id}/explain")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["source"], "groq")
        self.assertIn("response time 322 ms", body["explanation"])
        self.assertIn(groq_text, body["explanation"])
        self.assertEqual(body["check"]["response_ms"], 321.5)
        groq_generate.assert_awaited_once()

    def test_groq_is_used_when_gemini_key_is_not_configured(self):
        website_id = self.add_test_website()
        groq_text = "Try the home page and another address."

        with patch.dict(os.environ, {"GEMINI_API_KEY": "", "GROQ_API_KEY": "groq-test-key"}):
            with patch(
                "main._generate_groq_explanation",
                new=AsyncMock(return_value=groq_text),
            ) as groq_generate:
                response = self.client.post(f"/api/websites/{website_id}/explain")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["source"], "groq")
        self.assertIn(groq_text, response.json()["explanation"])
        groq_generate.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
