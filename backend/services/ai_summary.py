import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Optional

import httpx
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Match, MatchContext, Prediction
from utils.cache import get_cached_json, set_cached_json

logger = logging.getLogger(__name__)

GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.5-flash",
]
_GEMINI_LOCK = threading.Lock()
_LAST_GEMINI_CALL_TS = 0.0
_GEMINI_COOLDOWN_UNTIL = 0.0
_GEMINI_COOLDOWN_SEC = 600.0  # 10-minute circuit breaker after 429/503
_MIN_INTERVAL_SEC = 4.2  # Free tier friendly (~14 RPM max)


def is_gemini_circuit_open() -> bool:
    """Return True when the Gemini 429/503 circuit breaker cooldown is currently active."""
    return time.monotonic() < _GEMINI_COOLDOWN_UNTIL

MARKET_LABELS = {
    "MS": "Maç Sonucu",
    "CS": "Çifte Şans",
    "AU_15": "1.5 Gol",
    "AU_25": "2.5 Gol",
    "AU_35": "3.5 Gol",
    "KG": "Karşılıklı Gol",
}


_FORM_TR_MAP = {"W": "G", "D": "B", "L": "M"}


def form_to_turkish(form_items: list[str] | tuple[str, ...] | None) -> str:
    if not form_items:
        return ""
    return "".join(_FORM_TR_MAP.get(str(ch).strip().upper(), str(ch).strip().upper()) for ch in form_items if str(ch).strip())


def sanitize_turkish_summary(text: str, injuries_json: Optional[str] = None) -> str:
    """Normalize English form letters (W/D/L -> G/B/M), remove duplicate 'rağmen', and fix injury contradictions."""
    cleaned = (text or "").strip()
    if not cleaned:
        return cleaned

    # Replace standalone 3-5 char W/D/L form codes like LDLLW, WLDWW, W/D/L
    def _repl_form(match: re.Match[str]) -> str:
        tok = match.group(0)
        return "".join(_FORM_TR_MAP.get(c, c) for c in tok)

    cleaned = re.sub(r"\b[WDL]{3,5}\b", _repl_form, cleaned)
    cleaned = re.sub(r"\b[WDL]/[WDL]/[WDL]\b", _repl_form, cleaned)

    # Fix duplicate "rağmen ... rağmen" in the same sentence
    cleaned = re.sub(r"\brağmen\b([^.!?]*?)\brağmen\b", r"rağmen\1karşın", cleaned, flags=re.IGNORECASE)

    # Fix contradiction when both teams actually have 0 recorded injuries
    if injuries_json:
        try:
            inj = json.loads(injuries_json) if isinstance(injuries_json, str) else injuries_json
            h_cnt = len(inj.get("home") or [])
            a_cnt = len(inj.get("away") or [])
            if h_cnt == 0 and a_cnt == 0:
                cleaned = re.sub(
                    r"(kadrosundaki\s+)?önemli\s+eksiklere\s+rağmen",
                    "tam kadro yapısıyla",
                    cleaned,
                    flags=re.IGNORECASE,
                )
                cleaned = re.sub(
                    r"sakat\s+ve\s+cezalı\s+eksiklere\s+rağmen",
                    "sağlam kadro yapısıyla",
                    cleaned,
                    flags=re.IGNORECASE,
                )
        except Exception:
            pass

    return cleaned


def _compute_exact_5m_goal_avg(
    db: Optional[Session],
    match_id: int,
    side: str,
) -> tuple[Optional[float], int]:
    """Return (avg_goals, sample_count) from recent_v4:<match_id> if available."""
    if db is None:
        return None, 0
    try:
        rm = get_cached_json(db, f"recent_v4:{match_id}", ttl_hours=24.0)
        if not isinstance(rm, dict):
            return None, 0
        rows = (rm.get(side) or [])[:5]
        if not rows:
            return None, 0
        total = 0
        cnt = 0
        for r in rows:
            gf = r.get("home_score") if r.get("is_home") else r.get("away_score")
            if gf is not None:
                total += int(gf)
                cnt += 1
        return (round(total / cnt, 2) if cnt > 0 else None), cnt
    except Exception:
        return None, 0


def _finalize_ai_summary(text: str) -> str:
    """Ensure Gemini summary never ends mid-sentence if output was truncated."""
    cleaned = (text or "").strip()
    if not cleaned:
        return cleaned
    if cleaned[-1] in ".!?…\"”":
        return cleaned
    last_end = max(cleaned.rfind("."), cleaned.rfind("!"), cleaned.rfind("?"))
    if last_end >= max(30, int(len(cleaned) * 0.4)):
        return cleaned[: last_end + 1].strip()
    return f"{cleaned}."


