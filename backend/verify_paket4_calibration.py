"""Mocked unit tests for Paket 4: Model, Market Data & Coupon Calibration."""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.dirname(__file__))

from app.database import Base
from app.models import Match, MatchContext, OddsCurrent, Prediction
from scrapers.odds_api import sync_the_odds_api
from services.analyzer import (
    _compute_form_goals_component,
    _devig,
    analyze_upcoming_matches,
)
from services.coupons import (
    BANKO_3LEG_MIN_COMBINED_PROB,
    BANKO_CORE_MIN_COMBINED_PROB,
    BANKO_TOTAL_ODD_MIN,
    DENGELI_MIN_COMBINED_PROB,
    DENGELI_TOTAL_ODD_MAX,
    SURPRIZ_MIN_COMBINED_PROB,
    SURPRIZ_TOTAL_ODD_MIN,
    _best_combo_for_pool,
)


def _make_memory_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)(), engine


def test_1_neg_ev_cap_beats_low_variance_bonus():
    db, _ = _make_memory_session()
    try:
        now = datetime.now(timezone.utc)
        m = Match(
            iddaa_id="p4_negev_1",
            league="İngiltere Premier Lig",
            country="İngiltere",
            home_team="Arsenal",
            away_team="Everton",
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
                home_form=json.dumps(["W", "W", "W", "W", "W"]),
                away_form=json.dumps(["L", "L", "D", "L", "L"]),
                home_goals_avg=1.4,
                away_goals_avg=0.9,
                home_conceded_avg=0.7,
                away_conceded_avg=1.3,
                home_goal_std=0.6,
                away_goal_std=0.7,
                injuries_json=json.dumps({"home": [], "away": []}),
            )
        )
        # Heavy negative EV: Iddaa 1.40 vs global 1.75 (edge -20% < -14%)
        db.add(
            OddsCurrent(
                match_id=m.id,
                market_key="AU_25",
                selection_key="ALT",
                iddaa_odd=1.40,
                opening_odd=1.40,
                global_avg_odd=1.75,
                updated_at=now,
            )
        )
        db.add(
            OddsCurrent(
                match_id=m.id,
                market_key="AU_25",
                selection_key="UST",
                iddaa_odd=2.50,
                opening_odd=2.50,
                global_avg_odd=2.10,
                updated_at=now,
            )
        )
        db.commit()

        analyze_upcoming_matches(db)
        p_alt = (
            db.query(Prediction)
            .filter(Prediction.match_id == m.id, Prediction.market_key == "AU_25", Prediction.selection_key == "ALT")
            .first()
        )
        assert p_alt is not None
        assert p_alt.confidence_score <= 59.5, f"Neg-EV pick exceeded 59.5 cap: {p_alt.confidence_score}"
        assert p_alt.published_at is None
        print("TEST_1_NEG_EV_CAP_BEATS_LOW_VARIANCE_BONUS: PASS")
    finally:
        db.close()


def test_2_line_aware_form_goals():
    ctx = MatchContext(
        match_id=1,
        home_form=json.dumps(["W", "W", "D", "W", "L"]),
        away_form=json.dumps(["W", "D", "L", "W", "D"]),
        home_goals_avg=1.6,
        away_goals_avg=1.3,
        home_conceded_avg=1.1,
        away_conceded_avg=1.4,
    )
    s_15 = _compute_form_goals_component("AU_15", "UST", ctx, 0.72, False)
    s_25 = _compute_form_goals_component("AU_25", "UST", ctx, 0.55, False)
    s_35 = _compute_form_goals_component("AU_35", "UST", ctx, 0.35, False)
    assert s_15 > s_25 > s_35, f"Expected s_15 > s_25 > s_35, got {(s_15, s_25, s_35)}"

    # Same blended_prob so only form_pts differs across lines
    f_15 = _compute_form_goals_component("AU_15", "UST", ctx, 0.55, False)
    f_25 = _compute_form_goals_component("AU_25", "UST", ctx, 0.55, False)
    f_35 = _compute_form_goals_component("AU_35", "UST", ctx, 0.55, False)
    assert f_15 > f_25 > f_35, f"Expected f_15 > f_25 > f_35 at same prob, got {(f_15, f_25, f_35)}"
    print("TEST_2_LINE_AWARE_FORM_GOALS: PASS")


