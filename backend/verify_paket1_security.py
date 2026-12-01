"""Mocked unit tests for Paket 1: Odds API Credit Protection & External Service Security."""

import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.dirname(__file__))

from app import telegram_bot
from app.config import settings
from app.database import Base, get_db
from app.main import app as fastapi_app
from app.models import Match, MatchContext, Prediction, ScraperCache
from app.routers import api as api_router
from scrapers.odds_api import (
    QUOTA_PROBE_CACHE_KEY,
    REMAINING_CACHE_KEY,
    sync_the_odds_api,
)
from utils.cache import get_cached_json, set_cached_json


def _make_memory_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)(), engine


def _make_client(db):
    def _override_get_db():
        try:
            yield db
        finally:
            pass

    fastapi_app.dependency_overrides[get_db] = _override_get_db
    return TestClient(fastapi_app)


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None, text="", headers=None, json_exc=None):
        self.status_code = status_code
        self._json_data = json_data
        self._json_exc = json_exc
        self.text = text
        self.headers = headers or {}
        self.is_success = 200 <= status_code < 300

    def json(self):
        if self._json_exc is not None:
            raise self._json_exc
        return self._json_data


def test_1_telegram_webhook_fail_closed_and_token_masking():
    db, engine = _make_memory_session()
    try:
        client = _make_client(db)
        with patch.object(settings, "telegram_webhook_secret", ""):
            res = client.post(
                "/api/telegram/webhook",
                json={"message": {"chat": {"id": 1, "type": "private"}, "text": "/bugun"}},
            )
            assert res.status_code == 503, f"Expected 503 when secret empty, got {res.status_code}"

        with patch.object(settings, "telegram_webhook_secret", "real-wh-secret"):
            res_bad = client.post(
                "/api/telegram/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
                json={"message": {"chat": {"id": 1, "type": "private"}, "text": "/bugun"}},
            )
            assert res_bad.status_code == 403, f"Expected 403 on bad secret, got {res_bad.status_code}"

        # Token masking in _tg_call exception & HTTP error logs
        secret_token = "123456:ABC-SECRET-TOKEN-XYZ"
        log_records: list[str] = []

        class _ListHandler(logging.Handler):
            def emit(self, record):
                log_records.append(self.format(record))

        handler = _ListHandler()
        tg_logger = logging.getLogger("fikstra.telegram")
        tg_logger.addHandler(handler)
        try:
            with patch.object(settings, "telegram_bot_token", secret_token):
                req = httpx.Request("POST", f"https://api.telegram.org/bot{secret_token}/sendMessage")
                with patch("httpx.Client.post", side_effect=httpx.ConnectTimeout("timeout", request=req)):
                    out = telegram_bot._tg_call("sendMessage", {"chat_id": "1", "text": "hi"})
                    assert out is None

                bad_resp = _FakeResponse(
                    status_code=400,
                    json_data={"ok": False, "description": f"Bad request /bot{secret_token}/sendMessage"},
                )
                with patch("httpx.Client.post", return_value=bad_resp):
                    out2 = telegram_bot._tg_call("sendMessage", {"chat_id": "1", "text": "hi"})
                    assert out2 is None
        finally:
            tg_logger.removeHandler(handler)

        joined_logs = "\n".join(log_records)
        assert secret_token not in joined_logs, f"Raw token leaked into logs: {joined_logs}"
        assert "/bot***REDACTED***/" in joined_logs, f"Expected masked path in logs: {joined_logs}"
        print("TEST_1_TELEGRAM_WEBHOOK_AND_MASKING: PASS")
    finally:
        fastapi_app.dependency_overrides.clear()
        db.close()
        engine.dispose()


