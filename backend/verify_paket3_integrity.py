"""Mocked unit tests for Paket 3: Shared Settlement Lock, Source Error vs VOID, and Published Prediction Integrity."""

import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.dirname(__file__))

from app.config import settings
from app.database import Base, get_db
from app.main import app as fastapi_app
from app.models import Coupon, CouponItem, Match, OddsCurrent, Prediction, ScraperCache
from app.routers.api import clear_api_cache
from scrapers.external_data import FetchResultList
from services import sync as sync_service
from services.analyzer import analyze_upcoming_matches
from services.settlement import cleanup_multi_market_settled_predictions, settle_finished_matches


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


def test_1_get_coupons_is_strictly_read_only():
    db, engine = _make_memory_session()
    try:
        clear_api_cache()
        now = datetime.now(timezone.utc)
        m = Match(
            iddaa_id="ro_c_m1",
            league="İngiltere Premier Lig",
            country="İngiltere",
            home_team="Arsenal",
            away_team="Chelsea",
            start_time_utc=now - timedelta(minutes=30),
            status="SCHEDULED",
            is_major_league=True,
        )
        db.add(m)
        db.flush()
        p = Prediction(
            match_id=m.id,
            market_key="MS",
            selection_key="1",
            iddaa_odd=1.80,
            confidence_score=75.0,
            is_top_pick=True,
            status="PENDING",
        )
        db.add(p)
        db.flush()
        c = Coupon(
            coupon_date=now.date().isoformat(),
            tier="BANKO",
            total_odd=1.80,
            avg_confidence=75.0,
            status="PENDING",
            is_locked=True,
        )
        db.add(c)
        db.flush()
        db.add(CouponItem(coupon_id=c.id, prediction_id=p.id, odd_at_pick=1.80))
        db.commit()

        client = _make_client(db)
        with patch("scrapers.external_data.fetch_espn_events_for_dates", side_effect=AssertionError("GET /api/coupons must NOT fetch ESPN!")), \
             patch("scrapers.external_data.fetch_fotmob_matches_for_dates", side_effect=AssertionError("GET /api/coupons must NOT fetch FotMob!")), \
             patch("services.settlement.refresh_live_coupon_matches", side_effect=AssertionError("GET /api/coupons must NOT call refresh_live_coupon_matches!")):
            res = client.get("/api/coupons")
            assert res.status_code == 200
            data = res.json()
            assert len(data["coupons"]) == 1
        print("TEST_1_GET_COUPONS_READ_ONLY: PASS")
    finally:
        clear_api_cache()
        fastapi_app.dependency_overrides.clear()
        db.close()
        engine.dispose()


def test_2_shared_advisory_lock_and_sync_lock_release_on_early_error():
    db, engine = _make_memory_session()
    try:
        # 2a: main.py and sync.py share the exact same advisory lock key
        from app import main as main_mod
        assert main_mod._PG_SETTLE_LOCK_KEY == sync_service.PG_PIPELINE_LOCK_KEY

        # 2b: Dedicated physical connection lock/unlock on mock PostgreSQL bind
        mock_conn = MagicMock()
        mock_conn.execute.return_value.scalar.return_value = True
        mock_bind = MagicMock()
        mock_bind.dialect.name = "postgresql"
        mock_bind.connect.return_value = mock_conn

        locked, conn = sync_service.acquire_pg_advisory_lock(mock_bind)
        assert locked is True and conn is mock_conn
        sync_service.release_pg_advisory_lock(conn)
        assert mock_conn.execute.call_count == 2
        assert mock_conn.close.call_count == 1

        # 2c: Early DB error inside run_sync_pipeline must still release _SYNC_LOCK
        assert not sync_service._SYNC_LOCK.locked()
        with patch.object(sync_service, "SessionLocal", side_effect=RuntimeError("early db failure")):
            try:
                sync_service.run_sync_pipeline()
                assert False, "Expected RuntimeError"
            except RuntimeError:
                pass
        assert not sync_service._SYNC_LOCK.locked(), "_SYNC_LOCK leaked after early DB failure!"
        print("TEST_2_SHARED_LOCK_AND_LEAK_GUARD: PASS")
    finally:
        db.close()
        engine.dispose()


