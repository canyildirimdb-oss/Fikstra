"""Mocked unit tests for Paket 2: Performance Single Source, Archive Pagination & Year-Crossing Dates."""

import os
import sys
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.dirname(__file__))

from app.database import Base, get_db
from app.main import app as fastapi_app
from app.models import Match, OddsHistory, Prediction
from app.routers.api import clear_api_cache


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


def test_1_single_population_65_plus_and_void_isolation():
    db, engine = _make_memory_session()
    try:
        clear_api_cache()
        base_dt = datetime(2026, 11, 1, 15, 0, tzinfo=timezone.utc)
        for idx in range(70):
            start_dt = base_dt + timedelta(hours=idx * 2)
            m = Match(
                iddaa_id=f"p2_m_{idx}",
                league="İngiltere Premier Lig" if idx % 2 == 0 else "İspanya La Liga",
                country="İngiltere" if idx % 2 == 0 else "İspanya",
                home_team=f"Home{idx}",
                away_team=f"Away{idx}",
                start_time_utc=start_dt,
                status="FINISHED",
                home_score=2,
                away_score=1,
                is_major_league=True,
            )
            db.add(m)
            db.flush()

            # 60-67 Dengeli, 68-74 Guclu, 75+ Elit
            conf = 64.0 if idx % 3 == 0 else (71.0 if idx % 3 == 1 else 78.0)
            mkt = "MS" if idx < 40 else ("AU_25" if idx < 69 else "KG")
            sel = "1" if mkt == "MS" else ("UST" if mkt == "AU_25" else "VAR")
            status = "WON" if idx % 4 != 0 else "LOST"
            # For idx == 69 (only 1 KG match -> 1/1 100%), ensure it's WON
            if mkt == "KG":
                status = "WON"

            db.add(
                Prediction(
                    match_id=m.id,
                    market_key=mkt,
                    selection_key=sel,
                    iddaa_odd=1.85,
                    published_odd=1.85,
                    confidence_score=conf,
                    published_confidence=conf,
                    is_top_pick=True,
                    status=status,
                    published_at=start_dt - timedelta(hours=1),
                    settled_at=base_dt + timedelta(days=30),  # identical settled_at!
                )
            )
            # Also add a VOID prediction on match 0 to verify VOID does NOT shadow WON/LOST
            if idx == 0:
                db.add(
                    Prediction(
                        match_id=m.id,
                        market_key="CS",
                        selection_key="1X",
                        iddaa_odd=1.40,
                        published_odd=1.40,
                        confidence_score=80.0,
                        published_confidence=80.0,
                        is_top_pick=True,
                        status="VOID",
                        published_at=start_dt - timedelta(hours=2),
                        settled_at=base_dt + timedelta(days=31),
                    )
                )
        db.commit()

        client = _make_client(db)
        perf = client.get("/api/performance").json()
        assert perf["total_settled"] == 70, f"Expected 70, got {perf['total_settled']}"
        assert perf["won_count"] + perf["lost_count"] == 70
        assert perf["archive_counts"]["all"] == 70
        assert perf["archive_counts"]["won"] == perf["won_count"]
        assert perf["archive_counts"]["lost"] == perf["lost_count"]

        # Confidence tiers sum must equal 70 (all history, not 50!)
        tier_total = sum(t["total"] for t in perf["confidence_tiers"])
        tier_won = sum(t["won"] for t in perf["confidence_tiers"])
        assert tier_total == 70, f"Expected tier_total=70, got {tier_total}"
        assert tier_won == perf["won_count"]

        # Breakdown decided sum must equal 70 (VOID did not shadow match 0)
        mkt_decided = sum(r["decided"] for r in perf["breakdown"]["by_market"])
        assert mkt_decided == 70, f"Expected mkt_decided=70, got {mkt_decided}"

        # 1/1 (100%) KG must NOT be selected as strongest_market because decided < 5
        assert perf["strongest_market"] is not None
        assert perf["strongest_market"]["label"] != "KG", f"1/1 KG should not win: {perf['strongest_market']}"
        assert perf["strongest_market"]["total"] >= 5

        # Paginated archive: page 3 (offset=50) must return items 51..70
        page3 = client.get("/api/performance/archive?limit=20&offset=50").json()
        assert page3["total"] == 70
        assert len(page3["items"]) == 20
        assert page3["has_more"] is False
        assert page3["counts"]["all"] == 70

        # Filtered archive: status=won & market=ou
        filtered = client.get("/api/performance/archive?status=won&market=ou&limit=10&offset=0").json()
        assert all(it["status"] == "WON" and it["market_key"].startswith("AU_") for it in filtered["items"])
        assert filtered["counts"]["all"] == 70  # unfiltered counts preserved

        print("TEST_1_SINGLE_POPULATION_AND_PAGINATION: PASS")
    finally:
        clear_api_cache()
        fastapi_app.dependency_overrides.clear()
        db.close()
        engine.dispose()