def test_2_refresh_default_secret_rejection_and_cooldown():
    db, engine = _make_memory_session()
    try:
        client = _make_client(db)
        with patch.object(settings, "cron_secret", "change-me-to-a-strong-secret"), \
             patch("app.config.is_production_env", return_value=True), \
             patch("app.routers.api.run_sync_pipeline") as mock_sync:
            res_default = client.post(
                "/api/refresh",
                headers={"X-Cron-Secret": "change-me-to-a-strong-secret"},
            )
            assert res_default.status_code == 401, f"Expected 401 for default secret in prod, got {res_default.status_code}"
            assert mock_sync.call_count == 0

        with patch.object(settings, "cron_secret", "prod-strong-secret-999"), \
             patch("app.config.is_production_env", return_value=True), \
             patch("app.routers.api.run_sync_pipeline") as mock_sync:
            res1 = client.post(
                "/api/refresh",
                headers={"X-Cron-Secret": "prod-strong-secret-999"},
            )
            assert res1.status_code == 200, f"Expected 200 on first refresh, got {res1.status_code}"
            assert res1.json()["status"] == "started"
            assert mock_sync.call_count == 1

            # Second call within 180s must return 429 cooldown without running sync
            res2 = client.post(
                "/api/refresh",
                headers={"X-Cron-Secret": "prod-strong-secret-999"},
            )
            assert res2.status_code == 429, f"Expected 429 on cooldown refresh, got {res2.status_code}"
            body2 = res2.json()
            assert body2["status"] == "cooldown"
            assert 1 <= int(body2["retry_after_sec"]) <= 180
            assert mock_sync.call_count == 1
        print("TEST_2_REFRESH_AUTH_AND_COOLDOWN: PASS")
    finally:
        fastapi_app.dependency_overrides.clear()
        db.close()
        engine.dispose()


def test_3_odds_api_quota_isolation_and_error_cooldown():
    db, engine = _make_memory_session()
    try:
        now = datetime.now(timezone.utc)
        m1 = Match(
            iddaa_id="odds_m1",
            league="İngiltere Premier Lig",
            country="İngiltere",
            home_team="Arsenal",
            away_team="Chelsea",
            start_time_utc=now + timedelta(hours=4),
            status="SCHEDULED",
            is_major_league=True,
        )
        m2 = Match(
            iddaa_id="odds_m2",
            league="İspanya La Liga",
            country="İspanya",
            home_team="Real Madrid",
            away_team="Sevilla",
            start_time_utc=now + timedelta(hours=5),
            status="SCHEDULED",
            is_major_league=True,
        )
        db.add_all([m1, m2])
        db.commit()

        # 3a: Invalid JSON on first sport_key must still preserve remaining_credits AND put sport_key in cooldown
        bad_json_resp = _FakeResponse(
            status_code=200,
            json_exc=ValueError("bad json"),
            headers={"x-requests-remaining": "180", "x-requests-used": "320"},
        )
        ok_resp = _FakeResponse(
            status_code=200,
            json_data=[],
            headers={"x-requests-remaining": "179", "x-requests-used": "321"},
        )
        with patch.object(settings, "the_odds_api_key", "fake-key"), \
             patch("httpx.Client.get", side_effect=[bad_json_resp, ok_resp]) as mock_get:
            res = sync_the_odds_api(db)
            assert mock_get.call_count == 2
            assert res["remaining_credits"] == 179

        rem_cached = get_cached_json(db, REMAINING_CACHE_KEY, ttl_hours=720.0)
        assert rem_cached and rem_cached["remaining"] == 179

        # Next run: soccer_epl (failed with bad JSON) is in cooldown, soccer_spain_la_liga is cached -> 0 API calls!
        with patch.object(settings, "the_odds_api_key", "fake-key"), \
             patch("httpx.Client.get", side_effect=AssertionError("Should not call API!")) as mock_get2:
            res2 = sync_the_odds_api(db)
            assert res2["api_calls"] == 0
            assert mock_get2.call_count == 0

        # 3b: Timeout on quota probe still writes 24h probe timestamp
        set_cached_json(db, REMAINING_CACHE_KEY, {"remaining": 10, "used": "490"})
        db.query(ScraperCache).filter(ScraperCache.cache_key == QUOTA_PROBE_CACHE_KEY).delete()
        db.commit()

        with patch.object(settings, "the_odds_api_key", "fake-key"), \
             patch("httpx.Client.get", side_effect=httpx.ReadTimeout("probe timeout")):
            sync_the_odds_api(db)

        probe_cached = get_cached_json(db, QUOTA_PROBE_CACHE_KEY, ttl_hours=24.0)
        assert probe_cached is not None and "probed_at" in probe_cached

        # 3c: Unreadable quota header stops the loop instead of burning credits blindly
        db.query(ScraperCache).delete()
        db.commit()
        no_hdr_resp = _FakeResponse(status_code=200, json_data=[], headers={})
        with patch.object(settings, "the_odds_api_key", "fake-key"), \
             patch("httpx.Client.get", return_value=no_hdr_resp) as mock_get3:
            res3 = sync_the_odds_api(db)
            assert mock_get3.call_count == 1, f"Expected loop to stop after 1 unreadable-quota call, got {mock_get3.call_count}"
            assert res3["api_calls"] == 1

        print("TEST_3_ODDS_API_QUOTA_AND_COOLDOWN: PASS")
    finally:
        db.close()
        engine.dispose()