def test_3_source_outage_no_void_and_7d_settle_and_coupon_reconcile():
    db, engine = _make_memory_session()
    try:
        now = datetime.now(timezone.utc)
        # Match A: 60h old (>48h), still SCHEDULED -> source outage (timeout/500) must NOT VOID it!
        m_outage = Match(
            iddaa_id="p3_outage",
            league="İngiltere Premier Lig",
            country="İngiltere",
            home_team="Liverpool",
            away_team="Everton",
            start_time_utc=now - timedelta(hours=60),
            status="SCHEDULED",
            is_major_league=True,
        )
        # Match B: 60h old (>48h), healthy empty source -> SHOULD become VOID
        m_healthy_missing = Match(
            iddaa_id="p3_missing",
            league="İspanya La Liga",
            country="İspanya",
            home_team="Real Madrid",
            away_team="Getafe",
            start_time_utc=now - timedelta(hours=60),
            status="SCHEDULED",
            is_major_league=True,
        )
        db.add_all([m_outage, m_healthy_missing])
        db.flush()

        p_out = Prediction(
            match_id=m_outage.id,
            market_key="MS",
            selection_key="1",
            iddaa_odd=1.75,
            confidence_score=74.0,
            is_top_pick=True,
            status="PENDING",
        )
        p_miss = Prediction(
            match_id=m_healthy_missing.id,
            market_key="MS",
            selection_key="1",
            iddaa_odd=1.60,
            confidence_score=72.0,
            is_top_pick=True,
            status="PENDING",
        )
        db.add_all([p_out, p_miss])
        db.commit()

        # 3a: Source error (ESPN timeout -> FetchResultList(had_error=True)) must keep m_outage PENDING
        err_espn = FetchResultList()
        err_espn.had_error = True
        err_fm = FetchResultList()
        err_fm.had_error = True
        with patch("services.settlement.fetch_fotmob_matches_for_dates", return_value=err_fm):
            settle_finished_matches(db, espn_events=err_espn)

        db.refresh(m_outage)
        db.refresh(p_out)
        assert m_outage.status == "SCHEDULED" and p_out.status == "PENDING", (
            f"Source outage prematurely VOIDed 60h match: {m_outage.status}/{p_out.status}"
        )

        # 3b: Healthy empty source (had_error=False) voids 60h+ missing match
        with patch("services.settlement.fetch_fotmob_matches_for_dates", return_value=[]):
            settle_finished_matches(db, espn_events=[], fotmob_events=[])
        db.refresh(m_healthy_missing)
        db.refresh(p_miss)
        assert m_healthy_missing.status == "VOID" and p_miss.status == "VOID"

        # 3c: trigger_cron_settle sees 60h stuck PENDING match within 7-day window
        m_outage.status = "SCHEDULED"
        p_out.status = "PENDING"
        db.commit()
        client = _make_client(db)
        with patch.object(settings, "cron_secret", "test-secret"), \
             patch("app.main.settle_finished_matches", return_value=1) as mock_settle:
            res = client.post("/api/cron/settle", headers={"X-Cron-Secret": "test-secret"})
            assert res.status_code == 200
            assert res.json()["skipped_external"] is False
            assert mock_settle.call_count == 1

        # 3d: Reconcile closed coupon when wrongly-VOIDed prediction on FINISHED match is re-evaluated to LOST
        m_fin = Match(
            iddaa_id="p3_fin",
            league="Almanya Bundesliga",
            country="Almanya",
            home_team="Bayern",
            away_team="Dortmund",
            start_time_utc=now - timedelta(hours=3),
            status="FINISHED",
            home_score=1,
            away_score=2,
            is_major_league=True,
        )
        db.add(m_fin)
        db.flush()
        p_wrong_void = Prediction(
            match_id=m_fin.id,
            market_key="MS",
            selection_key="1",
            iddaa_odd=1.80,
            confidence_score=76.0,
            is_top_pick=True,
            status="VOID",  # wrongly voided earlier
            settled_at=now - timedelta(minutes=10),
        )
        db.add(p_wrong_void)
        db.flush()
        c_closed = Coupon(
            coupon_date=now.date().isoformat(),
            tier="BANKO",
            total_odd=1.0,  # was voided
            avg_confidence=76.0,
            status="VOID",
            is_locked=True,
        )
        db.add(c_closed)
        db.flush()
        db.add(CouponItem(coupon_id=c_closed.id, prediction_id=p_wrong_void.id, odd_at_pick=1.80))
        db.commit()

        cleanup_multi_market_settled_predictions(db)
        db.refresh(p_wrong_void)
        db.refresh(c_closed)
        assert p_wrong_void.status == "LOST"
        assert c_closed.status == "LOST", f"Closed coupon was not reconciled: {c_closed.status}"

        print("TEST_3_SOURCE_ERROR_7D_AND_COUPON_RECONCILE: PASS")
    finally:
        fastapi_app.dependency_overrides.clear()
        db.close()
        engine.dispose()