def _build_rule_based_summary_from_data(
    *,
    home_team: str,
    away_team: str,
    league: str,
    pick_market: Optional[str],
    pick_selection: Optional[str],
    pick_odd: Optional[float],
    pick_global_odd: Optional[float],
    pick_conf: Optional[float],
    pick_breakdown_json: Optional[str],
    pick_drop_pct: Optional[float],
    home_form: Optional[str],
    away_form: Optional[str],
    home_goals_avg: Optional[float],
    away_goals_avg: Optional[float],
    injuries_json: Optional[str],
    h5_avg: Optional[float],
    h5_cnt: int,
    a5_avg: Optional[float],
    a5_cnt: int,
) -> str:
    parts: list[str] = []

    if pick_market and pick_selection and pick_odd is not None and pick_conf is not None:
        m_lbl = MARKET_LABELS.get(pick_market, pick_market)
        base = (
            f"{home_team} - {away_team} mücadelesinde sistemin öne çıkardığı tercih "
            f"{m_lbl} {pick_selection} ({pick_odd:.2f} oran, "
            f"%{pick_conf:.0f} güven)."
        )
        if pick_global_odd:
            diff = ((pick_odd / pick_global_odd) - 1.0) * 100.0
            if diff >= 0:
                base += f" İddaa oranı global ortalamanın ({pick_global_odd:.2f}) %{diff:.1f} üzerinde değer sunuyor."
            else:
                base += f" Global piyasa ortalaması {pick_global_odd:.2f} seviyesinde."
        if pick_breakdown_json:
            try:
                bd = json.loads(pick_breakdown_json)
                prob_pct = bd.get("blended_prob_pct") or bd.get("true_prob_pct")
                if prob_pct is not None:
                    base += f" Model olasılığı %{float(prob_pct):.0f} olarak hesaplandı."
            except Exception:
                pass
        if pick_drop_pct is not None and pick_drop_pct >= 2.0:
            base += f" Açılış oranına göre %{pick_drop_pct:.1f} oran düşüşü dikkat çekiyor."
        parts.append(base)

    if home_form or away_form:
        h_raw = json.loads(home_form) if home_form else []
        a_raw = json.loads(away_form) if away_form else []
        hf = form_to_turkish(h_raw) if h_raw else "Veri yok"
        af = form_to_turkish(a_raw) if a_raw else "Veri yok"
        pts_map = {"W": 3, "G": 3, "D": 1, "B": 1, "L": 0, "M": 0}
        h_pts = sum(pts_map.get(str(x).upper(), 0) for x in h_raw) if h_raw else None
        a_pts = sum(pts_map.get(str(x).upper(), 0) for x in a_raw) if a_raw else None
        h_ppg = (h_pts / len(h_raw)) if (h_pts is not None and h_raw) else None
        a_ppg = (a_pts / len(a_raw)) if (a_pts is not None and a_raw) else None
        if h5_avg is not None and a5_avg is not None and h5_cnt > 0 and a5_cnt > 0:
            h_pts_str = f"{h_ppg:.2f} puan/maç, " if h_ppg is not None else ""
            a_pts_str = f"{a_ppg:.2f} puan/maç, " if a_ppg is not None else ""
            parts.append(
                f"Son {h5_cnt} maç formunda ev sahibi {hf} ({h_pts_str}{h5_avg:.2f} gol ort.), "
                f"deplasman ekibi {af} ({a_pts_str}{a5_avg:.2f} gol ort.) grafiğine sahip."
            )
        else:
            h_g = f"{home_goals_avg:.2f}" if home_goals_avg is not None else "-"
            a_g = f"{away_goals_avg:.2f}" if away_goals_avg is not None else "-"
            h_pts_str = f"{h_ppg:.2f} puan/maç, " if h_ppg is not None else ""
            a_pts_str = f"{a_ppg:.2f} puan/maç, " if a_ppg is not None else ""
            parts.append(
                f"Son 5 maç formunda ev sahibi {hf} ({h_pts_str}sezon genelinde {h_g} gol ort.), "
                f"deplasman ekibi {af} ({a_pts_str}sezon genelinde {a_g} gol ort.) grafiğine sahip."
            )

    if injuries_json:
        inj = json.loads(injuries_json)
        h_inj = inj.get("home") or []
        a_inj = inj.get("away") or []
        if h_inj or a_inj:
            h_names = ", ".join(x["player"] for x in h_inj[:2]) or "yok"
            a_names = ", ".join(x["player"] for x in a_inj[:2]) or "yok"
            parts.append(
                f"Kadroda eksik listesi: {home_team} ({len(h_inj)} eksik: {h_names}), "
                f"{away_team} ({len(a_inj)} eksik: {a_names})."
            )
        else:
            parts.append("Her iki ekipte de kayıtlı önemli sakat/cezalı eksiği bulunmuyor.")

    if not parts:
        parts.append(
            f"{league} kapsamındaki {home_team} - {away_team} maçı için güncel oran hareketleri takip ediliyor."
        )

    return sanitize_turkish_summary(" ".join(parts), injuries_json)


