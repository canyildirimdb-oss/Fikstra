"""Mocked unit tests for Paket 5: Infrastructure, Cron Response Size & Aiven PG Memory Recovery."""

import os
import sys
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.dirname(__file__))

import app.database as app_db
from app.config import settings
from app.database import Base, ensure_schema, get_db
from app.main import app as fastapi_app
from app.models import Match, OddsCurrent, Prediction
from app.routers import api as api_router
from app.routers.api import (
    API_CACHE_MAX_ENTRY_BYTES,
    API_CACHE_MAX_TOTAL_BYTES,
    _API_CACHE,
    _RATE_BUCKETS,
    _cache_get,
    _cache_set,
    _enforce_ip_rate_limit,
    _sweep_rate_buckets,
    clear_api_cache,
)
from scrapers.external_data import fetch_espn_events_for_dates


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


def test_1_health_lightweight_and_head():
    db, _ = _make_memory_session()
    try:
        client = _make_client(db)

        r_get = client.get("/api/health")
        assert r_get.status_code == 200
        assert len(r_get.content) < 512, f"/api/health body too big: {len(r_get.content)} bytes"
        body = r_get.json()
        assert body["status"] == "ok"
        assert body["db"] == "ok"

        r_head = client.head("/api/health")
        assert r_head.status_code == 200
        assert len(r_head.content) == 0
        print("TEST_1_HEALTH_LIGHTWEIGHT_AND_HEAD: PASS")
    finally:
        fastapi_app.dependency_overrides.clear()
        db.close()


def test_2_cron_compact_responses_success_and_error():
    db, _ = _make_memory_session()
    try:
        client = _make_client(db)
        with patch.object(settings, "cron_secret", "test-secret"):
            # Sync success (accepted)
            with patch("app.main.is_sync_running", return_value=False), \
                 patch("app.main.run_sync_pipeline", return_value=None):
                r_sync_ok = client.post("/api/cron/sync?skip_odds_api=true", headers={"X-Cron-Secret": "test-secret"})
                assert r_sync_ok.status_code == 202
                assert len(r_sync_ok.content) < 1024
                j_sync = r_sync_ok.json()
                assert j_sync["status"] == "accepted"
                assert j_sync["mode"] == "sync"
                assert isinstance(j_sync["duration_ms"], int)

            # Sync error (fixed-size compact JSON, no huge traceback)
            with patch("app.main.is_sync_running", side_effect=RuntimeError("boom " * 500)):
                r_sync_err = client.post("/api/cron/sync", headers={"X-Cron-Secret": "test-secret"})
                assert r_sync_err.status_code == 500
                assert len(r_sync_err.content) < 1024
                j_sync_err = r_sync_err.json()
                assert j_sync_err["status"] == "error"
                assert j_sync_err["mode"] == "sync"
                assert j_sync_err["error"] == "RuntimeError"

            # Settle success
            with patch("app.main.maybe_run_sportoto_auto_sync", return_value={"ok": False}), \
                 patch("app.main.dispatch_telegram_settlements", return_value=None), \
                 patch("app.main.check_and_send_health_alerts", return_value=None):
                r_settle_ok = client.post("/api/cron/settle", headers={"X-Cron-Secret": "test-secret"})
                assert r_settle_ok.status_code == 200
                assert len(r_settle_ok.content) < 1024
                j_settle = r_settle_ok.json()
                assert j_settle["status"] == "ok"
                assert j_settle["mode"] == "settle"
                assert isinstance(j_settle["duration_ms"], int)

            # Settle error
            with patch("app.main.acquire_pg_advisory_lock", side_effect=ValueError("db lost " * 500)):
                r_settle_err = client.post("/api/cron/settle", headers={"X-Cron-Secret": "test-secret"})
                assert r_settle_err.status_code == 500
                assert len(r_settle_err.content) < 1024
                j_settle_err = r_settle_err.json()
                assert j_settle_err["status"] == "error"
                assert j_settle_err["mode"] == "settle"
                assert j_settle_err["error"] == "ValueError"
        print("TEST_2_CRON_COMPACT_RESPONSES_SUCCESS_AND_ERROR: PASS")
    finally:
        fastapi_app.dependency_overrides.clear()
        db.close()