def test_2_deterministic_streak_and_year_crossing_dates():
    db, engine = _make_memory_session()
    try:
        clear_api_cache()
        same_settled = datetime(2027, 1, 2, 10, 0, tzinfo=timezone.utc)
        # Matches across 2026-12-30, 2026-12-31, 2027-01-01 (TR time)
        # Sequence by start_time: W, L, W, W, W -> longest=3, current=3
        specs = [
            (datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc), "WON"),
            (datetime(2026, 12, 30, 18, 0, tzinfo=timezone.utc), "LOST"),
            (datetime(2026, 12, 31, 15, 0, tzinfo=timezone.utc), "WON"),
            (datetime(2026, 12, 31, 19, 0, tzinfo=timezone.utc), "WON"),
            (datetime(2027, 1, 1, 15, 0, tzinfo=timezone.utc), "WON"),
        ]
        m_first = None
        for i, (st, status) in enumerate(specs):
            m = Match(
                iddaa_id=f"yc_m_{i}",
                league="İngiltere Premier Lig",
                country="İngiltere",
                home_team=f"TeamA{i}",
                away_team=f"TeamB{i}",
                start_time_utc=st,
                status="FINISHED",
                is_major_league=True,
            )
            db.add(m)
            db.flush()
            if m_first is None:
                m_first = m
            db.add(
                Prediction(
                    match_id=m.id,
                    market_key="MS",
                    selection_key="1",
                    iddaa_odd=1.80,
                    published_odd=1.80,
                    confidence_score=72.0,
                    published_confidence=72.0,
                    is_top_pick=True,
                    status=status,
                    published_at=st - timedelta(hours=1),
                    settled_at=same_settled,
                )
            )

        # OddsHistory on two different days at the same HH:mm (14:00 TR = 11:00 UTC)
        db.add(
            OddsHistory(
                match_id=m_first.id,
                market_key="MS",
                selection_key="1",
                iddaa_odd=1.90,
                recorded_at=datetime(2026, 12, 29, 11, 0, tzinfo=timezone.utc),
            )
        )
        db.add(
            OddsHistory(
                match_id=m_first.id,
                market_key="MS",
                selection_key="1",
                iddaa_odd=1.75,
                recorded_at=datetime(2026, 12, 30, 11, 0, tzinfo=timezone.utc),
            )
        )
        db.commit()

        client = _make_client(db)
        perf = client.get("/api/performance").json()
        assert perf["longest_win_streak"] == 3, f"Expected longest=3, got {perf['longest_win_streak']}"
        assert perf["current_win_streak"] == 3, f"Expected current=3, got {perf['current_win_streak']}"

        date_keys = [t["date_key"] for t in perf["trend"]]
        assert date_keys == ["2026-12-30", "2026-12-31", "2027-01-01"], f"Unexpected trend order: {date_keys}"
        assert [t["label"] for t in perf["trend"]] == ["30.12", "31.12", "01.01"]

        # Offset-aware ISO-8601 timestamps
        for item in perf["archive"]:
            assert item["settled_at"].endswith("+00:00") or item["settled_at"].endswith("Z")
            assert item["start_time_utc"].endswith("+00:00") or item["start_time_utc"].endswith("Z")

        detail = client.get(f"/api/matches/{m_first.id}").json()
        assert len(detail["odds_history"]) == 2, f"Same HH:mm on different days should not merge: {detail['odds_history']}"

        print("TEST_2_STREAK_AND_YEAR_CROSSING: PASS")
    finally:
        clear_api_cache()
        fastapi_app.dependency_overrides.clear()
        db.close()
        engine.dispose()


if __name__ == "__main__":
    test_1_single_population_65_plus_and_void_isolation()
    test_2_deterministic_streak_and_year_crossing_dates()
    print("ALL_PAKET2_PERFORMANCE_TESTS: PASS")
