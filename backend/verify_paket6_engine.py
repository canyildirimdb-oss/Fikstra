"""Mocked unit tests for Paket 6: Model Versioning, Frozen Snapshot, No-Vig CLV, Multi-Candidate Coupons & Physical Match Dedup."""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.dirname(__file__))

from app.config import settings
from app.database import Base, get_db
from app.main import app as fastapi_app
from app.models import Match, MatchContext, OddsCurrent, Prediction, SportotoMatch, SportotoWeek
from app.sportoto_sync import sync_sportoto_auto
from services.analyzer import MODEL_VERSION, analyze_upcoming_matches
from services.coupons import _best_combo_for_pool
from services.sync import _compute_closing_no_vig_prob, _find_existing_physical_match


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


def test_1_frozen_snapshot_and_model_version_immutable():
    db, _ = _make_memory_session()
    try:
        now = datetime.now(timezone.utc)
        m = Match(
            iddaa_id="p6_snap_1",
            league="İngiltere Premier Lig",
            country="İngiltere",
            home_team="Arsenal",
            away_team="Brentford",
            start_time_utc=now + timedelta(hours=6),
            status="SCHEDULED",
            is_major_league=True,
            data_status="tm_injuries",
        )
        db.add(m)
        db.flush()
        db.add(
            MatchContext(
                match_id=m.id,
                home_form=json.dumps(["W", "W", "W", "W", "D"]),
                away_form=json.dumps(["L", "L", "D", "L", "L"]),
                home_goals_avg=2.2,
                away_goals_avg=0.8,
                home_conceded_avg=0.7,
                away_conceded_avg=1.7,
                injuries_json=json.dumps({"home": [], "away": []}),
            )
        )
        o1 = OddsCurrent(match_id=m.id, market_key="MS", selection_key="1", iddaa_odd=1.55, opening_odd=1.60, global_avg_odd=1.50, updated_at=now)
        ox = OddsCurrent(match_id=m.id, market_key="MS", selection_key="X", iddaa_odd=4.20, opening_odd=4.20, global_avg_odd=4.30, updated_at=now)
        o2 = OddsCurrent(match_id=m.id, market_key="MS", selection_key="2", iddaa_odd=6.00, opening_odd=6.00, global_avg_odd=6.20, updated_at=now)
        db.add_all([o1, ox, o2])
        db.commit()

        analyze_upcoming_matches(db)
        pub_p = db.query(Prediction).filter(Prediction.match_id == m.id, Prediction.is_top_pick.is_(True)).first()
        assert pub_p is not None and pub_p.published_at is not None
        assert pub_p.model_version == MODEL_VERSION
        assert pub_p.published_snapshot_json is not None
        first_snap = pub_p.published_snapshot_json
        first_odd = json.loads(first_snap)["odd"]

        # Mutate live odd and re-run analyzer: frozen snapshot must NOT be overwritten
        o1.iddaa_odd = 1.90
        db.commit()
        analyze_upcoming_matches(db)
        db.refresh(pub_p)
        assert pub_p.published_snapshot_json == first_snap
        assert json.loads(pub_p.published_snapshot_json)["odd"] == first_odd

        # Match detail must prioritize frozen snapshot
        client = _make_client(db)
        r = client.get(f"/api/matches/{m.id}")
        assert r.status_code == 200
        tp = r.json()["top_prediction"]
        assert tp["iddaa_odd"] == first_odd
        assert tp["model_version"] == MODEL_VERSION
        print("TEST_1_FROZEN_SNAPSHOT_AND_MODEL_VERSION_IMMUTABLE: PASS")
    finally:
        fastapi_app.dependency_overrides.clear()
        db.close()