def _build_rule_based_summary(
    match: Match,
    top_pred: Optional[Prediction],
    ctx: Optional[MatchContext],
    db: Optional[Session] = None,
) -> str:
    h5_avg, h5_cnt = _compute_exact_5m_goal_avg(db, match.id, "home")
    a5_avg, a5_cnt = _compute_exact_5m_goal_avg(db, match.id, "away")
    return _build_rule_based_summary_from_data(
        home_team=match.home_team,
        away_team=match.away_team,
        league=match.league,
        pick_market=top_pred.market_key if top_pred else None,
        pick_selection=top_pred.selection_key if top_pred else None,
        pick_odd=top_pred.iddaa_odd if top_pred else None,
        pick_global_odd=top_pred.global_odd if top_pred else None,
        pick_conf=top_pred.confidence_score if top_pred else None,
        pick_breakdown_json=top_pred.score_breakdown_json if top_pred else None,
        pick_drop_pct=top_pred.odds_drop_pct if top_pred else None,
        home_form=ctx.home_form if ctx else None,
        away_form=ctx.away_form if ctx else None,
        home_goals_avg=ctx.home_goals_avg if ctx else None,
        away_goals_avg=ctx.away_goals_avg if ctx else None,
        injuries_json=ctx.injuries_json if ctx else None,
        h5_avg=h5_avg,
        h5_cnt=h5_cnt,
        a5_avg=a5_avg,
        a5_cnt=a5_cnt,
    )