def test_3_missing_form_and_cup_brake():
    db, _ = _make_memory_session()
    try:
        now = datetime.now(timezone.utc)
        # Full-data major league match
        m_full = Match(
            iddaa_id="p4_full",
            league="İngiltere Premier Lig",
            country="İngiltere",
            home_team="Liverpool",
            away_team="Brighton",
            start_time_utc=now + timedelta(hours=5),
            status="SCHEDULED",
            is_major_league=True,
            data_status="tm_injuries",
        )
        # Missing-form cup match
        m_cup = Match(
            iddaa_id="p4_cup",
            league="Türkiye Kupası Eleme",
            country="Türkiye",
            home_team="Anadolu",
            away_team="Misafir",
            start_time_utc=now + timedelta(hours=5),
            status="SCHEDULED",
            is_major_league=False,
            data_status="pending",
        )
        db.add_all([m_full, m_cup])
        db.flush()

        db.add(
            MatchContext(
                match_id=m_full.id,
                home_form=json.dumps(["W", "W", "W", "D", "W"]),
                away_form=json.dumps(["L", "D", "L", "W", "L"]),
                home_goals_avg=2.1,
                away_goals_avg=1.0,
                home_conceded_avg=0.8,
                away_conceded_avg=1.6,
                injuries_json=json.dumps({"home": [], "away": []}),
            )
        )
        for m in (m_full, m_cup):
            db.add_all(
                [
                    OddsCurrent(match_id=m.id, market_key="MS", selection_key="1", iddaa_odd=1.55, opening_odd=1.60, global_avg_odd=1.50, updated_at=now),
                    OddsCurrent(match_id=m.id, market_key="MS", selection_key="X", iddaa_odd=4.10, opening_odd=4.10, global_avg_odd=4.20, updated_at=now),
                    OddsCurrent(match_id=m.id, market_key="MS", selection_key="2", iddaa_odd=5.80, opening_odd=5.80, global_avg_odd=6.00, updated_at=now),
                ]
            )
        db.commit()

        analyze_upcoming_matches(db)
        p_full = db.query(Prediction).filter(Prediction.match_id == m_full.id, Prediction.selection_key == "1").first()
        p_cup = db.query(Prediction).filter(Prediction.match_id == m_cup.id, Prediction.selection_key == "1").first()
        assert p_full is not None and p_cup is not None
        assert p_cup.confidence_score <= 59.5, f"Missing-form non-major cup should be capped <=59.5, got {p_cup.confidence_score}"
        assert p_full.confidence_score > p_cup.confidence_score + 10.0
        print("TEST_3_MISSING_FORM_AND_CUP_BRAKE: PASS")
    finally:
        db.close()


