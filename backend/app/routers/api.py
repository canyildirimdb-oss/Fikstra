import hashlib
import hmac
import json
import math
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, joinedload

from app.config import is_valid_cron_secret, settings, verify_cron_secret
from app.database import get_db
from app.models import (
    Coupon,
    CouponItem,
    Match,
    MatchContext,
    MatchPulseVote,
    MatchSlipAdd,
    NotificationLog,
    OddsCurrent,
    OddsHistory,
    Prediction,
    ScraperCache,
    SiteAnnouncement,
    SportotoWeek,
    SyncLog,
)
from app.sportoto_engine import optimize_toto, serialize_sportoto_week
from scrapers.iddaa import is_youth_or_women_match
from services.ai_summary import generate_match_summary, sanitize_turkish_summary
from services.analyzer import MAX_HIGHLIGHT_ODD, MIN_ODD_RULE
from services.coupons import extract_leg_probability
from services.sync import is_sync_running, run_sync_pipeline
from utils.formatting import format_league_name_tr, format_pick_tr
from utils.time_utils import is_tr_same_day, is_tr_today_or_next_24h, to_tr_datetime, to_utc_iso, tr_now, tr_today_str

router = APIRouter(prefix="/api", tags=["api"])

API_CACHE_TTL_SEC = 60.0
API_CACHE_MAX_ENTRIES = 200
_API_CACHE: dict[str, tuple[float, Any]] = {}
_LAST_COUPON_LIVE_REFRESH = 0.0
_COUPON_REFRESH_LOCK = threading.Lock()
_API_CACHE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[str, list[float]] = {}
_RATE_LOCK = threading.Lock()


def _extract_client_ip(request: Request) -> str:
    xff_parts = [p.strip() for p in (request.headers.get("x-forwarded-for") or "").split(",") if p.strip()]
    if xff_parts:
        return xff_parts[-1]
    return request.client.host if request.client else "unknown"


def _enforce_ip_rate_limit(request: Request, bucket: str, max_calls: int = 30, window_sec: float = 60.0) -> None:
    ip = _extract_client_ip(request)
    key = f"{bucket}:{ip}"
    now_mono = time.monotonic()
    with _RATE_LOCK:
        hits = [ts for ts in _RATE_BUCKETS.get(key, []) if (now_mono - ts) < window_sec]
        if len(hits) >= max_calls:
            _RATE_BUCKETS[key] = hits
            raise HTTPException(status_code=429, detail="Too many requests")
        hits.append(now_mono)
        _RATE_BUCKETS[key] = hits


_is_valid_cron_secret = is_valid_cron_secret


def clear_api_cache() -> None:
    with _API_CACHE_LOCK:
        _API_CACHE.clear()


def _cache_get(key: str) -> Any:
    now = time.monotonic()
    with _API_CACHE_LOCK:
        entry = _API_CACHE.get(key)
        if not entry:
            return None
        exp, val = entry
        if now > exp:
            _API_CACHE.pop(key, None)
            return None
        # Refresh LRU position
        _API_CACHE[key] = _API_CACHE.pop(key)
        return val


def _cache_set(key: str, val: Any, ttl: float = API_CACHE_TTL_SEC) -> Any:
    with _API_CACHE_LOCK:
        if key in _API_CACHE:
            _API_CACHE.pop(key, None)
        while len(_API_CACHE) >= API_CACHE_MAX_ENTRIES:
            oldest_key = next(iter(_API_CACHE))
            _API_CACHE.pop(oldest_key, None)
        _API_CACHE[key] = (time.monotonic() + ttl, val)
    return val


def _serialize_ctx(ctx: Optional[MatchContext], expected_pick: Optional[str] = None) -> dict:
    if not ctx:
        return {
            "home_form": [],
            "away_form": [],
            "home_goals_avg": None,
            "away_goals_avg": None,
            "home_conceded_avg": None,
            "away_conceded_avg": None,
            "injuries": {"home": [], "away": []},
            "ai_summary": None,
            "ai_source": None,
            "home_elo": None,
            "away_elo": None,
            "home_rank": None,
            "away_rank": None,
            "home_true_xg": None,
            "home_true_xga": None,
            "away_true_xg": None,
            "away_true_xga": None,
            "xg_source": None,
            "home_goal_std": None,
            "away_goal_std": None,
            "home_shots_pg": None,
            "home_sot_pg": None,
            "away_shots_pg": None,
            "away_sot_pg": None,
        }
    summary_valid = bool(
        ctx.ai_summary
        and (expected_pick is None or ctx.ai_summary_pick == expected_pick)
    )
    return {
        "home_form": json.loads(ctx.home_form) if ctx.home_form else [],
        "away_form": json.loads(ctx.away_form) if ctx.away_form else [],
        "home_goals_avg": ctx.home_goals_avg,
        "away_goals_avg": ctx.away_goals_avg,
        "home_conceded_avg": ctx.home_conceded_avg,
        "away_conceded_avg": ctx.away_conceded_avg,
        "injuries": json.loads(ctx.injuries_json) if ctx.injuries_json else {"home": [], "away": []},
        "ai_summary": sanitize_turkish_summary(ctx.ai_summary, ctx.injuries_json) if summary_valid else None,
        "ai_source": ctx.ai_source if summary_valid else None,
        "home_elo": ctx.home_elo,
        "away_elo": ctx.away_elo,
        "home_rank": ctx.home_rank,
        "away_rank": ctx.away_rank,
        "home_true_xg": ctx.home_true_xg,
        "home_true_xga": ctx.home_true_xga,
        "away_true_xg": ctx.away_true_xg,
        "away_true_xga": ctx.away_true_xga,
        "xg_source": ctx.xg_source,
        "home_goal_std": ctx.home_goal_std,
        "away_goal_std": ctx.away_goal_std,
        "home_shots_pg": ctx.home_shots_pg,
        "home_sot_pg": ctx.home_sot_pg,
        "away_shots_pg": ctx.away_shots_pg,
        "away_sot_pg": ctx.away_sot_pg,
    }


def _build_match_detail_ctx(db: Session, m: Match, top_pred: Optional[Prediction]) -> dict:
    from utils.cache import get_cached_json

    ctx_out = _serialize_ctx(
        m.context,
        expected_pick=f"{top_pred.market_key}:{top_pred.selection_key}" if top_pred else None,
    )
    cache_key = f"recent_v4:{m.id}"
    cached_rm = get_cached_json(db, cache_key, ttl_hours=6.0)
    rm = cached_rm if isinstance(cached_rm, dict) else {"home": [], "away": []}
    ctx_out["home_recent_matches"] = rm.get("home") or []
    ctx_out["away_recent_matches"] = rm.get("away") or []
    return ctx_out


def _match_time_info(dt_utc: datetime) -> dict:
    tr_dt = to_tr_datetime(dt_utc)
    return {
        "start_time_utc": to_utc_iso(dt_utc),
        "start_time_tr": tr_dt.strftime("%H:%M"),
        "start_date_tr": tr_dt.strftime("%d.%m"),
        "is_today_24h": is_tr_today_or_next_24h(dt_utc),
    }


