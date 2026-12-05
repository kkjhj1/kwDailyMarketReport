"""집콕·OTT cross-platform 3-slot recommender for YOLO Bot (욜로봇).

Domain split:
- `OttContent`      : what the title *is* (runtime, genres, moods, creators, tone, 1-person snack pairing).
- `OttAvailability` : where it *was* seen streaming (`nf`/`tv`/`cp`/`dp`/`yt`), when it was checked, and a
                      TTL.  Availability goes stale; content metadata does not.

Invariants:
- Platform hard filter is NEVER relaxed; SEEN / DISLIKED titles are always excluded.
- `short` runtime: pass 1 `<= 90m`, then relax to `91..120m`; if still fewer than 3, return only the real
  1..2 items (never padded with other platforms or fake items).
- Freshness: `now <= checked_at + ttl_hours` (timezone aware).  Expired/unknown availability hides the
  direct provider badge; the card shows "제공 여부 확인 필요" + a "검색 결과 확인" link instead.
- Zero network by default: `TMDBWatchProviderClient` is only built when `TMDB_API_KEY` is set and is only
  called explicitly.  The recommender itself never touches the network.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
from typing import Any, Iterable, Mapping, Optional, Sequence
from urllib.parse import quote

logger = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------
PLATFORM_LABELS: dict[str, str] = {
    "nf": "넷플릭스",
    "tv": "티빙",
    "cp": "쿠팡플레이",
    "dp": "디즈니+",
    "yt": "유튜브",
}
PLATFORM_CODES: tuple[str, ...] = tuple(PLATFORM_LABELS)

MOOD_LABELS: dict[str, str] = {
    "light": "😄 가볍게",
    "immerse": "🎬 몰입",
    "heal": "🌿 힐링",
    "dopamine": "⚡ 도파민",
}
MOOD_CODES: tuple[str, ...] = tuple(MOOD_LABELS)

RUNTIME_LABELS: dict[str, str] = {
    "short": "짧게",
    "series": "시리즈",
    "all": "전체",
}
RUNTIME_CODES: tuple[str, ...] = tuple(RUNTIME_LABELS)

SHORT_MAX_MIN = 90
SHORT_RELAX_MAX_MIN = 120
DEFAULT_TTL_HOURS = 48

# Dislike reason codes (`yo:r:<id>:<g|p|m>`) -> stored reason value
DISLIKE_REASONS: dict[str, str] = {"g": "genre", "p": "pace", "m": "mood"}
DISLIKE_REASON_LABELS: dict[str, str] = {"genre": "장르", "pace": "전개 속도", "mood": "분위기"}

PICK_TYPES: tuple[str, ...] = ("taste", "mood", "explore")
PICK_LABELS: dict[str, str] = {
    "taste": "🎯 취향저격",
    "mood": "🍿 오늘 기분",
    "explore": "🧭 새로운 발견",
}
# Slot weights (taste 40% / mood 25% / explore 15%) + 20% base quality (rating).
SLOT_WEIGHTS: dict[str, float] = {"taste": 0.40, "mood": 0.25, "explore": 0.15}
QUALITY_WEIGHT = 0.20
DISLIKE_PENALTY_STEP = 0.15
DISLIKE_PENALTY_CAP = 0.30
LIKED_REPEAT_PENALTY = 0.10

_CONTENT_ID_RE = re.compile(r"^[a-z0-9_-]{1,20}$")


def _clean_tuple(values: Iterable[Any]) -> tuple[str, ...]:
    out: list[str] = []
    for v in values or ():
        s = str(v).strip()
        if s and s not in out:
            out.append(s)
    return tuple(out)


def parse_platforms(raw: str | Iterable[str] | None) -> tuple[str, ...]:
    """`"nf,tv"` / iterable -> ordered, de-duplicated, allowlisted platform codes."""
    if raw is None:
        return ()
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    picked = {str(x).strip().lower() for x in items}
    return tuple(code for code in PLATFORM_CODES if code in picked)


def format_platforms(codes: Iterable[str]) -> str:
    return ",".join(parse_platforms(list(codes)))


def runtime_class(content: "OttContent") -> str:
    """`short` (<= 90m single title) or `series` (series or > 90m)."""
    if content.is_series or content.runtime_min > SHORT_MAX_MIN:
        return "series"
    return "short"


# ---------------------------------------------------------------------------
# Domain models
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OttContent:
    """Platform-independent title metadata."""

    id: str
    title: str
    runtime_min: int
    is_series: bool
    genres: tuple[str, ...]
    moods: tuple[str, ...]
    creators: tuple[str, ...] = ()
    tone_tags: tuple[str, ...] = ()
    pairing_snack: str = ""
    solo_note: str = ""
    rating: float = 4.0
    is_anchor_candidate: bool = False
    anchor_label: str = ""

    def __post_init__(self) -> None:
        cid = str(self.id or "").strip()
        if not _CONTENT_ID_RE.match(cid):
            raise ValueError(f"OttContent id must match [a-z0-9_-]{{1,20}} (callback safety): {self.id!r}")
        object.__setattr__(self, "id", cid)
        if not str(self.title or "").strip():
            raise ValueError(f"OttContent {cid} title must not be empty")
        runtime = int(self.runtime_min)
        if runtime <= 0:
            raise ValueError(f"OttContent {cid} runtime_min must be > 0")
        object.__setattr__(self, "runtime_min", runtime)
        object.__setattr__(self, "is_series", bool(self.is_series))
        object.__setattr__(self, "genres", _clean_tuple(self.genres))
        moods = _clean_tuple(self.moods)
        bad = [m for m in moods if m not in MOOD_CODES]
        if bad or not moods:
            raise ValueError(f"OttContent {cid} moods must be a non-empty subset of {MOOD_CODES}: {self.moods!r}")
        object.__setattr__(self, "moods", moods)
        object.__setattr__(self, "creators", _clean_tuple(self.creators))
        object.__setattr__(self, "tone_tags", _clean_tuple(self.tone_tags))
        rating = float(self.rating)
        if not 0.0 <= rating <= 5.0:
            raise ValueError(f"OttContent {cid} rating must be 0..5")
        object.__setattr__(self, "rating", rating)
        if self.is_anchor_candidate and not str(self.anchor_label or "").strip():
            raise ValueError(f"OttContent {cid} anchor candidate needs an anchor_label")


@dataclass(frozen=True)
class OttAvailability:
    """Where a title was seen streaming and when (`checked_at` must be timezone aware)."""

    content_id: str
    platforms: tuple[str, ...]
    checked_at: str = ""
    ttl_hours: int = DEFAULT_TTL_HOURS
    search_url: str = ""

    def __post_init__(self) -> None:
        plats = parse_platforms(self.platforms)
        if not plats:
            raise ValueError(f"OttAvailability {self.content_id} must list >= 1 known platform")
        object.__setattr__(self, "platforms", plats)
        ttl = int(self.ttl_hours)
        if ttl <= 0:
            raise ValueError(f"OttAvailability {self.content_id} ttl_hours must be > 0")
        object.__setattr__(self, "ttl_hours", ttl)
        url = str(self.search_url or "").strip()
        if url and not url.startswith("https://"):
            raise ValueError(f"OttAvailability {self.content_id} search_url must start with https://")
        object.__setattr__(self, "search_url", url)

    @property
    def checked_at_dt(self) -> Optional[datetime]:
        """Aware `checked_at`, or None when missing / unparsable / naive (= unknown)."""
        raw = str(self.checked_at or "").strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            return None
        return dt

    def is_fresh(self, now: Optional[datetime] = None) -> bool:
        """`now <= checked_at + ttl_hours` (inclusive). Unknown checked_at is never fresh."""
        checked = self.checked_at_dt
        if checked is None:
            return False
        ref = now if now is not None else datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=KST)
        return ref <= checked + timedelta(hours=self.ttl_hours)


def search_url_for(title: str) -> str:
    """Generic web search link (NOT an official OTT page)."""
    return "https://search.naver.com/search.naver?query=" + quote(f"{title} 다시보기")


@dataclass(frozen=True)
class OttCatalog:
    contents: tuple[OttContent, ...]
    availability: Mapping[str, OttAvailability]

    def __post_init__(self) -> None:
        ids = [c.id for c in self.contents]
        if len(ids) != len(set(ids)):
            raise ValueError("OttCatalog content ids must be unique")
        missing = [cid for cid in ids if cid not in self.availability]
        if missing:
            raise ValueError(f"OttCatalog missing availability for {missing}")

    def get(self, content_id: str) -> Optional[OttContent]:
        cid = str(content_id or "").strip()
        for c in self.contents:
            if c.id == cid:
                return c
        return None

    def anchors(self) -> list[OttContent]:
        return [c for c in self.contents if c.is_anchor_candidate]


def get_default_catalog() -> OttCatalog:
    from yolo_brief.fixtures.ott_catalog import OTT_AVAILABILITY, OTT_CONTENTS

    return OttCatalog(contents=tuple(OTT_CONTENTS), availability=dict(OTT_AVAILABILITY))


# ---------------------------------------------------------------------------
# Recommender
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OttPick:
    pick_type: str
    content: OttContent
    availability: OttAvailability
    score: float
    similar_to: str = ""  # anchor/liked title this pick resembles (taste slot)


@dataclass(frozen=True)
class OttRecommendation:
    picks: tuple[OttPick, ...]
    platforms: tuple[str, ...]
    mood: str
    runtime: str
    runtime_relaxed: bool = False
    pool_size: int = 0
    anchor: Optional[OttContent] = None

    @property
    def is_partial(self) -> bool:
        return 0 < len(self.picks) < 3


def _tokens(content: OttContent) -> set[str]:
    return {f"g:{g}" for g in content.genres} | {f"t:{t}" for t in content.tone_tags} | {
        f"c:{c}" for c in content.creators
    }


def similarity(a: OttContent, b: OttContent) -> float:
    """Jaccard over genres/tone/creators, + 0.2 bonus for a shared creator (capped at 1.0)."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    jac = len(ta & tb) / len(ta | tb)
    if set(a.creators) & set(b.creators):
        jac += 0.2
    return min(1.0, jac)