def generate_match_summary(
    db: Session,
    match: Match,
    force_refresh: bool = False,
    prediction_id: Optional[int] = None,
) -> tuple[str, str]:
    """
    Return (summary_text, source) using DB cache first, then lightweight Gemini REST API,
    falling back seamlessly to rule-based Turkish summary if key is absent or quota hits.
    Releases the DB transaction/connection before performing external HTTP calls.
    """
    global _LAST_GEMINI_CALL_TS, _GEMINI_COOLDOWN_UNTIL

    # --- Phase 1: Short DB read into plain Python values ---
    match_id = int(match.id)
    home_team = str(match.home_team or "")
    away_team = str(match.away_team or "")
    league = str(match.league or "")

    ctx = db.query(MatchContext).filter(MatchContext.match_id == match_id).first()
    official_pred = (
        db.query(Prediction)
        .filter(Prediction.match_id == match_id, Prediction.status == "PENDING")
        .order_by(Prediction.is_top_pick.desc(), Prediction.confidence_score.desc())
        .first()
    )
    top_pred = None
    if prediction_id is not None:
        top_pred = (
            db.query(Prediction)
            .filter(Prediction.match_id == match_id, Prediction.id == prediction_id)
            .first()
        )
    if top_pred is None:
        top_pred = official_pred

    is_official_pick = (
        official_pred is None
        or top_pred is None
        or top_pred.id == official_pred.id
    )
    current_pick = f"{top_pred.market_key}:{top_pred.selection_key}" if top_pred else None
    injuries_json = ctx.injuries_json if ctx else None

    if ctx and ctx.ai_summary and not force_refresh and ctx.ai_summary_pick == current_pick:
        return sanitize_turkish_summary(ctx.ai_summary, injuries_json), ctx.ai_source or "cached"

    if not is_official_pick and not force_refresh and current_pick:
        per_pick_cached = get_cached_json(db, f"ai_summary:{match_id}:{current_pick}", ttl_hours=24.0)
        if isinstance(per_pick_cached, dict) and per_pick_cached.get("summary"):
            return (
                sanitize_turkish_summary(str(per_pick_cached["summary"]), injuries_json),
                str(per_pick_cached.get("source") or "cached"),
            )

    home_form = ctx.home_form if ctx else None
    away_form = ctx.away_form if ctx else None
    home_goals_avg = ctx.home_goals_avg if ctx else None
    away_goals_avg = ctx.away_goals_avg if ctx else None

    pick_market = top_pred.market_key if top_pred else None
    pick_selection = top_pred.selection_key if top_pred else None
    pick_odd = top_pred.iddaa_odd if top_pred else None
    pick_global_odd = top_pred.global_odd if top_pred else None
    pick_conf = top_pred.confidence_score if top_pred else None
    pick_breakdown_json = top_pred.score_breakdown_json if top_pred else None
    pick_drop_pct = top_pred.odds_drop_pct if top_pred else None

    h5_avg, h5_cnt = _compute_exact_5m_goal_avg(db, match_id, "home")
    a5_avg, a5_cnt = _compute_exact_5m_goal_avg(db, match_id, "away")

    # End active DB transaction & return pooled connection before sleeping or calling Gemini
    is_mem_sqlite = bool(
        db.bind is not None
        and db.bind.dialect.name == "sqlite"
        and ":memory:" in str(db.bind.url)
    )
    try:
        db.rollback()
        if not is_mem_sqlite:
            db.close()
    except Exception:
        pass

    # --- Phase 2: External HTTP call (no DB session/transaction held open) ---
    api_key = (settings.gemini_api_key or "").strip()
    gemini_failed = False
    generated_text: Optional[str] = None
    generated_source: Optional[str] = None

    if api_key:
        with _GEMINI_LOCK:
            now_mono = time.monotonic()
            if now_mono < _GEMINI_COOLDOWN_UNTIL:
                gemini_failed = True
            else:
                elapsed = now_mono - _LAST_GEMINI_CALL_TS
                if elapsed < _MIN_INTERVAL_SEC:
                    time.sleep(_MIN_INTERVAL_SEC - elapsed)

        if not gemini_failed:
            h_raw = json.loads(home_form) if home_form else []
            a_raw = json.loads(away_form) if away_form else []
            hf = form_to_turkish(h_raw) if h_raw else ""
            af = form_to_turkish(a_raw) if a_raw else ""
            pts_map = {"W": 3, "G": 3, "D": 1, "B": 1, "L": 0, "M": 0}
            h_pts = sum(pts_map.get(str(x).upper(), 0) for x in h_raw) if h_raw else None
            a_pts = sum(pts_map.get(str(x).upper(), 0) for x in a_raw) if a_raw else None
            h_ppg = (h_pts / len(h_raw)) if (h_pts is not None and h_raw) else None
            a_ppg = (a_pts / len(a_raw)) if (a_pts is not None and a_raw) else None
            inj = json.loads(injuries_json) if injuries_json else {}
            h_inj_list = [x["player"] for x in (inj.get("home") or [])[:4]]
            a_inj_list = [x["player"] for x in (inj.get("away") or [])[:4]]
            h_goal_lbl = f"Son {h5_cnt} maç gol ort: {h5_avg:.2f}" if h5_avg is not None else f"Sezon geneli gol ort: {home_goals_avg}"
            a_goal_lbl = f"Son {a5_cnt} maç gol ort: {a5_avg:.2f}" if a5_avg is not None else f"Sezon geneli gol ort: {away_goals_avg}"
            h_pts_lbl = f"{h_pts} puan ({h_ppg:.2f} puan/maç) | " if h_ppg is not None else ""
            a_pts_lbl = f"{a_pts} puan ({a_ppg:.2f} puan/maç) | " if a_ppg is not None else ""

            prompt = (
                "Sen uzman bir futbol veri analistisin. Yalnızca aşağıdaki GERÇEK verilere dayanarak "
                "3-4 cümlelik net, klişesiz, akıcı Türkçe maç analizi yaz. Veri uydurma.\n"
                "KURALLAR: Form harflerini SADECE Türkçe yaz (G=Galibiyet, B=Beraberlik, M=Mağlubiyet), asla W/D/L yazma. "
                "Puan ortalaması (G=3, B=1, M=0) ile atılan gol ortalaması farklı metriklerdir; asla gol ortalamasını 'puan ortalaması' olarak yazma. "
                "Eğer sezon geneli ortalama verildiyse 'son 5 maçta' deme, 'sezon genelinde' de. "
                "Eksikler boşsa 'kadro sağlam' de ve asla 'eksiklere rağmen' yazma. Aynı cümlede iki kez 'rağmen' kullanma.\n"
                f"Maç: {home_team} vs {away_team} ({league})\n"
                f"Öne Çıkan Seçim: {pick_market if pick_market else '-'} {pick_selection if pick_selection else '-'} "
                f"| İddaa Oranı: {pick_odd if pick_odd is not None else '-'} | Global Oran: {pick_global_odd if pick_global_odd is not None else '-'} "
                f"| Güven Skoru: {pick_conf if pick_conf is not None else '-'}/100\n"
                f"Ev Son 5 Form (G/B/M): {hf or 'Yok'} ({h_pts_lbl}{h_goal_lbl})\n"
                f"Dep Son 5 Form (G/B/M): {af or 'Yok'} ({a_pts_lbl}{a_goal_lbl})\n"
                f"Ev Eksikler: {h_inj_list or 'Yok (Kadro sağlam)'}\n"
                f"Dep Eksikler: {a_inj_list or 'Yok (Kadro sağlam)'}\n"
            )

            for model_name in GEMINI_MODELS:
                try:
                    with _GEMINI_LOCK:
                        _LAST_GEMINI_CALL_TS = time.monotonic()
                    endpoint = (
                        f"https://generativelanguage.googleapis.com/v1beta/models/"
                        f"{model_name}:generateContent"
                    )
                    resp = httpx.post(
                        endpoint,
                        headers={"x-goog-api-key": api_key},
                        json={
                            "contents": [{"parts": [{"text": prompt}]}],
                            "generationConfig": {"temperature": 0.4, "maxOutputTokens": 650},
                        },
                        timeout=11.0,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        raw_text = (
                            data.get("candidates", [{}])[0]
                            .get("content", {})
                            .get("parts", [{}])[0]
                            .get("text", "")
                            .strip()
                        )
                        text = sanitize_turkish_summary(_finalize_ai_summary(raw_text), injuries_json)
                        if text:
                            generated_text = text
                            generated_source = "gemini"
                            gemini_failed = False
                            break
                    elif resp.status_code in (429, 503):
                        with _GEMINI_LOCK:
                            _GEMINI_COOLDOWN_UNTIL = time.monotonic() + _GEMINI_COOLDOWN_SEC
                        logger.warning(
                            "[Fikstra AI] Gemini HTTP %s on %s; activating 10m circuit breaker",
                            resp.status_code,
                            model_name,
                        )
                        gemini_failed = True
                        break
                    else:
                        logger.warning(
                            "[Fikstra AI] Gemini HTTP %s on model %s: %s",
                            resp.status_code,
                            model_name,
                            resp.text[:200],
                        )
                    gemini_failed = True
                except Exception as exc:
                    logger.warning("[Fikstra AI] Gemini exception on model %s: %s", model_name, exc)
                    gemini_failed = True
                    continue

    if generated_text is None:
        fallback_text = _build_rule_based_summary_from_data(
            home_team=home_team,
            away_team=away_team,
            league=league,
            pick_market=pick_market,
            pick_selection=pick_selection,
            pick_odd=pick_odd,
            pick_global_odd=pick_global_odd,
            pick_conf=pick_conf,
            pick_breakdown_json=pick_breakdown_json,
            pick_drop_pct=pick_drop_pct,
            home_form=home_form,
            away_form=away_form,
            home_goals_avg=home_goals_avg,
            away_goals_avg=away_goals_avg,
            injuries_json=injuries_json,
            h5_avg=h5_avg,
            h5_cnt=h5_cnt,
            a5_avg=a5_avg,
            a5_cnt=a5_cnt,
        )
        if gemini_failed:
            # Never cache transient 429 / 503 / timeout failures in DB; retry on next open
            return fallback_text, "transient_error"
        generated_text = fallback_text
        generated_source = "rule_based"

    # --- Phase 3: Short DB write ---
    if is_official_pick:
        ctx_w = db.query(MatchContext).filter(MatchContext.match_id == match_id).first()
        if not ctx_w:
            ctx_w = MatchContext(match_id=match_id)
            db.add(ctx_w)
        ctx_w.ai_summary = generated_text
        ctx_w.ai_summary_pick = current_pick
        ctx_w.ai_source = generated_source
        ctx_w.ai_generated_at = datetime.now(timezone.utc)
        db.commit()
    elif current_pick:
        set_cached_json(
            db,
            f"ai_summary:{match_id}:{current_pick}",
            {"summary": generated_text, "source": generated_source},
        )
        db.commit()

    return generated_text, generated_source or "rule_based"