def test_2_no_vig_clv_and_admin_diagnostics():
    db, _ = _make_memory_session()
    try:
        now = datetime.now(timezone.utc)
        # De-vig MS odds (1.50, 4.00, 6.00) -> sum = 0.6667 + 0.25 + 0.1667 = 1.0833 -> p1 = 0.6667 / 1.0833 = 0.6154
        o1 = OddsCurrent(match_id=1, market_key="MS", selection_key="1", iddaa_odd=1.50, opening_odd=1.50)
        ox = OddsCurrent(match_id=1, market_key="MS", selection_key="X", iddaa_odd=4.00, opening_odd=4.00)
        o2 = OddsCurrent(match_id=1, market_key="MS", selection_key="2", iddaa_odd=6.00, opening_odd=6.00)
        nv = _compute_closing_no_vig_prob("MS", "1", 1.50, {("MS", "1"): o1, ("MS", "X"): ox, ("MS", "2"): o2})
        assert nv is not None and abs(nv - 0.6154) < 0.002, f"Unexpected no-vig prob: {nv}"

        # Seed settled legacy & v4_calibrated picks
        for idx, (ver, st, odd_val, nv_prob) in enumerate([
            (None, "WON", 1.70, 0.60),
            ("v4_calibrated", "LOST", 1.90, 0.50),
        ]):
            m = Match(
                iddaa_id=f"p6_diag_{idx}",
                league="İspanya La Liga",
                country="İspanya",
                home_team=f"H{idx}",
                away_team=f"A{idx}",
                start_time_utc=now - timedelta(days=2 + idx),
                status="FINISHED",
                home_score=2 if st == "WON" else 0,
                away_score=0 if st == "WON" else 1,
                is_major_league=True,
            )
            db.add(m)
            db.flush()
            db.add(
                Prediction(
                    match_id=m.id,
                    market_key="MS",
                    selection_key="1",
                    iddaa_odd=odd_val,
                    published_odd=odd_val,
                    confidence_score=70.0,
                    published_confidence=70.0,
                    published_prob=0.62,
                    published_at=now - timedelta(days=3 + idx),
                    closing_odd=odd_val - 0.05,
                    closing_no_vig_prob=nv_prob,
                    is_top_pick=True,
                    model_version=ver,
                    status=st,
                )
            )
        db.commit()

        client = _make_client(db)
        with patch.object(settings, "cron_secret", "diag-secret"):
            r_unauth = client.get("/api/admin/model-diagnostics")
            assert r_unauth.status_code in (401, 403)

            r_ok = client.get("/api/admin/model-diagnostics", headers={"X-Cron-Secret": "diag-secret"})
            assert r_ok.status_code == 200
            data = r_ok.json()
            assert data["total_settled"] == 2
            assert "legacy" in data["by_model_version"]
            assert "v4_calibrated" in data["by_model_version"]
            assert data["by_model_version"]["v4_calibrated"]["avg_no_vig_clv_pct"] is not None
        print("TEST_2_NO_VIG_CLV_AND_ADMIN_DIAGNOSTICS: PASS")
    finally:
        fastapi_app.dependency_overrides.clear()
        db.close()


def test_3_coupon_multi_candidate_per_match_never_duplicates_match():
    now = datetime.now(timezone.utc)
    m1 = Match(id=10, iddaa_id="c10", league="İngiltere Premier Lig", country="İngiltere", home_team="T1", away_team="T2", start_time_utc=now + timedelta(hours=3), status="SCHEDULED", is_major_league=True)
    m2 = Match(id=20, iddaa_id="c20", league="İspanya La Liga", country="İspanya", home_team="T3", away_team="T4", start_time_utc=now + timedelta(hours=4), status="SCHEDULED", is_major_league=True)

    # Match 10's #1 pick (odd 1.25) + Match 20's pick (odd 1.25) -> 1.56 < 1.75 (invalid for Banko!).
    # Match 10's 2nd pick (odd 1.50) + Match 20's pick (odd 1.25) -> 1.875 in [1.75, 2.65] (valid!).
    p1_top = Prediction(id=101, match_id=10, match=m1, market_key="CS", selection_key="1X", iddaa_odd=1.25, confidence_score=80.0, score_breakdown_json=json.dumps({"blended_prob_pct": 78.0}), status="PENDING")
    p1_alt = Prediction(id=102, match_id=10, match=m1, market_key="MS", selection_key="1", iddaa_odd=1.50, confidence_score=74.0, score_breakdown_json=json.dumps({"blended_prob_pct": 66.0}), status="PENDING")
    p2_top = Prediction(id=201, match_id=20, match=m2, market_key="CS", selection_key="1X", iddaa_odd=1.25, confidence_score=76.0, score_breakdown_json=json.dumps({"blended_prob_pct": 74.0}), status="PENDING")

    picked = _best_combo_for_pool([p1_top, p1_alt, p2_top], "BANKO", now, {101, 201}, set(), {}, max_overlap=0)
    assert len(picked) == 2
    assert {p.id for p in picked} == {102, 201}
    assert len({p.match_id for p in picked}) == len(picked)
    print("TEST_3_COUPON_MULTI_CANDIDATE_NO_DUPLICATE_MATCH: PASS")