def test_3_predictions_sql_limit_and_filters():
    db, engine = _make_memory_session()
    try:
        clear_api_cache()
        now = datetime.now(timezone.utc)
        for i in range(6):
            m = Match(
                iddaa_id=f"p5_m_{i}",
                league="İngiltere Premier Lig",
                country="İngiltere",
                home_team=f"Home{i}",
                away_team=f"Away{i}",
                start_time_utc=now + timedelta(hours=2 + i),
                status="SCHEDULED",
                is_major_league=True,
            )
            db.add(m)
            db.flush()
            db.add(OddsCurrent(match_id=m.id, market_key="MS", selection_key="1", iddaa_odd=1.80, opening_odd=1.85))
            db.add(
                Prediction(
                    match_id=m.id,
                    market_key="MS",
                    selection_key="1",
                    iddaa_odd=1.80,
                    confidence_score=70.0 + i,
                    is_top_pick=True,
                    status="PENDING",
                )
            )
        db.commit()

        executed_sqls: list[str] = []

        def _capture_sql(conn, cursor, statement, parameters, context, executemany):
            executed_sqls.append(statement)

        event.listen(engine, "before_cursor_execute", _capture_sql)
        try:
            client = _make_client(db)
            res = client.get("/api/predictions?today_only=false&major_only=true&limit=2")
            assert res.status_code == 200
            data = res.json()
            assert data["count"] == 2
            assert len(data["items"]) == 2
        finally:
            event.remove(engine, "before_cursor_execute", _capture_sql)

        pred_queries = [s for s in executed_sqls if "FROM predictions" in s and "row_number" in s.lower()]
        assert pred_queries, "Expected SQL window-function query on predictions"
        assert any("LIMIT" in s.upper() for s in pred_queries), f"Expected SQL LIMIT in {pred_queries}"
        print("TEST_3_PREDICTIONS_SQL_LIMIT_AND_FILTERS: PASS")
    finally:
        fastapi_app.dependency_overrides.clear()
        db.close()


def test_4_rate_bucket_sweep_and_cache_size_guard():
    # Rate bucket expired-key sweep
    _RATE_BUCKETS.clear()
    api_router._RATE_BUCKET_EXPIRES.clear()
    now_mono = time.monotonic()
    _RATE_BUCKETS["old:1.2.3.4"] = [now_mono - 400.0]
    api_router._RATE_BUCKET_EXPIRES["old:1.2.3.4"] = now_mono - 340.0
    _RATE_BUCKETS["fresh:5.6.7.8"] = [now_mono - 5.0]
    api_router._RATE_BUCKET_EXPIRES["fresh:5.6.7.8"] = now_mono + 55.0

    removed = _sweep_rate_buckets(now_mono)
    assert removed >= 1
    assert "old:1.2.3.4" not in _RATE_BUCKETS
    assert "fresh:5.6.7.8" in _RATE_BUCKETS

    fake_req = MagicMock()
    fake_req.headers = {}
    fake_req.client = MagicMock(host="9.9.9.9")
    _enforce_ip_rate_limit(fake_req, "test_bucket", max_calls=5, window_sec=60.0)
    assert "test_bucket:9.9.9.9" in _RATE_BUCKETS

    # API cache size & total-byte guard
    clear_api_cache()
    oversized = {"blob": "x" * (API_CACHE_MAX_ENTRY_BYTES + 1024)}
    _cache_set("too_big", oversized)
    assert _cache_get("too_big") is None

    chunk_payload = {"blob": "y" * (300 * 1024)}  # ~300 KB each
    count_to_exceed = (API_CACHE_MAX_TOTAL_BYTES // (300 * 1024)) + 5
    for i in range(count_to_exceed):
        _cache_set(f"k_{i}", chunk_payload)
    assert api_router._API_CACHE_TOTAL_BYTES <= API_CACHE_MAX_TOTAL_BYTES
    assert len(_API_CACHE) < count_to_exceed
    clear_api_cache()
    print("TEST_4_RATE_BUCKET_SWEEP_AND_CACHE_SIZE_GUARD: PASS")


def test_5_indexes_and_espn_budget():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    orig_engine = app_db.engine
    orig_session_local = app_db.SessionLocal
    try:
        app_db.engine = engine
        app_db.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        ensure_schema()

        insp = inspect(engine)
        pred_indexes = {idx["name"] for idx in insp.get_indexes("predictions")}
        ci_indexes = {idx["name"] for idx in insp.get_indexes("coupon_items")}
        assert "ix_predictions_settled_at" in pred_indexes, f"Missing ix_predictions_settled_at: {pred_indexes}"
        assert "ix_coupon_items_prediction_id" in ci_indexes, f"Missing ix_coupon_items_prediction_id: {ci_indexes}"
    finally:
        app_db.engine = orig_engine
        app_db.SessionLocal = orig_session_local

    # ESPN fetch budget guard (0 live requests)
    mock_client_instance = MagicMock()
    mock_client_instance.__enter__ = MagicMock(return_value=mock_client_instance)
    mock_client_instance.__exit__ = MagicMock(return_value=False)
    mock_client_instance.get = MagicMock()

    with patch("scrapers.external_data.httpx.Client", return_value=mock_client_instance):
        res = fetch_espn_events_for_dates(["20261213"], max_budget_sec=0.0)
        assert getattr(res, "had_error", False) is True
        assert mock_client_instance.get.call_count == 0
    print("TEST_5_INDEXES_AND_ESPN_BUDGET: PASS")


if __name__ == "__main__":
    test_1_health_lightweight_and_head()
    test_2_cron_compact_responses_success_and_error()
    test_3_predictions_sql_limit_and_filters()
    test_4_rate_bucket_sweep_and_cache_size_guard()
    test_5_indexes_and_espn_budget()
    print("ALL_PAKET5_RECOVERY_TESTS: PASS")