def _get_official_settled_predictions(
    db: Session,
    include_void: bool = False,
    order_asc: bool = False,
) -> list[Prediction]:
    """
    Single source of truth for Analizler-published 60+ settled predictions.
    Excludes background/unpublished picks, <60 confidence picks, out-of-range odds,
    and post-kickoff published picks, and deduplicates to 1 official pick per match.
    """
    statuses = ["WON", "LOST", "VOID"] if include_void else ["WON", "LOST"]
    eff_conf = func.coalesce(Prediction.published_confidence, Prediction.confidence_score)
    eff_odd = func.coalesce(Prediction.published_odd, Prediction.iddaa_odd)
    q = (
        db.query(Prediction)
        .options(joinedload(Prediction.match))
        .join(Match, Prediction.match_id == Match.id)
        .filter(
            Prediction.status.in_(statuses),
            Prediction.is_top_pick.is_(True),
            eff_conf >= 60.0,
            eff_odd >= MIN_ODD_RULE,
            eff_odd < MAX_HIGHLIGHT_ODD,
            Prediction.published_at.isnot(None),
            Prediction.published_at < Match.start_time_utc,
        )
    )
    if order_asc:
        q = q.order_by(Match.start_time_utc.asc(), Prediction.id.asc())
    else:
        q = q.order_by(Match.start_time_utc.desc(), Prediction.id.desc())

    all_rows = [p for p in q.all() if p.match]
    # Always prioritize decided (WON/LOST) over VOID when deduplicating per match
    # so VOID rows never shadow official WON/LOST picks across KPIs and Karne.
    best_by_match: dict[int, Prediction] = {}
    ordered_match_ids: list[int] = []
    for p in all_rows:
        if p.match_id not in best_by_match:
            best_by_match[p.match_id] = p
            ordered_match_ids.append(p.match_id)
        elif best_by_match[p.match_id].status == "VOID" and p.status in ("WON", "LOST"):
            best_by_match[p.match_id] = p

    return [best_by_match[mid] for mid in ordered_match_ids]