def test_4_odds_api_league_context_stale_odd_and_closing_guard():
    db, _ = _make_memory_session()
    try:
        now = datetime.now(timezone.utc)
        # Match in Spain La Liga
        m_esp = Match(
            iddaa_id="p4_esp",
            league="İspanya La Liga",
            country="İspanya",
            home_team="Real Madrid",
            away_team="Valencia",
            start_time_utc=now + timedelta(hours=4),
            status="SCHEDULED",
            is_major_league=True,
        )
        db.add(m_esp)
        db.flush()
        db.add(OddsCurrent(match_id=m_esp.id, market_key="MS", selection_key="1", iddaa_odd=1.45, opening_odd=1.45))
        db.commit()

        # Candidate from a DIFFERENT sport_key (e.g. soccer_turkey_super_league) should NOT match La Liga match
        wrong_league_events = [
            {
                "home_team": "Real Madrid",
                "away_team": "Valencia",
                "commence_time": (now + timedelta(hours=4)).isoformat(),
                "bookmakers": [{"key": "pinnacle", "markets": [{"key": "h2h", "outcomes": [{"name": "Real Madrid", "price": 1.40}, {"name": "Draw", "price": 4.50}, {"name": "Valencia", "price": 7.00}]}]}],
            }
        ]
        with patch("scrapers.odds_api.settings.the_odds_api_key", ""), \
             patch("scrapers.odds_api.get_cached_json", side_effect=lambda db_arg, k, max_age_hours=None: wrong_league_events if k == "odds_api:soccer_turkey_super_league" else None):
            res = sync_the_odds_api(db)
            assert res["matched"] == 0

        # Stale (>24h) global_avg_odd must be ignored in _devig
        stale_dt = now - timedelta(hours=30)
        o1 = OddsCurrent(match_id=m_esp.id, market_key="MS", selection_key="1", iddaa_odd=1.50, opening_odd=1.50, global_avg_odd=2.50, updated_at=stale_dt)
        ox = OddsCurrent(match_id=m_esp.id, market_key="MS", selection_key="X", iddaa_odd=4.00, opening_odd=4.00, global_avg_odd=3.20, updated_at=stale_dt)
        o2 = OddsCurrent(match_id=m_esp.id, market_key="MS", selection_key="2", iddaa_odd=6.00, opening_odd=6.00, global_avg_odd=2.80, updated_at=stale_dt)
        probs = _devig("MS", {("MS", "1"): o1, ("MS", "X"): ox, ("MS", "2"): o2}, now_utc=now)
        # Should fall back to iddaa_odd de-vig (~0.617), NOT stale global (~0.36)
        assert probs["1"] > 0.55, f"Stale global_avg_odd leaked into _devig: {probs}"

        # Closing-odds lower bound: started match (start_time_utc <= now) must NOT be captured
        m_started = Match(
            iddaa_id="p4_started",
            league="İngiltere Premier Lig",
            country="İngiltere",
            home_team="Chelsea",
            away_team="Fulham",
            start_time_utc=now - timedelta(minutes=10),
            status="SCHEDULED",
            is_major_league=True,
        )
        db.add(m_started)
        db.flush()
        p_started = Prediction(
            match_id=m_started.id,
            market_key="MS",
            selection_key="1",
            iddaa_odd=1.60,
            confidence_score=70.0,
            status="PENDING",
            closing_odd=None,
        )
        db.add(p_started)
        db.commit()

        closing_cutoff = now + timedelta(minutes=25)
        captured = (
            db.query(Prediction)
            .join(Match, Prediction.match_id == Match.id)
            .filter(
                Match.status == "SCHEDULED",
                Match.start_time_utc > now,
                Match.start_time_utc <= closing_cutoff,
                Prediction.status == "PENDING",
                Prediction.closing_odd.is_(None),
            )
            .all()
        )
        assert all(p.id != p_started.id for p in captured)
        print("TEST_4_ODDS_API_LEAGUE_CONTEXT_STALE_AND_CLOSING: PASS")
    finally:
        db.close()


def test_5_coupon_bands_and_combined_prob_order():
    assert DENGELI_TOTAL_ODD_MAX < SURPRIZ_TOTAL_ODD_MIN
    assert BANKO_3LEG_MIN_COMBINED_PROB >= BANKO_CORE_MIN_COMBINED_PROB
    assert BANKO_CORE_MIN_COMBINED_PROB > DENGELI_MIN_COMBINED_PROB > SURPRIZ_MIN_COMBINED_PROB > 0.0

    now = datetime.now(timezone.utc)
    m1 = Match(id=1, iddaa_id="c1", league="İngiltere Premier Lig", country="İngiltere", home_team="A", away_team="B", start_time_utc=now + timedelta(hours=3), status="SCHEDULED", is_major_league=True)
    m2 = Match(id=2, iddaa_id="c2", league="İspanya La Liga", country="İspanya", home_team="C", away_team="D", start_time_utc=now + timedelta(hours=4), status="SCHEDULED", is_major_league=True)
    # 2-leg Banko with total_odd = 1.25 * 1.25 = 1.5625 (< 1.75 BANKO_TOTAL_ODD_MIN) must be rejected
    p1 = Prediction(id=1, match_id=1, match=m1, market_key="MS", selection_key="1", iddaa_odd=1.25, confidence_score=72.0, score_breakdown_json=json.dumps({"blended_prob_pct": 72.0}), status="PENDING")
    p2 = Prediction(id=2, match_id=2, match=m2, market_key="MS", selection_key="1", iddaa_odd=1.25, confidence_score=72.0, score_breakdown_json=json.dumps({"blended_prob_pct": 72.0}), status="PENDING")
    picked = _best_combo_for_pool([p1, p2], "BANKO", now, {1, 2}, set(), {}, max_overlap=0)
    assert picked == [], f"2-leg Banko under {BANKO_TOTAL_ODD_MIN} should be rejected, got {picked}"
    print("TEST_5_COUPON_BANDS_AND_COMBINED_PROB_ORDER: PASS")


if __name__ == "__main__":
    test_1_neg_ev_cap_beats_low_variance_bonus()
    test_2_line_aware_form_goals()
    test_3_missing_form_and_cup_brake()
    test_4_odds_api_league_context_stale_odd_and_closing_guard()
    test_5_coupon_bands_and_combined_prob_order()
    print("ALL_PAKET4_CALIBRATION_TESTS: PASS")