def test_4_ai_summary_rate_limit_and_cache_bypass_guard():
    db, engine = _make_memory_session()
    try:
        api_router._RATE_BUCKETS.clear()
        now = datetime.now(timezone.utc)
        m = Match(
            iddaa_id="ai_m1",
            league="Premier League",
            home_team="Liverpool",
            away_team="Everton",
            start_time_utc=now + timedelta(hours=3),
            status="SCHEDULED",
            is_major_league=True,
        )
        db.add(m)
        db.flush()

        p_top = Prediction(
            match_id=m.id,
            market_key="MS",
            selection_key="1",
            iddaa_odd=1.65,
            confidence_score=78.0,
            is_top_pick=True,
            status="PENDING",
        )
        p_alt = Prediction(
            match_id=m.id,
            market_key="AU_25",
            selection_key="UST",
            iddaa_odd=1.80,
            confidence_score=65.0,
            is_top_pick=False,
            status="PENDING",
        )
        db.add_all([p_top, p_alt])
        db.flush()
        db.add(
            MatchContext(
                match_id=m.id,
                ai_summary="Resmi secim ozeti.",
                ai_summary_pick="MS:1",
                ai_source="gemini",
            )
        )
        db.commit()

        client = _make_client(db)
        with patch.object(settings, "gemini_api_key", "fake-gemini-key"), \
             patch("httpx.post", side_effect=AssertionError("Gemini must NOT be called!")) as mock_gemini:
            # Passing a different prediction_id as a public caller must NOT bypass the official cache
            r1 = client.post(f"/api/matches/{m.id}/ai-summary?prediction_id={p_alt.id}")
            assert r1.status_code == 200
            assert r1.json()["ai_summary"] == "Resmi secim ozeti."
            assert mock_gemini.call_count == 0

            r2 = client.post(f"/api/matches/{m.id}/ai-summary?prediction_id={p_alt.id}")
            r3 = client.post(f"/api/matches/{m.id}/ai-summary")
            assert r2.status_code == 200 and r3.status_code == 200

            # 4th call within 60s on same match_id hits match-based rate limit (429)
            r4 = client.post(f"/api/matches/{m.id}/ai-summary")
            assert r4.status_code == 429, f"Expected 429 rate limit on 4th call, got {r4.status_code}"
        print("TEST_4_AI_SUMMARY_RATE_LIMIT_AND_CACHE: PASS")
    finally:
        api_router._RATE_BUCKETS.clear()
        fastapi_app.dependency_overrides.clear()
        db.close()
        engine.dispose()


if __name__ == "__main__":
    test_1_telegram_webhook_fail_closed_and_token_masking()
    test_2_refresh_default_secret_rejection_and_cooldown()
    test_3_odds_api_quota_isolation_and_error_cooldown()
    test_4_ai_summary_rate_limit_and_cache_bypass_guard()
    print("ALL_PAKET1_SECURITY_TESTS: PASS")