@router.get("/dashboard/summary")
def get_dashboard_summary(db: Session = Depends(get_db)):
    cached = _cache_get("dashboard_summary")
    if cached is not None:
        return cached

    last_sync = (
        db.query(SyncLog)
        .filter(SyncLog.status == "SUCCESS")
        .order_by(SyncLog.finished_at.desc())
        .first()
    )
    minutes_ago = None
    last_sync_iso = None
    if last_sync and last_sync.finished_at:
        fin = (
            last_sync.finished_at.replace(tzinfo=timezone.utc)
            if last_sync.finished_at.tzinfo is None
            else last_sync.finished_at
        )
        minutes_ago = max(0, int((datetime.now(timezone.utc) - fin).total_seconds() // 60))
        last_sync_iso = fin.isoformat()

    settled_preds = _get_official_settled_predictions(db, include_void=False, order_asc=False)

    won_cnt = sum(1 for p in settled_preds if p.status == "WON")
    win_rate = round((won_cnt / len(settled_preds)) * 100.0, 1) if settled_preds else None

    kickoff_lock = datetime.now(timezone.utc) + timedelta(minutes=5)
    eff_conf_expr = func.coalesce(Prediction.published_confidence, Prediction.confidence_score)
    eff_odd_expr = func.coalesce(Prediction.published_odd, Prediction.iddaa_odd)
    pending = (
        db.query(Prediction)
        .options(joinedload(Prediction.match))
        .join(Match, Prediction.match_id == Match.id)
        .filter(
            Match.status == "SCHEDULED",
            Match.start_time_utc > kickoff_lock,
            Match.is_major_league.is_(True),
            Prediction.status == "PENDING",
            Prediction.is_top_pick.is_(True),
            eff_odd_expr >= MIN_ODD_RULE,
            eff_odd_expr < MAX_HIGHLIGHT_ODD,
            eff_conf_expr >= 60.0,
        )
        .all()
    )
    today_pending = [p for p in pending if is_tr_same_day(p.match.start_time_utc)]
    pool = today_pending or pending

    top_conf = max(
        pool,
        key=lambda p: p.published_confidence if p.published_confidence is not None else p.confidence_score,
        default=None,
    )
    best_value_pool = [
        p
        for p in pool
        if p.value_edge_pct is not None
        and 1.30 <= p.iddaa_odd <= 3.20
        and not is_youth_or_women_match(p.match.league, p.match.home_team, p.match.away_team)
    ]
    best_val = max(
        best_value_pool,
        key=lambda p: (1 if p.match.is_major_league else 0, p.value_edge_pct or -999),
        default=None,
    )
    sharpest_drop = max(
        [
            p
            for p in pool
            if (p.odds_drop_pct or 0) > 0
            and p.iddaa_odd < MAX_HIGHLIGHT_ODD
            and not is_youth_or_women_match(p.match.league, p.match.home_team, p.match.away_team)
        ],
        key=lambda p: p.odds_drop_pct or 0,
        default=None,
    )

    def _mini(p: Optional[Prediction]):
        if not p:
            return None
        return {
            "prediction_id": p.id,
            "match_id": p.match_id,
            "match_name": f"{p.match.home_team} - {p.match.away_team}",
            "league": format_league_name_tr(p.match.league),
            "market_key": p.market_key,
            "selection_key": p.selection_key,
            "iddaa_odd": p.published_odd if p.published_odd is not None else p.iddaa_odd,
            "global_odd": p.global_odd,
            "confidence_score": p.published_confidence if p.published_confidence is not None else p.confidence_score,
            "value_edge_pct": p.value_edge_pct,
            "odds_drop_pct": p.odds_drop_pct,
        }

    return _cache_set(
        "dashboard_summary",
        {
            "last_sync_at": last_sync_iso,
            "minutes_ago": minutes_ago,
            "overall_win_rate": win_rate,
            "settled_total": len(settled_preds),
            "active_matches_count": db.query(Match).filter(Match.status == "SCHEDULED").count(),
            "top_confidence": _mini(top_conf),
            "best_value": _mini(best_val),
            "sharpest_drop": _mini(sharpest_drop),
        },
    )


@router.get("/predictions")
def get_predictions(
    today_only: bool = Query(default=True),
    major_only: bool = Query(default=True),
    min_odd: float = Query(default=MIN_ODD_RULE, ge=MIN_ODD_RULE),
    min_confidence: float = Query(default=0.0, ge=0.0, le=100.0),
    market: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    limit: int = Query(default=60, ge=1, le=200),
    db: Session = Depends(get_db),
):
    norm_search = " ".join((search or "").strip().lower().split())[:64]
    cache_key = (
        f"predictions:{today_only}:{major_only}:{round(min_odd, 2)}:{round(min_confidence, 1)}:"
        f"{(market or '').strip().upper()}:{norm_search}:{limit}"
    )
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    kickoff_lock = datetime.now(timezone.utc) + timedelta(minutes=5)
    eff_conf = func.coalesce(Prediction.published_confidence, Prediction.confidence_score)
    eff_odd = func.coalesce(Prediction.published_odd, Prediction.iddaa_odd)
    q = (
        db.query(Prediction)
        .options(joinedload(Prediction.match).joinedload(Match.context))
        .join(Match, Prediction.match_id == Match.id)
        .filter(
            Match.status == "SCHEDULED",
            Match.start_time_utc > kickoff_lock,
            Prediction.status == "PENDING",
            eff_odd >= max(MIN_ODD_RULE, min_odd),
            eff_odd < MAX_HIGHLIGHT_ODD,
            eff_conf >= min_confidence,
        )
    )
    if min_confidence >= 60.0:
        q = q.filter(Prediction.is_top_pick.is_(True))
    if major_only:
        q = q.filter(Match.is_major_league.is_(True))
    if market and market != "ALL":
        q = q.filter(Prediction.market_key == market)

    preds = q.order_by(eff_conf.desc(), Prediction.is_top_pick.desc()).all()

    search_low = (search or "").strip().lower()
    seen_matches: set[int] = set()
    selected_preds: list[Prediction] = []
    now_utc = datetime.now(timezone.utc)

    for p in preds:
        m = p.match
        m_start = m.start_time_utc.replace(tzinfo=timezone.utc) if m.start_time_utc.tzinfo is None else m.start_time_utc
        if m_start <= now_utc:
            continue
        if today_only and not is_tr_same_day(m.start_time_utc):
            continue
        if search_low and (
            search_low not in m.home_team.lower()
            and search_low not in m.away_team.lower()
            and search_low not in m.league.lower()
        ):
            continue
        # One best pick per match on the main feed
        if m.id in seen_matches:
            continue
        seen_matches.add(m.id)
        selected_preds.append(p)
        if len(selected_preds) >= limit:
            break

    # Batch-load OddsCurrent to avoid N+1 queries
    match_ids = [p.match_id for p in selected_preds]
    odds_map: dict[tuple[int, str, str], OddsCurrent] = {}
    if match_ids:
        for o in db.query(OddsCurrent).filter(OddsCurrent.match_id.in_(match_ids)).all():
            odds_map[(o.match_id, o.market_key, o.selection_key)] = o

    items: list[dict] = []
    for p in selected_preds:
        m = p.match
        bd = json.loads(p.score_breakdown_json) if p.score_breakdown_json else {}
        ctx_data = _serialize_ctx(m.context)
        curr_odd_row = odds_map.get((m.id, p.market_key, p.selection_key))

        items.append({
            "prediction_id": p.id,
            "match_id": m.id,
            "iddaa_id": m.iddaa_id,
            "league": format_league_name_tr(m.league),
            "country": m.country,
            "is_major_league": m.is_major_league,
            "home_team": m.home_team,
            "away_team": m.away_team,
            "home_logo_url": m.home_logo_url,
            "away_logo_url": m.away_logo_url,
            "league_logo_url": m.league_logo_url,
            **_match_time_info(m.start_time_utc),
            "data_status": m.data_status,
            "market_key": p.market_key,
            "selection_key": p.selection_key,
            "iddaa_odd": p.published_odd if p.published_odd is not None else p.iddaa_odd,
            "current_odd": p.iddaa_odd,
            "opening_odd": curr_odd_row.opening_odd if curr_odd_row else p.iddaa_odd,
            "global_odd": p.global_odd,
            "confidence_score": p.published_confidence if p.published_confidence is not None else p.confidence_score,
            "published_odd": p.published_odd,
            "published_confidence": p.published_confidence,
            "value_edge_pct": p.value_edge_pct,
            "odds_drop_pct": p.odds_drop_pct,
            "breakdown": bd,
            "home_form": ctx_data["home_form"],
            "away_form": ctx_data["away_form"],
            "injuries_count": len(ctx_data["injuries"]["home"]) + len(ctx_data["injuries"]["away"]),
        })

    items.sort(key=lambda x: x["confidence_score"], reverse=True)
    return _cache_set(cache_key, {"count": len(items), "items": items})


@router.get("/matches/{match_id}")
def get_match_detail(
    match_id: int,
    market_key: Optional[str] = None,
    selection_key: Optional[str] = None,
    prediction_id: Optional[int] = None,
    db: Session = Depends(get_db),
):
    m = db.query(Match).filter(Match.id == match_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Match not found")

    odds_rows = db.query(OddsCurrent).filter(OddsCurrent.match_id == m.id).all()
    eff_conf = func.coalesce(Prediction.published_confidence, Prediction.confidence_score)
    preds = (
        db.query(Prediction)
        .filter(Prediction.match_id == m.id)
        .order_by(Prediction.is_top_pick.desc(), eff_conf.desc())
        .all()
    )
    top_pred = None
    if prediction_id is not None:
        top_pred = next((p for p in preds if p.id == prediction_id), None)
    if top_pred is None and market_key and selection_key:
        mk_u = market_key.strip().upper()
        sk_u = selection_key.strip().upper()
        top_pred = next(
            (p for p in preds if (p.market_key or "").upper() == mk_u and (p.selection_key or "").upper() == sk_u),
            None,
        )
    if top_pred is None and preds:
        top_pred = preds[0]

    other_preds = [
        {
            "prediction_id": p.id,
            "market_key": p.market_key,
            "selection_key": p.selection_key,
            "iddaa_odd": p.published_odd if p.published_odd is not None else p.iddaa_odd,
            "confidence_score": p.published_confidence if p.published_confidence is not None else p.confidence_score,
            "status": p.status,
        }
        for p in preds
        if top_pred is None or p.id != top_pred.id
    ]
    hist_rows = (
        db.query(OddsHistory)
        .filter(OddsHistory.match_id == m.id)
        .order_by(OddsHistory.recorded_at.asc())
        .all()
    )

    # Focus odds history on the requested pick/prediction (if provided) or the top prediction
    target_mkt = market_key or (top_pred.market_key if top_pred else "MS")
    target_sel = selection_key or (top_pred.selection_key if top_pred else "1")
    hist_by_time: dict[str, dict] = {}
    for h in hist_rows:
        if h.market_key != target_mkt or h.selection_key != target_sel:
            continue
        tr_rec = to_tr_datetime(h.recorded_at)
        t_key = tr_rec.strftime("%Y-%m-%d %H:%M")
        t_lbl = tr_rec.strftime("%H:%M")
        if t_key not in hist_by_time:
            hist_by_time[t_key] = {"time": t_lbl, "time_key": t_key}
        hist_by_time[t_key][h.selection_key] = h.iddaa_odd

    return {
        "match_id": m.id,
        "iddaa_id": m.iddaa_id,
        "league": format_league_name_tr(m.league),
        "country": m.country,
        "is_major_league": m.is_major_league,
        "home_team": m.home_team,
        "away_team": m.away_team,
        "home_logo_url": m.home_logo_url,
        "away_logo_url": m.away_logo_url,
        "league_logo_url": m.league_logo_url,
        "status": m.status,
        "home_score": m.home_score,
        "away_score": m.away_score,
        "data_status": m.data_status,
        **_match_time_info(m.start_time_utc),
        "context": _build_match_detail_ctx(db, m, top_pred),
        "top_prediction": {
            "prediction_id": top_pred.id,
            "market_key": top_pred.market_key,
            "selection_key": top_pred.selection_key,
            "iddaa_odd": top_pred.published_odd if top_pred.published_odd is not None else top_pred.iddaa_odd,
            "global_odd": top_pred.global_odd,
            "confidence_score": top_pred.published_confidence if top_pred.published_confidence is not None else top_pred.confidence_score,
            "value_edge_pct": top_pred.value_edge_pct,
            "odds_drop_pct": top_pred.odds_drop_pct,
            "status": top_pred.status,
            "published_odd": top_pred.published_odd,
            "published_confidence": top_pred.published_confidence,
            "closing_odd": top_pred.closing_odd,
            "clv_pct": top_pred.clv_pct,
            "breakdown": json.loads(top_pred.score_breakdown_json),
        }
        if top_pred
        else None,
        "other_predictions": other_preds,
        "odds": [
            {
                "market_key": o.market_key,
                "selection_key": o.selection_key,
                "iddaa_odd": o.iddaa_odd,
                "opening_odd": o.opening_odd,
                "global_avg_odd": o.global_avg_odd,
                "global_source": o.global_source,
            }
            for o in odds_rows
        ],
        "odds_history_market": target_mkt,
        "odds_history_selection": target_sel,
        "odds_history": list(hist_by_time.values()),
    }


@router.post("/matches/{match_id}/ai-summary")
def create_or_get_ai_summary(
    match_id: int,
    request: Request,
    force: bool = False,
    prediction_id: Optional[int] = None,
    x_cron_secret: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    _enforce_ip_rate_limit(request, "ai_summary_ip", max_calls=12, window_sec=60.0)
    _enforce_ip_rate_limit(request, f"ai_summary_match:{match_id}", max_calls=3, window_sec=60.0)
    m = db.query(Match).filter(Match.id == match_id).first()
    if not m:
        raise HTTPException(status_code=404, detail="Match not found")
    is_admin = is_valid_cron_secret(x_cron_secret)
    effective_force = bool(force and is_admin)
    effective_prediction_id = prediction_id if is_admin else None
    text, src = generate_match_summary(
        db,
        m,
        force_refresh=effective_force,
        prediction_id=effective_prediction_id,
    )
    return {"match_id": m.id, "ai_summary": text, "ai_source": src}


MANUAL_REFRESH_COOLDOWN_SEC = 180
MANUAL_REFRESH_KEY = "system:manual_refresh_at"


@router.post("/refresh")
def trigger_manual_refresh(
    background_tasks: BackgroundTasks,
    skip_odds_api: bool = False,
    x_cron_secret: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    verify_cron_secret(x_cron_secret)

    if is_sync_running(db):
        return {"status": "already_running"}

    now_utc = datetime.now(timezone.utc)
    refresh_row = db.query(ScraperCache).filter(ScraperCache.cache_key == MANUAL_REFRESH_KEY).first()
    if refresh_row and refresh_row.updated_at:
        last_dt = (
            refresh_row.updated_at.replace(tzinfo=timezone.utc)
            if refresh_row.updated_at.tzinfo is None
            else refresh_row.updated_at
        )
        elapsed_sec = (now_utc - last_dt).total_seconds()
        if elapsed_sec < MANUAL_REFRESH_COOLDOWN_SEC:
            retry_after = max(1, math.ceil(MANUAL_REFRESH_COOLDOWN_SEC - elapsed_sec))
            return JSONResponse(
                status_code=429,
                content={
                    "status": "cooldown",
                    "retry_after_sec": retry_after,
                    "detail": f"Refresh cooldown active. Retry after {retry_after}s",
                },
            )

    payload_json = json.dumps({"refreshed_at": now_utc.isoformat()})
    if refresh_row:
        refresh_row.payload_json = payload_json
        refresh_row.updated_at = now_utc
    else:
        db.add(ScraperCache(cache_key=MANUAL_REFRESH_KEY, payload_json=payload_json, updated_at=now_utc))
    db.commit()

    background_tasks.add_task(run_sync_pipeline, skip_odds_api=skip_odds_api)
    return {"status": "started", "retry_after_sec": MANUAL_REFRESH_COOLDOWN_SEC}


def _serialize_coupon(c: Coupon, now_utc: datetime) -> dict:
    items_out = []
    leg_probs: list[float] = []
    m_starts: list[datetime] = []
    for item in c.items:
        p = item.prediction
        m = p.match
        m_start = m.start_time_utc.replace(tzinfo=timezone.utc) if m.start_time_utc.tzinfo is None else m.start_time_utc
        m_starts.append(m_start)
        tr_dt = to_tr_datetime(m.start_time_utc)
        leg_prob = extract_leg_probability(p)
        leg_probs.append(leg_prob)
        if p.status in ("WON", "LOST", "VOID"):
            leg_res = p.status
        elif m.status == "LIVE" or (m.status == "SCHEDULED" and m_start <= now_utc):
            leg_res = "LIVE"
        else:
            leg_res = "PENDING"
        items_out.append({
            "prediction_id": p.id,
            "match_id": p.match_id,
            "league": format_league_name_tr(m.league),
            "home_team": m.home_team,
            "away_team": m.away_team,
            "home_logo_url": m.home_logo_url,
            "away_logo_url": m.away_logo_url,
            "league_logo_url": m.league_logo_url,
            "start_date_tr": tr_dt.strftime("%d.%m"),
            "start_time_tr": tr_dt.strftime("%H:%M"),
            "market_key": p.market_key,
            "selection_key": p.selection_key,
            "iddaa_odd": item.odd_at_pick if item.odd_at_pick is not None else p.iddaa_odd,
            "confidence_score": p.published_confidence if p.published_confidence is not None else p.confidence_score,
            "leg_probability": round(leg_prob * 100.0, 1),
            "status": p.status,
            "match_status": m.status,
            "home_score": m.home_score,
            "away_score": m.away_score,
            "leg_result": leg_res,
        })
    combined_probability = round(math.prod(leg_probs) * 100.0, 1) if leg_probs else None
    if c.status in ("WON", "LOST"):
        settlement_label = "Sonuçlandı"
    elif m_starts:
        last_start = max(m_starts)
        if last_start <= now_utc + timedelta(hours=24):
            settlement_label = "24 saat içinde sonuçlanır"
        else:
            settlement_label = f"Son maç {to_tr_datetime(last_start).strftime('%d.%m %H:%M')}"
    else:
        settlement_label = None
    return {
        "id": c.id,
        "coupon_date": c.coupon_date,
        "tier": c.tier,
        "total_odd": c.total_odd,
        "avg_confidence": c.avg_confidence,
        "combined_probability": combined_probability,
        "settlement_label": settlement_label,
        "status": c.status,
        "is_locked": bool(c.is_locked),
        "items": items_out,
    }


def _query_coupon_history(db: Session, days: int = 14) -> list[dict]:
    cutoff_date = (tr_now() - timedelta(days=days)).strftime("%Y-%m-%d")
    hist = (
        db.query(Coupon)
        .options(joinedload(Coupon.items).joinedload(CouponItem.prediction).joinedload(Prediction.match))
        .filter(Coupon.status.in_(["WON", "LOST"]), Coupon.coupon_date >= cutoff_date)
        .order_by(Coupon.coupon_date.desc(), Coupon.id.desc())
        .all()
    )
    now_utc = datetime.now(timezone.utc)
    return [_serialize_coupon(c, now_utc) for c in hist]


@router.get("/coupons")
def get_coupons(
    include_history: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    global _LAST_COUPON_LIVE_REFRESH
    now_mono = time.monotonic()
    if now_mono - _LAST_COUPON_LIVE_REFRESH >= 90.0:
        if _COUPON_REFRESH_LOCK.acquire(blocking=False):
            try:
                _LAST_COUPON_LIVE_REFRESH = now_mono
                from services.settlement import refresh_live_coupon_matches
                if refresh_live_coupon_matches(db) > 0:
                    clear_api_cache()
            except Exception:
                pass
            finally:
                _COUPON_REFRESH_LOCK.release()

    cache_key = f"coupons:{include_history}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    today_str = tr_today_str()
    now_utc = datetime.now(timezone.utc)
    coupons: list[Coupon] = []

    for tier in ("BANKO", "DENGELI", "SURPRIZ"):
        # 1. Active PENDING locked/started coupon (survives midnight until all legs finish)
        active_pending = (
            db.query(Coupon)
            .options(joinedload(Coupon.items).joinedload(CouponItem.prediction).joinedload(Prediction.match))
            .filter(
                Coupon.tier == tier,
                Coupon.status == "PENDING",
                or_(Coupon.coupon_date == today_str, Coupon.is_locked.is_(True)),
            )
            .order_by(Coupon.coupon_date.desc(), Coupon.id.desc())
            .first()
        )
        if active_pending:
            coupons.append(active_pending)
            continue

        # 2. Otherwise today's coupon (e.g. already settled today)
        today_coupon = (
            db.query(Coupon)
            .options(joinedload(Coupon.items).joinedload(CouponItem.prediction).joinedload(Prediction.match))
            .filter(Coupon.tier == tier, Coupon.coupon_date == today_str)
            .order_by(Coupon.id.desc())
            .first()
        )
        if today_coupon:
            coupons.append(today_coupon)

    if not coupons:
        coupons = (
            db.query(Coupon)
            .options(joinedload(Coupon.items).joinedload(CouponItem.prediction).joinedload(Prediction.match))
            .order_by(Coupon.coupon_date.desc(), Coupon.id.asc())
            .limit(3)
            .all()
        )

    out = [_serialize_coupon(c, now_utc) for c in coupons]
    payload: dict[str, Any] = {"coupons": out}
    if include_history:
        payload["history"] = _query_coupon_history(db, days=14)
    return _cache_set(cache_key, payload)


@router.get("/coupons/history")
def get_coupons_history(db: Session = Depends(get_db)):
    cached = _cache_get("coupons_history")
    if cached is not None:
        return cached
    return _cache_set("coupons_history", {"coupons": _query_coupon_history(db, days=14)})


def _archive_market_group(market_key: str) -> str:
    mk = (market_key or "").upper()
    if mk in ("AU_15", "AU_25", "AU_35") or mk.startswith("AU_"):
        return "Gol Alt/Üst"
    if mk == "MS":
        return "MS"
    if mk == "CS":
        return "ÇŞ"
    if mk == "KG":
        return "KG"
    return mk or "Diğer"


def _matches_archive_market_filter(market_key: str, market_filter: str) -> bool:
    mf = (market_filter or "all").strip().lower()
    if not mf or mf == "all":
        return True
    mk = (market_key or "").upper()
    grp = _archive_market_group(mk).lower()
    if mf == "ms":
        return mk == "MS"
    if mf in ("ou", "au", "gol alt/üst", "gol alt/ust"):
        return mk.startswith("AU_")
    if mf in ("btts", "kg"):
        return mk == "KG"
    if mf in ("dc", "cs", "çş"):
        return mk == "CS"
    return grp == mf


def _compute_archive_counts(settled: list[Prediction]) -> dict[str, Any]:
    won_cnt = sum(1 for p in settled if p.status == "WON")
    total_cnt = len(settled)
    mkt_counts: dict[str, int] = defaultdict(int)
    for p in settled:
        mkt_counts[_archive_market_group(p.market_key)] += 1
    markets = [
        {"key": k, "label": k, "count": cnt}
        for k, cnt in sorted(mkt_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return {
        "all": total_cnt,
        "won": won_cnt,
        "lost": total_cnt - won_cnt,
        "markets": [{"key": "ALL", "label": "Tümü", "count": total_cnt}, *markets],
    }


def _serialize_archive_item(p: Prediction) -> dict[str, Any]:
    start_dt = p.match.start_time_utc if p.match else None
    return {
        "prediction_id": p.id,
        "match_id": p.match_id,
        "league": format_league_name_tr(p.match.league),
        "home_team": p.match.home_team,
        "away_team": p.match.away_team,
        "home_score": p.match.home_score,
        "away_score": p.match.away_score,
        "market_key": p.market_key,
        "selection_key": p.selection_key,
        "iddaa_odd": p.published_odd if p.published_odd is not None else p.iddaa_odd,
        "confidence_score": p.published_confidence if p.published_confidence is not None else p.confidence_score,
        "status": p.status,
        "start_date_tr": to_tr_datetime(start_dt).strftime("%d.%m") if start_dt else None,
        "start_time_utc": to_utc_iso(start_dt),
        "settled_at": to_utc_iso(p.settled_at),
    }


def _select_strongest_market(by_market: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    valid = [r for r in by_market if r.get("decided", 0) > 0]
    if not valid:
        return None
    qualified = [r for r in valid if r.get("decided", 0) >= 5]
    if qualified:
        best = max(
            qualified,
            key=lambda r: (
                float(r["win_rate"]) if r.get("win_rate") is not None else (r["won"] / r["decided"]) * 100.0,
                r["decided"],
                r["won"],
            ),
        )
        rate = best["win_rate"] if best.get("win_rate") is not None else round((best["won"] / best["decided"]) * 100.0, 1)
    else:
        best = max(valid, key=lambda r: (r["decided"], r["won"]))
        rate = round((best["won"] / best["decided"]) * 100.0, 1)
    return {
        "label": best["label"],
        "win_rate": round(float(rate)),
        "won": best["won"],
        "total": best["decided"],
    }


@router.get("/performance")
def get_performance(db: Session = Depends(get_db)):
    cached = _cache_get("performance")
    if cached is not None:
        return cached

    settled = _get_official_settled_predictions(db, include_void=False, order_asc=False)
    won = sum(1 for p in settled if p.status == "WON")
    total = len(settled)
    win_rate = round((won / total) * 100.0, 1) if total else None

    # Daily trend grouped by YYYY-MM-DD (Europe/Istanbul) so Dec -> Jan never collides or sorts backward
    by_day: dict[str, dict[str, Any]] = {}
    for p in settled:
        dt_ref = (p.match.start_time_utc if p.match and p.match.start_time_utc else None) or p.settled_at
        if dt_ref:
            tr_dt = to_tr_datetime(dt_ref)
            d_key = tr_dt.strftime("%Y-%m-%d")
            d_lbl = tr_dt.strftime("%d.%m")
            bucket = by_day.setdefault(d_key, {"label": d_lbl, "won": 0, "total": 0})
            bucket["total"] += 1
            if p.status == "WON":
                bucket["won"] += 1

    trend = [
        {
            "date_key": d_key,
            "date": vals["label"],
            "label": vals["label"],
            "win_rate": round((vals["won"] / vals["total"]) * 100.0, 1),
            "won": vals["won"],
            "total": vals["total"],
        }
        for d_key, vals in sorted(by_day.items(), key=lambda kv: kv[0])
    ]

    # Coupon tier stats
    tier_stats = {}
    for tier in ("BANKO", "DENGELI", "SURPRIZ"):
        cs = db.query(Coupon).filter(Coupon.tier == tier, Coupon.status.in_(["WON", "LOST"])).all()
        c_won = sum(1 for x in cs if x.status == "WON")
        tier_stats[tier] = {
            "total": len(cs),
            "won": c_won,
            "win_rate": round((c_won / len(cs)) * 100.0, 1) if cs else None,
        }

    # CLV, Brier Score, Confidence Tiers (60-67, 68-74, 75+), and Calibration Bands
    clv_vals: list[float] = []
    won_odds: list[float] = []
    for p in settled:
        if p.published_odd is not None and p.closing_odd and p.closing_odd > 1.0:
            clv_vals.append(round(((p.published_odd / p.closing_odd) - 1.0) * 100.0, 2))
        elif p.clv_pct is not None:
            clv_vals.append(p.clv_pct)
        if p.status == "WON":
            eff_odd = float(p.published_odd if p.published_odd is not None else p.iddaa_odd)
            if eff_odd > 0:
                won_odds.append(eff_odd)
    avg_clv_pct = round(sum(clv_vals) / len(clv_vals), 2) if clv_vals else None
    avg_winning_odd = round(sum(won_odds) / len(won_odds), 2) if won_odds else None

    brier_terms = []
    bands = {
        "60-69": {"min": 60, "max": 69, "won": 0, "total": 0},
        "70-79": {"min": 70, "max": 79, "won": 0, "total": 0},
        "80+": {"min": 80, "max": 100, "won": 0, "total": 0},
    }
    tier_band_defs = [
        {"key": "DENGELI", "label": "DENGELİ", "range_label": "60–67", "min": 60.0, "max": 68.0, "won": 0, "total": 0},
        {"key": "GUCLU", "label": "GÜÇLÜ", "range_label": "68–74", "min": 68.0, "max": 75.0, "won": 0, "total": 0},
        {"key": "ELIT", "label": "ELİT", "range_label": "75+", "min": 75.0, "max": 1000.0, "won": 0, "total": 0},
    ]
    for p in settled:
        outcome = 1.0 if p.status == "WON" else 0.0
        if p.published_prob is not None:
            brier_terms.append((float(p.published_prob) - outcome) ** 2)
        else:
            bd = json.loads(p.score_breakdown_json) if p.score_breakdown_json else {}
            prob_pct = bd.get("blended_prob_pct") or bd.get("true_prob_pct")
            if prob_pct is not None:
                prob = float(prob_pct) / 100.0
                brier_terms.append((prob - outcome) ** 2)

        eff_conf_f = float(p.published_confidence if p.published_confidence is not None else p.confidence_score)
        rounded_conf = int(round(eff_conf_f))
        for b_cfg in bands.values():
            if b_cfg["min"] <= rounded_conf <= b_cfg["max"]:
                b_cfg["total"] += 1
                if p.status == "WON":
                    b_cfg["won"] += 1

        for tb in tier_band_defs:
            if tb["min"] <= eff_conf_f < tb["max"]:
                tb["total"] += 1
                if p.status == "WON":
                    tb["won"] += 1
                break

    brier_score = round(sum(brier_terms) / len(brier_terms), 4) if brier_terms else None
    calibration_bands = [
        {
            "band": b_name,
            "total": b_cfg["total"],
            "won": b_cfg["won"],
            "win_rate": round((b_cfg["won"] / b_cfg["total"]) * 100.0, 1) if b_cfg["total"] else None,
        }
        for b_name, b_cfg in bands.items()
    ]
    confidence_tiers = [
        {
            "key": tb["key"],
            "label": tb["label"],
            "range_label": tb["range_label"],
            "total": tb["total"],
            "won": tb["won"],
            "win_rate": round((tb["won"] / tb["total"]) * 100.0) if tb["total"] else None,
        }
        for tb in tier_band_defs
    ]

    # Deterministic win streaks over full history (Match.start_time_utc ASC, Prediction.id ASC)
    longest_win_streak = 0
    current_win_streak = 0
    for p in reversed(settled):
        if p.status == "WON":
            current_win_streak += 1
            if current_win_streak > longest_win_streak:
                longest_win_streak = current_win_streak
        else:
            current_win_streak = 0

    archive = [_serialize_archive_item(p) for p in settled[:50]]
    archive_counts = _compute_archive_counts(settled)

    breakdown = _compute_performance_breakdown(db)
    strongest_market = _select_strongest_market(breakdown.get("by_market", []))
    virtual_bankroll = _compute_virtual_bankroll(db)

    return _cache_set(
        "performance",
        {
            "overall_win_rate": win_rate,
            "won_count": won,
            "lost_count": total - won,
            "total_settled": total,
            "avg_clv_pct": avg_clv_pct,
            "avg_winning_odd": avg_winning_odd,
            "longest_win_streak": longest_win_streak,
            "current_win_streak": current_win_streak,
            "strongest_market": strongest_market,
            "confidence_tiers": confidence_tiers,
            "archive_counts": archive_counts,
            "brier_score": brier_score,
            "calibration_bands": calibration_bands,
            "trend": trend,
            "coupon_tiers": tier_stats,
            "archive": archive,
            "breakdown": breakdown,
            "virtual_bankroll": virtual_bankroll,
        },
    )


@router.get("/performance/archive")
def get_performance_archive(
    status: str = Query(default="all"),
    market: str = Query(default="all"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    settled = _get_official_settled_predictions(db, include_void=False, order_asc=False)
    counts = _compute_archive_counts(settled)

    st_norm = (status or "all").strip().upper()
    filtered = [
        p
        for p in settled
        if (st_norm == "ALL" or p.status == st_norm)
        and _matches_archive_market_filter(p.market_key, market)
    ]
    total_filtered = len(filtered)
    page_rows = filtered[offset : offset + limit]
    items = [_serialize_archive_item(p) for p in page_rows]
    return {
        "items": items,
        "total": total_filtered,
        "limit": limit,
        "offset": offset,
        "has_more": (offset + len(items)) < total_filtered,
        "counts": counts,
    }


def _compute_virtual_bankroll(db: Session) -> dict[str, Any]:
    ordered = _get_official_settled_predictions(db, include_void=True, order_asc=True)

    decided_rows = [p for p in ordered if p.status in {"WON", "LOST"}]
    decided_count = len(decided_rows)
    unit_stake = 100
    min_sample = 15

    if decided_count < min_sample:
        return {
            "unit_stake": unit_stake,
            "min_sample": min_sample,
            "decided_count": decided_count,
            "ready": False,
            "net_profit": None,
            "roi_pct": None,
            "peak_profit": None,
            "max_drawdown": None,
            "series": [],
        }

    cumulative = 0.0
    peak = 0.0
    max_dd = 0.0
    series_by_day: dict[str, dict[str, Any]] = {}
    for p in ordered:
        if p.status == "VOID":
            delta = 0.0
        elif p.status == "WON":
            odd = float(p.published_odd if p.published_odd is not None else p.iddaa_odd)
            delta = unit_stake * max(0.0, odd - 1.0)
        else:
            delta = -float(unit_stake)
        cumulative += delta
        if cumulative > peak:
            peak = cumulative
        dd = peak - cumulative
        if dd > max_dd:
            max_dd = dd
        dt_ref = (p.match.start_time_utc if p.match and p.match.start_time_utc else None) or p.settled_at
        if dt_ref:
            tr_dt = to_tr_datetime(dt_ref)
            day_key = tr_dt.strftime("%Y-%m-%d")
            day_lbl = tr_dt.strftime("%d.%m")
            series_by_day[day_key] = {"label": day_lbl, "cumulative_profit": round(cumulative, 2)}

    total_staked = decided_count * unit_stake
    roi_pct = round((cumulative / total_staked) * 100.0, 1) if total_staked > 0 else 0.0
    return {
        "unit_stake": unit_stake,
        "min_sample": min_sample,
        "decided_count": decided_count,
        "ready": True,
        "net_profit": round(cumulative, 2),
        "roi_pct": roi_pct,
        "peak_profit": round(peak, 2),
        "max_drawdown": round(max_dd, 2),
        "series": [
            {"date_key": d_key, "date": val["label"], "label": val["label"], "cumulative_profit": val["cumulative_profit"]}
            for d_key, val in sorted(series_by_day.items(), key=lambda kv: kv[0])
        ],
    }


def _market_group_label(market_key: str) -> str:
    mk = (market_key or "").upper()
    if mk == "MS":
        return "MS"
    if mk == "CS":
        return "Çifte Şans"
    if mk.startswith("AU_"):
        return "Gol Alt/Üst"
    if mk == "KG":
        return "KG"
    return mk or "Diğer"


def _format_pick_short(market_key: str, selection_key: str) -> str:
    return format_pick_tr(market_key, selection_key)


def _compute_performance_breakdown(db: Session) -> dict[str, list[dict[str, Any]]]:
    rows = _get_official_settled_predictions(db, include_void=True, order_asc=False)
    by_league: dict[str, dict[str, int]] = defaultdict(lambda: {"won": 0, "lost": 0, "void": 0})
    by_market: dict[str, dict[str, int]] = defaultdict(lambda: {"won": 0, "lost": 0, "void": 0})

    for p in rows:
        lg = format_league_name_tr(p.match.league)
        mg = _market_group_label(p.market_key)
        st = (p.status or "").upper()
        for bucket in (by_league[lg], by_market[mg]):
            if st == "WON":
                bucket["won"] += 1
            elif st == "LOST":
                bucket["lost"] += 1
            elif st == "VOID":
                bucket["void"] += 1

    def _serialize(groups: dict[str, dict[str, int]]) -> list[dict[str, Any]]:
        out = []
        for label, counts in groups.items():
            decided = counts["won"] + counts["lost"]
            low_sample = decided < 5
            win_rate = round((counts["won"] / decided) * 100.0, 1) if not low_sample else None
            out.append({
                "label": label,
                "won": counts["won"],
                "lost": counts["lost"],
                "void": counts["void"],
                "decided": decided,
                "low_sample": low_sample,
                "win_rate": win_rate,
            })
        out.sort(key=lambda r: (r["decided"], r["won"]), reverse=True)
        return out

    return {
        "by_league": _serialize(by_league),
        "by_market": _serialize(by_market),
    }


@router.get("/performance/breakdown")
def get_performance_breakdown(db: Session = Depends(get_db)):
    cached = _cache_get("performance_breakdown")
    if cached is not None:
        return cached
    return _cache_set("performance_breakdown", _compute_performance_breakdown(db))


@router.get("/predictions/status")
def get_predictions_batch_status(
    ids: str = Query(default="", description="Comma-separated prediction IDs (max 30)"),
    db: Session = Depends(get_db),
):
    parsed_ids: list[int] = []
    seen: set[int] = set()
    for part in (ids or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            pid = int(part)
        except ValueError:
            continue
        if pid > 0 and pid not in seen:
            seen.add(pid)
            parsed_ids.append(pid)
        if len(parsed_ids) >= 30:
            break

    if not parsed_ids:
        return {"items": []}

    preds = (
        db.query(Prediction)
        .options(joinedload(Prediction.match))
        .filter(Prediction.id.in_(parsed_ids))
        .all()
    )
    by_id = {p.id: p for p in preds}
    items = []
    for pid in parsed_ids:
        p = by_id.get(pid)
        if not p or not p.match:
            continue
        m = p.match
        items.append({
            "id": p.id,
            "prediction_id": p.id,
            "match_id": p.match_id,
            "home_team": m.home_team,
            "away_team": m.away_team,
            "league": format_league_name_tr(m.league),
            "kickoff": m.start_time_utc.isoformat() if m.start_time_utc else None,
            "start_time_utc": m.start_time_utc.isoformat() if m.start_time_utc else None,
            "pick": _format_pick_short(p.market_key, p.selection_key),
            "market_key": p.market_key,
            "selection_key": p.selection_key,
            "odd": p.published_odd if p.published_odd is not None else p.iddaa_odd,
            "status": p.status,
            "home_score": m.home_score,
            "away_score": m.away_score,
        })
    return {"items": items}


@router.get("/notifications/recent")
def get_recent_notifications(db: Session = Depends(get_db)):
    rows = (
        db.query(NotificationLog)
        .order_by(NotificationLog.sent_at.desc(), NotificationLog.id.desc())
        .limit(20)
        .all()
    )
    return {
        "items": [
            {
                "id": r.id,
                "title": r.title,
                "body": r.body,
                "category": getattr(r, "category", "info") or "info",
                "url": getattr(r, "url", "/") or "/",
                "sent_at": r.sent_at.isoformat() if r.sent_at else None,
            }
            for r in rows
        ]
    }


@router.get("/announcements/active")
def get_active_announcements(db: Session = Depends(get_db)):
    now_utc = datetime.now(timezone.utc)
    rows = (
        db.query(SiteAnnouncement)
        .filter(
            SiteAnnouncement.is_active.is_(True),
            or_(SiteAnnouncement.expires_at.is_(None), SiteAnnouncement.expires_at > now_utc),
        )
        .order_by(SiteAnnouncement.created_at.desc(), SiteAnnouncement.id.desc())
        .all()
    )
    return [
        {
            "id": a.id,
            "text": a.text,
            "link_url": a.link_url,
            "is_active": a.is_active,
            "expires_at": a.expires_at.isoformat() if a.expires_at else None,
            "created_at": a.created_at.isoformat() if a.created_at else None,
        }
        for a in rows
    ]


def _client_hash(request: Request, prediction_id: int) -> str:
    client_ip = _extract_client_ip(request)
    ua = (request.headers.get("user-agent") or "")[:60]
    salt = settings.cron_secret or "fikstra-pulse-salt"
    raw = f"{client_ip}|{ua}|{prediction_id}|{salt}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _build_pulse_payload(db: Session, prediction_id: int, voter_hash: Optional[str] = None) -> dict[str, Any]:
    votes = (
        db.query(MatchPulseVote)
        .filter(MatchPulseVote.prediction_id == prediction_id)
        .all()
    )
    total_votes = len(votes)
    agree_count = sum(1 for v in votes if v.choice == "agree")
    risky_count = sum(1 for v in votes if v.choice == "risky")
    user_vote = None
    if voter_hash:
        for v in votes:
            if v.voter_hash == voter_hash:
                user_vote = v.choice
                break

    revealed = total_votes >= 5
    agree_pct = round((agree_count / total_votes) * 100.0, 1) if revealed and total_votes > 0 else None
    risky_pct = round(100.0 - agree_pct, 1) if agree_pct is not None else None

    slip_adds = (
        db.query(MatchSlipAdd.id)
        .filter(MatchSlipAdd.prediction_id == prediction_id)
        .count()
    )

    return {
        "prediction_id": prediction_id,
        "total_votes": total_votes,
        "min_votes_to_reveal": 5,
        "revealed": revealed,
        "agree_pct": agree_pct,
        "risky_pct": risky_pct,
        "user_vote": user_vote,
        "slip_adds": slip_adds,
        "is_community_favorite": slip_adds >= 5,
    }


class PulseVoteIn(BaseModel):
    choice: str


@router.get("/predictions/community-favorites")
def get_community_favorites(db: Session = Depends(get_db)):
    now_utc = datetime.now(timezone.utc)
    rows = (
        db.query(MatchSlipAdd.prediction_id, func.count(MatchSlipAdd.id).label("cnt"))
        .join(Prediction, MatchSlipAdd.prediction_id == Prediction.id)
        .join(Match, Prediction.match_id == Match.id)
        .filter(
            Match.status == "SCHEDULED",
            Match.start_time_utc > now_utc,
            Prediction.status == "PENDING",
        )
        .group_by(MatchSlipAdd.prediction_id)
        .having(func.count(MatchSlipAdd.id) >= 5)
        .order_by(func.count(MatchSlipAdd.id).desc())
        .limit(3)
        .all()
    )
    return {"prediction_ids": [int(r[0]) for r in rows]}


@router.get("/predictions/{prediction_id}/pulse")
def get_prediction_pulse(prediction_id: int, request: Request, db: Session = Depends(get_db)):
    pred = db.query(Prediction.id).filter(Prediction.id == prediction_id).first()
    if not pred:
        raise HTTPException(status_code=404, detail="Prediction not found")
    v_hash = _client_hash(request, prediction_id)
    return _build_pulse_payload(db, prediction_id, voter_hash=v_hash)


@router.post("/predictions/{prediction_id}/pulse/vote")
def vote_prediction_pulse(
    prediction_id: int,
    payload: PulseVoteIn,
    request: Request,
    db: Session = Depends(get_db),
):
    _enforce_ip_rate_limit(request, "pulse_vote", max_calls=30, window_sec=60.0)
    choice = (payload.choice or "").strip().lower()
    if choice not in {"agree", "risky"}:
        raise HTTPException(status_code=400, detail="choice must be 'agree' or 'risky'")
    pred = db.query(Prediction.id).filter(Prediction.id == prediction_id).first()
    if not pred:
        raise HTTPException(status_code=404, detail="Prediction not found")

    v_hash = _client_hash(request, prediction_id)
    existing = (
        db.query(MatchPulseVote)
        .filter(
            MatchPulseVote.prediction_id == prediction_id,
            MatchPulseVote.voter_hash == v_hash,
        )
        .first()
    )
    if existing:
        existing.choice = choice
    else:
        db.add(MatchPulseVote(prediction_id=prediction_id, voter_hash=v_hash, choice=choice))
    db.commit()
    return _build_pulse_payload(db, prediction_id, voter_hash=v_hash)


@router.post("/predictions/{prediction_id}/pulse/slip-add")
def record_prediction_slip_add(
    prediction_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    _enforce_ip_rate_limit(request, "pulse_slip_add", max_calls=30, window_sec=60.0)
    pred = db.query(Prediction.id).filter(Prediction.id == prediction_id).first()
    if not pred:
        raise HTTPException(status_code=404, detail="Prediction not found")
    c_hash = _client_hash(request, prediction_id)
    existing = (
        db.query(MatchSlipAdd.id)
        .filter(
            MatchSlipAdd.prediction_id == prediction_id,
            MatchSlipAdd.client_hash == c_hash,
        )
        .first()
    )
    if not existing:
        db.add(MatchSlipAdd(prediction_id=prediction_id, client_hash=c_hash))
        db.commit()
    return {"ok": True}


@router.get("/sportoto/current")
def get_sportoto_current(db: Session = Depends(get_db)):
    week = (
        db.query(SportotoWeek)
        .options(joinedload(SportotoWeek.matches))
        .filter(SportotoWeek.status.in_(["PUBLISHED", "SETTLED"]))
        .order_by(SportotoWeek.published_at.desc(), SportotoWeek.id.desc())
        .first()
    )
    if not week:
        return {"active": False, "week": None}
    return {"active": True, "week": serialize_sportoto_week(week, include_plans=True)}


@router.get("/sportoto/history")
def get_sportoto_history(db: Session = Depends(get_db)):
    weeks = (
        db.query(SportotoWeek)
        .options(joinedload(SportotoWeek.matches))
        .filter(SportotoWeek.status == "SETTLED")
        .order_by(SportotoWeek.published_at.desc(), SportotoWeek.id.desc())
        .limit(10)
        .all()
    )
    items = []
    for w in weeks:
        ser = serialize_sportoto_week(w, include_plans=True)
        plans = ser.get("plans") or {}
        plans_summary = {}
        settled_count = 0
        for b, pl in plans.items():
            settled_count = pl.get("settled_count", 0)
            plans_summary[b] = {
                "used_columns": pl.get("used_columns"),
                "expected_hits": pl.get("expected_hits"),
                "hits": pl.get("hits"),
                "settled_count": settled_count,
            }
        items.append(
            {
                "id": ser["id"],
                "title": ser["title"],
                "status": ser["status"],
                "published_at": ser["published_at"],
                "settled_count": settled_count,
                "plans_summary": plans_summary,
            }
        )
    return {"items": items}


class SportotoOptimizeIn(BaseModel):
    week_id: int
    budget: int = 32
    mode: str = "hit15"
    locks: dict[int, str] = {}


@router.post("/sportoto/optimize")
def post_sportoto_optimize(payload: SportotoOptimizeIn, db: Session = Depends(get_db)):
    week = (
        db.query(SportotoWeek)
        .options(joinedload(SportotoWeek.matches))
        .filter(SportotoWeek.id == payload.week_id, SportotoWeek.status.in_(["PUBLISHED", "SETTLED"]))
        .first()
    )
    if not week:
        raise HTTPException(status_code=404, detail="Yayınlanmış Fikstra Toto haftası bulunamadı")
    ser = serialize_sportoto_week(week, include_plans=False)
    if ser["missing_count"] > 0:
        raise HTTPException(status_code=400, detail="Hafta verileri eksik")
    try:
        return optimize_toto(
            ser["matches"],
            budget=int(payload.budget),
            mode=payload.mode,
            locks=payload.locks,
            column_price=float(ser.get("column_price") or 10.0),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/notifications/recent")
def get_recent_notifications(db: Session = Depends(get_db)):
    rows = (
        db.query(NotificationLog)
        .order_by(NotificationLog.sent_at.desc(), NotificationLog.id.desc())
        .limit(20)
        .all()
    )
    return {
        "items": [
            {
                "id": r.id,
                "title": r.title,
                "body": r.body,
                "category": getattr(r, "category", "info") or "info",
                "url": getattr(r, "url", "/") or "/",
                "sent_at": r.sent_at.isoformat() if r.sent_at else None,
            }
            for r in rows
        ]
    }