def test_4_published_prediction_not_deleted_and_strict_prediction_id():
    db, engine = _make_memory_session()
    try:
        now = datetime.now(timezone.utc)
        m = Match(
            iddaa_id="p3_pub",
            league="İtalya Serie A",
            country="İtalya",
            home_team="Inter",
            away_team="Milan",
            start_time_utc=now + timedelta(hours=5),
            status="SCHEDULED",
            is_major_league=True,
        )
        db.add(m)
        db.flush()

        # Published official prediction whose odd just dropped below MIN_ODD_RULE (1.30 -> 1.22)
        p_pub = Prediction(
            match_id=m.id,
            market_key="MS",
            selection_key="1",
            iddaa_odd=1.35,
            published_odd=1.35,
            confidence_score=76.0,
            published_confidence=76.0,
            is_top_pick=True,
            published_at=now - timedelta(hours=1),
            status="PENDING",
        )
        db.add(p_pub)
        db.add(
            OddsCurrent(
                match_id=m.id,
                market_key="MS",
                selection_key="1",
                iddaa_odd=1.22,  # below MIN_ODD_RULE!
                opening_odd=1.35,
            )
        )
        db.add(
            OddsCurrent(
                match_id=m.id,
                market_key="AU_25",
                selection_key="UST",
                iddaa_odd=1.75,
                opening_odd=1.75,
            )
        )
        db.commit()
        pub_id = p_pub.id

        analyze_upcoming_matches(db)
        kept = db.query(Prediction).filter(Prediction.id == pub_id).first()
        assert kept is not None, "Published prediction was deleted when odd dropped below MIN_ODD_RULE!"
        assert kept.is_top_pick is True, "Published prediction lost is_top_pick!"

        # get_match_detail with invalid prediction_id must return 404 (not silent fallback)
        client = _make_client(db)
        r_bad = client.get(f"/api/matches/{m.id}?prediction_id=999999")
        assert r_bad.status_code == 404, f"Expected 404 for unknown prediction_id, got {r_bad.status_code}"
        r_ok = client.get(f"/api/matches/{m.id}")
        assert r_ok.status_code == 200 and r_ok.json()["top_prediction"]["prediction_id"] == pub_id

        print("TEST_4_PUBLISHED_GUARD_AND_STRICT_PRED_ID: PASS")
    finally:
        fastapi_app.dependency_overrides.clear()
        db.close()
        engine.dispose()


if __name__ == "__main__":
    test_1_get_coupons_is_strictly_read_only()
    test_2_shared_advisory_lock_and_sync_lock_release_on_early_error()
    test_3_source_outage_no_void_and_7d_settle_and_coupon_reconcile()
    test_4_published_prediction_not_deleted_and_strict_prediction_id()
    print("ALL_PAKET3_INTEGRITY_TESTS: PASS")