def _dislike_penalty(content: OttContent, disliked: Sequence[tuple[OttContent, str]]) -> float:
    penalty = 0.0
    for item, reason in disliked:
        if reason == "genre":
            overlap = len(set(content.genres) & set(item.genres))
        elif reason == "pace":
            overlap = len(set(content.tone_tags) & set(item.tone_tags))
        elif reason == "mood":
            overlap = len(set(content.moods) & set(item.moods))
        else:
            overlap = 0
        penalty += DISLIKE_PENALTY_STEP * overlap
    return min(DISLIKE_PENALTY_CAP, penalty)


def _runtime_pass(pool: list[OttContent], runtime: str) -> tuple[list[OttContent], list[OttContent]]:
    """Returns `(primary, relaxed_extra)` for the runtime filter."""
    if runtime == "short":
        primary = [c for c in pool if not c.is_series and c.runtime_min <= SHORT_MAX_MIN]
        relaxed = [
            c for c in pool
            if not c.is_series and SHORT_MAX_MIN < c.runtime_min <= SHORT_RELAX_MAX_MIN
        ]
        return primary, relaxed
    if runtime == "series":
        return [c for c in pool if runtime_class(c) == "series"], []
    return list(pool), []


def recommend_ott_3slots(
    platforms: str | Iterable[str],
    *,
    mood: str = "",
    runtime: str = "all",
    anchor_id: str = "",
    stats: Optional[Mapping[str, Any]] = None,
    soft_exclude_ids: Iterable[str] = (),
    catalog: Optional[OttCatalog] = None,
) -> OttRecommendation:
    """Up to 3 distinct picks: `taste` (anchor similarity) / `mood` (today's mood + snack) / `explore`.

    `stats` is `YoloDatabase.get_user_ott_stats()` output (`liked` / `seen` / `disliked`).
    `soft_exclude_ids` (recently shown) are only used to top up when nothing else fits.
    """
    cat = catalog or get_default_catalog()
    plats = parse_platforms(platforms)
    mood_code = mood if mood in MOOD_CODES else ""
    runtime_code = runtime if runtime in RUNTIME_CODES else "all"
    st = stats or {}
    liked_ids = [str(x) for x in (st.get("liked") or ())]
    seen_ids = {str(x) for x in (st.get("seen") or ())}
    disliked_map: dict[str, str] = {str(k): str(v or "") for k, v in dict(st.get("disliked") or {}).items()}
    anchor = cat.get(anchor_id) if anchor_id else None

    if not plats:
        return OttRecommendation((), plats, mood_code, runtime_code, anchor=anchor)

    # Hard filters: platform (never relaxed), SEEN / DISLIKED; the anchor itself is already loved.
    pool = [
        c for c in cat.contents
        if set(cat.availability[c.id].platforms) & set(plats)
        and c.id not in seen_ids
        and c.id not in disliked_map
        and (anchor is None or c.id != anchor.id)
    ]
    primary, relaxed = _runtime_pass(pool, runtime_code)
    runtime_relaxed = False
    candidates = list(primary)
    if runtime_code == "short" and len(candidates) < 3 and relaxed:
        candidates.extend(relaxed)
        runtime_relaxed = True

    disliked_items = [(cat.get(cid), reason) for cid, reason in disliked_map.items()]
    disliked_pairs = [(c, r) for c, r in disliked_items if c is not None]
    taste_refs: list[OttContent] = [anchor] if anchor is not None else []
    for cid in liked_ids:
        ref = cat.get(cid)
        if ref is not None and ref not in taste_refs:
            taste_refs.append(ref)

    def taste_sim(c: OttContent) -> tuple[float, str]:
        best, best_title = 0.0, ""
        for ref in taste_refs:
            if ref.id == c.id:
                continue
            s = similarity(c, ref)
            if s > best:
                best, best_title = s, ref.title
        return best, best_title

    primary_ids = {c.id for c in primary}

    def base(c: OttContent) -> float:
        score = QUALITY_WEIGHT * (c.rating / 5.0) - _dislike_penalty(c, disliked_pairs)
        if c.id in liked_ids:
            score -= LIKED_REPEAT_PENALTY
        if runtime_relaxed and c.id in primary_ids:
            score += 1.0  # 1st-pass (<= 90m) titles always outrank relaxed 91..120m ones
        return score

    def slot_score(kind: str, c: OttContent) -> tuple[float, str]:
        sim, sim_title = taste_sim(c)
        if kind == "taste":
            return SLOT_WEIGHTS["taste"] * sim + base(c), sim_title
        if kind == "mood":
            match = 1.0 if (mood_code and mood_code in c.moods) else 0.0
            snack = 0.1 if c.pairing_snack else 0.0
            return SLOT_WEIGHTS["mood"] * (match + snack) + base(c), ""
        # explore: cross-taste discovery = far from the taste refs, still good quality
        novelty = 1.0 - sim if taste_refs else 0.5
        return SLOT_WEIGHTS["explore"] * novelty + base(c), ""

    soft = {str(x) for x in soft_exclude_ids or ()}
    fresh_first = [c for c in candidates if c.id not in soft]
    fallback = [c for c in candidates if c.id in soft]

    picks: list[OttPick] = []
    used: set[str] = set()
    for kind in PICK_TYPES:
        for group in (fresh_first, fallback):
            ranked = sorted(
                ((slot_score(kind, c), c) for c in group if c.id not in used),
                key=lambda pair: (-pair[0][0], -pair[1].rating, pair[1].id),
            )
            if ranked:
                (score, sim_title), best = ranked[0]
                picks.append(
                    OttPick(
                        pick_type=kind,
                        content=best,
                        availability=cat.availability[best.id],
                        score=round(score, 4),
                        similar_to=sim_title if kind == "taste" else "",
                    )
                )
                used.add(best.id)
                break
    return OttRecommendation(
        picks=tuple(picks),
        platforms=plats,
        mood=mood_code,
        runtime=runtime_code,
        runtime_relaxed=runtime_relaxed and any(c.runtime_min > SHORT_MAX_MIN for c in (p.content for p in picks)),
        pool_size=len(candidates),
        anchor=anchor,
    )