def test_4_physical_match_dedup():
    db, _ = _make_memory_session()
    try:
        now = datetime.now(timezone.utc)
        existing = Match(
            iddaa_id="old_id_100",
            league="Almanya Bundesliga",
            country="Almanya",
            home_team="Bayern Münih",
            away_team="Borussia Dortmund",
            start_time_utc=now + timedelta(hours=5),
            status="SCHEDULED",
            is_major_league=True,
        )
        db.add(existing)
        db.commit()

        new_item = {
            "iddaa_id": "new_id_999",
            "home_team": "Bayern Munih",
            "away_team": "Borussia Dortmund",
            "start_time_utc": now + timedelta(hours=5, minutes=10),
        }
        matched = _find_existing_physical_match(db, new_item)
        assert matched is not None and matched.id == existing.id
        print("TEST_4_PHYSICAL_MATCH_DEDUP: PASS")
    finally:
        db.close()


def test_5_sportoto_published_week_probabilities_frozen():
    db, _ = _make_memory_session()
    try:
        now = datetime.now(timezone.utc)
        w = SportotoWeek(external_id="toto_p6_w1", title="Hafta 1", status="PUBLISHED", published_at=now - timedelta(hours=2))
        db.add(w)
        db.flush()
        for slot in range(1, 16):
            db.add(
                SportotoMatch(
                    week_id=w.id,
                    slot_no=slot,
                    home_team=f"Ev{slot}",
                    away_team=f"Dep{slot}",
                    source="market_devig",
                    odd_1=2.0,
                    odd_x=3.2,
                    odd_2=3.5,
                    prob_1=0.45,
                    prob_x=0.30,
                    prob_2=0.25,
                    actual_result=None,
                )
            )
        db.commit()

        fake_bulletin = {
            "external_id": "toto_p6_w1",
            "source": "mock",
            "title": "Hafta 1",
            "column_price": 10.0,
            "events": [
                {
                    "slot_no": slot,
                    "home_team": f"Ev{slot}",
                    "away_team": f"Dep{slot}",
                    "odd_1": 1.30,
                    "odd_x": 5.00,
                    "odd_2": 8.00,
                    "actual_result": "1" if slot == 1 else None,
                }
                for slot in range(1, 16)
            ],
        }
        with patch("app.sportoto_sync._fetch_bulletin_multi_source", return_value=(fake_bulletin, [])), \
             patch("app.sportoto_sync._fetch_iddaa_sportsbook_odds", return_value=[]):
            sync_sportoto_auto(db, trigger_notifications=False)

        sm1 = db.query(SportotoMatch).filter(SportotoMatch.week_id == w.id, SportotoMatch.slot_no == 1).first()
        assert sm1 is not None
        assert sm1.prob_1 == 0.45, f"Published week prob_1 was overwritten: {sm1.prob_1}"
        assert sm1.actual_result == "1"
        print("TEST_5_SPORTOTO_PUBLISHED_WEEK_PROBS_FROZEN: PASS")
    finally:
        db.close()


if __name__ == "__main__":
    test_1_frozen_snapshot_and_model_version_immutable()
    test_2_no_vig_clv_and_admin_diagnostics()
    test_3_coupon_multi_candidate_per_match_never_duplicates_match()
    test_4_physical_match_dedup()
    test_5_sportoto_published_week_probabilities_frozen()
    print("ALL_PAKET6_ENGINE_TESTS: PASS")