# ---------------------------------------------------------------------------
# Optional TMDB watch-provider client (explicit opt-in only)
# ---------------------------------------------------------------------------
_TMDB_PROVIDER_MAP: tuple[tuple[str, str], ...] = (
    ("netflix", "nf"),
    ("tving", "tv"),
    ("coupang", "cp"),
    ("disney", "dp"),
    ("youtube", "yt"),
)


class TMDBWatchProviderClient:
    """Explicit, opt-in TMDB `/watch/providers` lookup. Never constructed or called by default."""

    BASE_URL = "https://api.themoviedb.org/3"

    def __init__(self, api_key: str, timeout: float = 5.0, opener: Optional[Any] = None) -> None:
        key = str(api_key or "").strip()
        if not key:
            raise ValueError("TMDBWatchProviderClient requires a non-empty api_key")
        self.api_key = key
        self.timeout = timeout
        self._opener = opener

    def fetch_availability(
        self,
        content_id: str,
        tmdb_id: int,
        media_type: str = "movie",
        region: str = "KR",
        title: str = "",
    ) -> Optional[OttAvailability]:
        import urllib.request

        kind = "tv" if media_type == "tv" else "movie"
        url = f"{self.BASE_URL}/{kind}/{int(tmdb_id)}/watch/providers?api_key={quote(self.api_key)}"
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            opener = self._opener or urllib.request.urlopen
            with opener(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            logger.warning("[YOLO OTT] TMDB lookup failed for %s: %s", content_id, exc)
            return None
        region_data = (payload.get("results") or {}).get(region) or {}
        names: list[str] = []
        for bucket in ("flatrate", "free", "ads"):
            for prov in region_data.get(bucket) or ():
                names.append(str(prov.get("provider_name") or "").lower())
        codes = [code for needle, code in _TMDB_PROVIDER_MAP if any(needle in n for n in names)]
        if not codes:
            return None
        return OttAvailability(
            content_id=content_id,
            platforms=tuple(codes),
            checked_at=datetime.now(timezone.utc).isoformat(),
            search_url=search_url_for(title) if title else "",
        )


def get_tmdb_client_from_env() -> Optional[TMDBWatchProviderClient]:
    """Returns a client only when `TMDB_API_KEY` is set; otherwise None (offline default)."""
    key = os.environ.get("TMDB_API_KEY", "").strip()
    if not key:
        return None
    return TMDBWatchProviderClient(key)


__all__ = [
    "DEFAULT_TTL_HOURS",
    "DISLIKE_REASONS",
    "DISLIKE_REASON_LABELS",
    "MOOD_CODES",
    "MOOD_LABELS",
    "OttAvailability",
    "OttCatalog",
    "OttContent",
    "OttPick",
    "OttRecommendation",
    "PICK_LABELS",
    "PICK_TYPES",
    "PLATFORM_CODES",
    "PLATFORM_LABELS",
    "RUNTIME_CODES",
    "RUNTIME_LABELS",
    "TMDBWatchProviderClient",
    "format_platforms",
    "get_default_catalog",
    "get_tmdb_client_from_env",
    "parse_platforms",
    "recommend_ott_3slots",
    "runtime_class",
    "search_url_for",
    "similarity",
]
