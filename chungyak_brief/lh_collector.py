"""LH 임대·분양 공고 (공공데이터 `B552555/lhLeaseNoticeInfo1/lhLeaseNoticeInfo1`, JSON) supplementary collector.

Identity / safety invariants (chungyak V2):
- LH rows live ONLY in `chungyak_notice_sources` (`source_key = "LH:{PAN_ID}"`). They are never written into
  `chungyak_notices`, so the alert service (which scans `chungyak_notices`) can never reserve a delivery for them.
- `program_type` is preserved per LH 유형 (행복주택 / 국민임대 / 공공분양 / 신혼희망타운 ...). LH notices are never
  folded into the 청약홈 `PUBLIC` (공공분양) notice type.
- [PROD-LIVE] alert policy: the very first LH collection marks every row `SUPPRESS_INITIAL_BACKFILL`; rows first seen
  afterwards are `HOLD_PENDING_OPT_IN` (an explicit, separate activation is required before any LH delivery).
  A `NEW` source row alone never creates a delivery reservation.
- Canonical projects group sources for display only (`CP:APPLYHOME:{notice_key}` / `CP:LH:{PAN_ID}`). An LH row is
  attached to an existing 청약홈 project only on a high-confidence match (same 시·도 + identical normalized name +
  공고일 within 14 days, exactly one candidate); otherwise both sources are preserved separately. Canonical ids are
  never used as delivery keys or in `content_hash`.
- Existing 청약홈 notices are mapped 1:1 as `APPLYHOME` source rows (`source_key = notice_key`) with
  `INSERT OR IGNORE`; `chungyak_notices` / `content_hash` / `revision` / `chungyak_deliveries` are never modified.

Schema (additive; registered in `market_brief/admin_sync_registry.py`).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
import hashlib
import json
import logging
import os
import re
import sqlite3
from typing import Any, Callable, Iterable, Optional
import urllib.parse
import urllib.request

from chungyak_brief.models import normalize_sido, parse_date

logger = logging.getLogger(__name__)

LH_API_URL = "https://apis.data.go.kr/B552555/lhLeaseNoticeInfo1/lhLeaseNoticeInfo1"
LH_PREFIX = "LH:"
APPLYHOME_PROVIDER = "APPLYHOME"
LH_PROVIDER = "LH"

POLICY_APPLYHOME = "APPLYHOME_LEGACY"
POLICY_SUPPRESS_INITIAL = "SUPPRESS_INITIAL_BACKFILL"
POLICY_HOLD = "HOLD_PENDING_OPT_IN"
ALERT_POLICIES: tuple[str, ...] = (POLICY_APPLYHOME, POLICY_SUPPRESS_INITIAL, POLICY_HOLD)

# 주거 관련 상위유형만 수집 (01 토지 / 22 상가 등 제외).
LH_HOUSING_UPP_CODES: tuple[str, ...] = ("05", "06", "13", "39")

PROGRAM_TYPE_LABELS: dict[str, str] = {
    "PUBLIC_SALE": "공공분양",
    "NEWLYWED_HOPE_TOWN": "신혼희망타운",
    "HAPPY_HOUSING": "행복주택",
    "NATIONAL_RENTAL": "국민임대",
    "PERMANENT_RENTAL": "영구임대",
    "PUBLIC_RENTAL": "공공임대",
    "INTEGRATED_PUBLIC_RENTAL": "통합공공임대",
    "PURCHASE_RENTAL": "매입임대",
    "JEONSE_RENTAL": "전세임대",
    "LONG_TERM_JEONSE": "장기전세",
    "RENTAL_OTHER": "임대(기타)",
    "SALE_OTHER": "분양(기타)",
    "OTHER": "기타",
}
_PROGRAM_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("신혼희망", "NEWLYWED_HOPE_TOWN"),
    ("행복주택", "HAPPY_HOUSING"),
    ("통합공공임대", "INTEGRATED_PUBLIC_RENTAL"),
    ("국민임대", "NATIONAL_RENTAL"),
    ("영구임대", "PERMANENT_RENTAL"),
    ("매입임대", "PURCHASE_RENTAL"),
    ("전세임대", "JEONSE_RENTAL"),
    ("장기전세", "LONG_TERM_JEONSE"),
    ("공공임대", "PUBLIC_RENTAL"),
    ("공공분양", "PUBLIC_SALE"),
)

SOURCE_SCHEMA_SQL: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS chungyak_notice_sources (
        source_key TEXT PRIMARY KEY,
        source_provider TEXT NOT NULL,
        source_ref TEXT NOT NULL,
        notice_key TEXT NOT NULL,
        canonical_project_id TEXT NOT NULL,
        program_type TEXT,
        title TEXT NOT NULL DEFAULT '',
        region_sido TEXT,
        region_name TEXT,
        address TEXT NOT NULL DEFAULT '',
        status_text TEXT,
        announce_date TEXT,
        receipt_end TEXT,
        detail_url TEXT NOT NULL DEFAULT '',
        payload_hash TEXT,
        alert_policy TEXT NOT NULL,
        first_seen_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS chungyak_canonical_projects (
        canonical_project_id TEXT PRIMARY KEY,
        display_name TEXT NOT NULL DEFAULT '',
        region_sido TEXT,
        primary_source_key TEXT NOT NULL,
        source_count INTEGER NOT NULL DEFAULT 1,
        merge_status TEXT NOT NULL DEFAULT 'SINGLE',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_src_provider ON chungyak_notice_sources(source_provider, updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_chungyak_src_project ON chungyak_notice_sources(canonical_project_id)",
)

FetchLhJson = Callable[[dict[str, Any]], Any]


def applyhome_project_id(notice_key: str) -> str:
    return f"CP:{APPLYHOME_PROVIDER}:{notice_key}"


def lh_source_key(pan_id: str) -> str:
    return f"{LH_PREFIX}{pan_id}"


# ------------------------------------------------------------------------------------------------ APPLYHOME mapping
def migrate_applyhome_sources(conn: sqlite3.Connection, ts: str) -> int:
    """1:1 APPLYHOME source rows + canonical projects + PENDING address resolutions for every stored notice.
    `INSERT OR IGNORE` only: never touches `chungyak_notices` / deliveries. Returns new source rows."""
    conn.execute(
        """INSERT OR IGNORE INTO chungyak_canonical_projects
           (canonical_project_id, display_name, region_sido, primary_source_key, source_count, merge_status,
            created_at, updated_at)
           SELECT 'CP:APPLYHOME:' || notice_key, house_name, region_sido, notice_key, 1, 'SINGLE', ?, ?
             FROM chungyak_notices""",
        (ts, ts),
    )
    before = conn.total_changes
    conn.execute(
        """INSERT OR IGNORE INTO chungyak_notice_sources
           (source_key, source_provider, source_ref, notice_key, canonical_project_id, program_type, title,
            region_sido, region_name, address, status_text, announce_date, receipt_end, detail_url, payload_hash,
            alert_policy, first_seen_at, updated_at)
           SELECT notice_key, 'APPLYHOME', notice_key, notice_key, 'CP:APPLYHOME:' || notice_key, notice_type,
                  house_name, region_sido, region_sigungu, address, NULL, announce_date, receipt_end, homepage_url,
                  content_hash, 'APPLYHOME_LEGACY', first_seen_at, ?
             FROM chungyak_notices""",
        (ts,),
    )
    sources = conn.total_changes - before
    conn.execute(
        """INSERT OR IGNORE INTO chungyak_address_resolutions
           (source_key, address, region_sido, status, created_at, updated_at)
           SELECT notice_key, address, region_sido, 'PENDING', ?, ? FROM chungyak_notices""",
        (ts, ts),
    )
    return sources


def register_applyhome_notice(conn: sqlite3.Connection, row: dict[str, Any], ts: str) -> None:
    """Same mapping for one newly inserted notice (called inside the upsert transaction)."""
    key = str(row["notice_key"])
    conn.execute(
        """INSERT OR IGNORE INTO chungyak_canonical_projects
           (canonical_project_id, display_name, region_sido, primary_source_key, source_count, merge_status,
            created_at, updated_at) VALUES (?, ?, ?, ?, 1, 'SINGLE', ?, ?)""",
        (applyhome_project_id(key), row.get("house_name") or "", row.get("region_sido"), key, ts, ts),
    )
    conn.execute(
        """INSERT OR IGNORE INTO chungyak_notice_sources
           (source_key, source_provider, source_ref, notice_key, canonical_project_id, program_type, title,
            region_sido, region_name, address, status_text, announce_date, receipt_end, detail_url, payload_hash,
            alert_policy, first_seen_at, updated_at)
           VALUES (?, 'APPLYHOME', ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 'APPLYHOME_LEGACY', ?, ?)""",
        (
            key, key, key, applyhome_project_id(key), row.get("notice_type"), row.get("house_name") or "",
            row.get("region_sido"), row.get("region_sigungu"), row.get("address") or "", row.get("announce_date"),
            row.get("receipt_end"), row.get("homepage_url") or "", row.get("content_hash"), ts, ts,
        ),
    )
    conn.execute(
        """INSERT OR IGNORE INTO chungyak_address_resolutions
           (source_key, address, region_sido, status, created_at, updated_at) VALUES (?, ?, ?, 'PENDING', ?, ?)""",
        (key, row.get("address") or "", row.get("region_sido"), ts, ts),
    )


def verify_source_mapping(conn: sqlite3.Connection) -> dict[str, Any]:
    """Pre/post migration check: every notice has exactly one APPLYHOME source + project, and vice versa."""
    notices = int(conn.execute("SELECT COUNT(*) FROM chungyak_notices").fetchone()[0])
    sources = int(conn.execute(
        "SELECT COUNT(*) FROM chungyak_notice_sources WHERE source_provider = 'APPLYHOME'"
    ).fetchone()[0])
    missing = [str(r[0]) for r in conn.execute(
        """SELECT n.notice_key FROM chungyak_notices n
             LEFT JOIN chungyak_notice_sources s ON s.source_key = n.notice_key AND s.source_provider = 'APPLYHOME'
            WHERE s.source_key IS NULL ORDER BY n.notice_key LIMIT 20"""
    ).fetchall()]
    orphans = [str(r[0]) for r in conn.execute(
        """SELECT s.source_key FROM chungyak_notice_sources s
             LEFT JOIN chungyak_notices n ON n.notice_key = s.notice_key
            WHERE s.source_provider = 'APPLYHOME' AND n.notice_key IS NULL ORDER BY s.source_key LIMIT 20"""
    ).fetchall()]
    no_project = int(conn.execute(
        """SELECT COUNT(*) FROM chungyak_notice_sources s
             LEFT JOIN chungyak_canonical_projects p ON p.canonical_project_id = s.canonical_project_id
            WHERE p.canonical_project_id IS NULL"""
    ).fetchone()[0])
    lh = int(conn.execute("SELECT COUNT(*) FROM chungyak_notice_sources WHERE source_provider = 'LH'").fetchone()[0])
    return {
        "notices": notices,
        "applyhome_sources": sources,
        "lh_sources": lh,
        "missing": missing,
        "orphans": orphans,
        "sources_without_project": no_project,
        "ok": notices == sources and not missing and not orphans and no_project == 0,
    }


# ------------------------------------------------------------------------------------------------ LH parsing
@dataclass(frozen=True)
class LhNotice:
    pan_id: str
    title: str
    program_type: str
    upp_type_name: str = ""
    ais_type_name: str = ""
    region_name: str = ""
    region_sido: Optional[str] = None
    status_text: str = ""
    announce_date: Optional[date] = None
    receipt_end: Optional[date] = None
    detail_url: str = ""

    @property
    def source_key(self) -> str:
        return lh_source_key(self.pan_id)

    @property
    def program_label(self) -> str:
        return PROGRAM_TYPE_LABELS.get(self.program_type, "기타")

    def payload_hash(self) -> str:
        payload = {
            "title": self.title, "program_type": self.program_type, "region_name": self.region_name,
            "status_text": self.status_text, "announce_date": self.announce_date.isoformat() if self.announce_date
            else None, "receipt_end": self.receipt_end.isoformat() if self.receipt_end else None,
            "detail_url": self.detail_url,
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def classify_program_type(upp_name: str, ais_name: str) -> str:
    text = f"{ais_name} {upp_name}"
    for keyword, code in _PROGRAM_KEYWORDS:
        if keyword in text:
            return code
    if "임대" in text:
        return "RENTAL_OTHER"
    if "분양" in text:
        return "SALE_OTHER"
    return "OTHER"


def _s(rec: dict[str, Any], *keys: str) -> str:
    for k in keys:
        v = rec.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def parse_lh_record(rec: Any) -> Optional[LhNotice]:
    if not isinstance(rec, dict):
        return None
    pan_id = _s(rec, "PAN_ID")
    title = _s(rec, "PAN_NM")
    if not pan_id or not title or len(pan_id) > 40 or not re.fullmatch(r"[0-9A-Za-z_\-]+", pan_id):
        return None
    upp_code = _s(rec, "UPP_AIS_TP_CD")
    if upp_code and upp_code not in LH_HOUSING_UPP_CODES:
        return None  # 토지 / 상가 등 비주거
    upp_name = _s(rec, "UPP_AIS_TP_NM")
    ais_name = _s(rec, "AIS_TP_CD_NM")
    region = _s(rec, "CNP_CD_NM")
    url = _s(rec, "DTL_URL", "DTL_URL_MOB")
    if url and not url.lower().startswith(("https://", "http://")):
        url = ""
    return LhNotice(
        pan_id=pan_id,
        title=title[:200],
        program_type=classify_program_type(upp_name, ais_name),
        upp_type_name=upp_name,
        ais_type_name=ais_name,
        region_name=region,
        region_sido=normalize_sido(region),
        status_text=_s(rec, "PAN_SS"),
        announce_date=parse_date(_s(rec, "PAN_NT_ST_DT", "PAN_DT")),
        receipt_end=parse_date(_s(rec, "CLSG_DT")),
        detail_url=url[:500],
    )


def parse_lh_payload(payload: Any) -> tuple[list[LhNotice], Optional[int]]:
    """LH JSON (list of blocks: `dsSch` / `dsList` + `resHeader`) -> (notices, ALL_CNT). Raises ValueError when the
    structure or the `resHeader.SS_CODE` says the call failed (an error is never treated as "0 notices")."""
    blocks = payload if isinstance(payload, list) else [payload]
    ds_list: Optional[list[Any]] = None
    for block in blocks:
        if not isinstance(block, dict):
            continue
        header = block.get("resHeader")
        if isinstance(header, list) and header and isinstance(header[0], dict):
            code = str(header[0].get("SS_CODE") or "").strip().upper()
            if code and code != "Y":
                raise ValueError(f"LH_SS_CODE_{code[:10]}")
        if "dsList" in block:
            if not isinstance(block["dsList"], list):
                raise ValueError("LH_INVALID_DSLIST")
            ds_list = block["dsList"]
    if ds_list is None:
        raise ValueError("LH_NO_DSLIST")
    total: Optional[int] = None
    out: list[LhNotice] = []
    seen: set[str] = set()
    for rec in ds_list:
        if isinstance(rec, dict) and total is None:
            raw = _s(rec, "ALL_CNT")
            total = int(raw) if raw.isdigit() else None
        notice = parse_lh_record(rec)
        if notice is None or notice.pan_id in seen:
            continue  # 동일 PAN_ID 중복 제거
        seen.add(notice.pan_id)
        out.append(notice)
    return out, total


def get_lh_service_key() -> str:
    """CHUNGYAK_API_KEY -> DATA_GO_KR_SERVICE_KEY -> CHUNGYAK_LH_API_KEY (legacy fallback). Never logged."""
    return (
        os.environ.get("CHUNGYAK_API_KEY")
        or os.environ.get("DATA_GO_KR_SERVICE_KEY")
        or os.environ.get("CHUNGYAK_LH_API_KEY")
        or ""
    ).strip()


def default_fetch_lh_json(params: dict[str, Any], timeout: float = 15.0) -> Any:
    key = get_lh_service_key()
    if not key:
        raise RuntimeError("LH API 키가 설정되지 않았습니다.")
    query = urllib.parse.urlencode({**params, "serviceKey": key})
    req = urllib.request.Request(f"{LH_API_URL}?{query}", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https host
        return json.loads(resp.read().decode("utf-8"))


class LhCollector:
    def __init__(self, fetch_json: Optional[FetchLhJson] = None, *, page_size: int = 100, max_pages: int = 10,
                 lookback_days: int = 60) -> None:
        self.fetch_json = fetch_json or default_fetch_lh_json
        self.page_size = max(1, int(page_size))
        self.max_pages = max(1, int(max_pages))
        self.lookback_days = max(1, int(lookback_days))

    def available(self) -> bool:
        return self.fetch_json is not default_fetch_lh_json or bool(get_lh_service_key())

    def fetch(self, today: date) -> list[LhNotice]:
        """Paginated fetch of the lookback window. A failing page raises only when nothing was collected yet
        (caller isolates the LH stage); later-page failures keep earlier pages (Fail-Open)."""
        out: list[LhNotice] = []
        seen: set[str] = set()
        start = today - timedelta(days=self.lookback_days)
        for page in range(1, self.max_pages + 1):
            params = {
                "PG_SZ": self.page_size, "PAGE": page,
                "PAN_ST_DT": start.strftime("%Y%m%d"), "PAN_ED_DT": today.strftime("%Y%m%d"),
            }
            try:
                notices, total = parse_lh_payload(self.fetch_json(params))
            except Exception as exc:
                if not out:
                    raise
                logger.warning("LH 공고 page %d 수집 실패 (이전 페이지 유지): %s", page, type(exc).__name__)
                return out
            for n in notices:
                if n.pan_id not in seen:
                    seen.add(n.pan_id)
                    out.append(n)
            if len(notices) < self.page_size or (total is not None and page * self.page_size >= total):
                return out
        logger.warning("LH 공고 페이지 상한(%d) 도달", self.max_pages)
        return out


# ------------------------------------------------------------------------------------------------ LH storage
_NAME_NOISE_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)|입주자\s*모집\s*공고|모집공고|공고|\s+")


def normalize_project_name(name: str) -> str:
    return _NAME_NOISE_RE.sub("", str(name or "")).strip()


def _merge_candidate(conn: sqlite3.Connection, n: LhNotice) -> Optional[str]:
    """Exactly one high-confidence 청약홈 project (same 시·도, identical normalized name, 공고일 ±14d) or None."""
    if n.program_type not in ("PUBLIC_SALE", "NEWLYWED_HOPE_TOWN") or not n.region_sido or n.announce_date is None:
        return None
    target = normalize_project_name(n.title)
    if len(target) < 4:
        return None
    rows = conn.execute(
        """SELECT canonical_project_id, title, announce_date FROM chungyak_notice_sources
            WHERE source_provider = 'APPLYHOME' AND region_sido = ?""",
        (n.region_sido,),
    ).fetchall()
    hits = []
    for r in rows:
        ann = parse_date(r["announce_date"])
        if ann is None or abs((ann - n.announce_date).days) > 14:
            continue
        if normalize_project_name(r["title"]) == target:
            hits.append(str(r["canonical_project_id"]))
    return hits[0] if len(set(hits)) == 1 else None


def store_lh_notices(conn: sqlite3.Connection, notices: Iterable[LhNotice], ts: str) -> dict[str, int]:
    """Upserts LH source rows (inside the caller's transaction). Returns counts NEW / UPDATED / UNCHANGED / MERGED
    and the policy applied to new rows. Never writes `chungyak_notices` or `chungyak_deliveries`."""
    has_lh = conn.execute(
        "SELECT 1 FROM chungyak_notice_sources WHERE source_provider = 'LH' LIMIT 1"
    ).fetchone() is not None
    new_policy = POLICY_HOLD if has_lh else POLICY_SUPPRESS_INITIAL
    counts = {"NEW": 0, "UPDATED": 0, "UNCHANGED": 0, "MERGED": 0, "SUPPRESSED": 0, "HELD": 0}
    for n in notices:
        key = n.source_key
        digest = n.payload_hash()
        existing = conn.execute(
            "SELECT payload_hash FROM chungyak_notice_sources WHERE source_key = ?", (key,)
        ).fetchone()
        ann = n.announce_date.isoformat() if n.announce_date else None
        end = n.receipt_end.isoformat() if n.receipt_end else None
        if existing is not None:
            if existing["payload_hash"] == digest:
                counts["UNCHANGED"] += 1
                continue
            conn.execute(
                """UPDATE chungyak_notice_sources
                      SET program_type = ?, title = ?, region_sido = ?, region_name = ?, status_text = ?,
                          announce_date = ?, receipt_end = ?, detail_url = ?, payload_hash = ?, updated_at = ?
                    WHERE source_key = ?""",
                (n.program_type, n.title, n.region_sido, n.region_name, n.status_text, ann, end, n.detail_url,
                 digest, ts, key),
            )  # alert_policy / canonical_project_id are kept
            counts["UPDATED"] += 1
            continue
        project = _merge_candidate(conn, n)
        if project is not None:
            conn.execute(
                """UPDATE chungyak_canonical_projects
                      SET source_count = source_count + 1, merge_status = 'MERGED', updated_at = ?
                    WHERE canonical_project_id = ?""",
                (ts, project),
            )
            counts["MERGED"] += 1
        else:
            project = f"CP:{LH_PROVIDER}:{n.pan_id}"
            conn.execute(
                """INSERT OR IGNORE INTO chungyak_canonical_projects
                   (canonical_project_id, display_name, region_sido, primary_source_key, source_count, merge_status,
                    created_at, updated_at) VALUES (?, ?, ?, ?, 1, 'SINGLE', ?, ?)""",
                (project, n.title, n.region_sido, key, ts, ts),
            )
        conn.execute(
            """INSERT INTO chungyak_notice_sources
               (source_key, source_provider, source_ref, notice_key, canonical_project_id, program_type, title,
                region_sido, region_name, address, status_text, announce_date, receipt_end, detail_url, payload_hash,
                alert_policy, first_seen_at, updated_at)
               VALUES (?, 'LH', ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (key, n.pan_id, key, project, n.program_type, n.title, n.region_sido, n.region_name, n.status_text,
             ann, end, n.detail_url, digest, new_policy, ts, ts),
        )
        counts["NEW"] += 1
        counts["SUPPRESSED" if new_policy == POLICY_SUPPRESS_INITIAL else "HELD"] += 1
    return counts


def list_related_lh_sources(conn: sqlite3.Connection, notice_key: str) -> list[dict[str, Any]]:
    """LH sources attached to the canonical project of a 청약홈 notice (display only)."""
    rows = conn.execute(
        """SELECT l.* FROM chungyak_notice_sources a
             JOIN chungyak_notice_sources l ON l.canonical_project_id = a.canonical_project_id
            WHERE a.source_key = ? AND l.source_provider = 'LH'
            ORDER BY l.announce_date DESC, l.source_key""",
        (notice_key,),
    ).fetchall()
    return [dict(r) for r in rows]


# ------------------------------------------------------------------------------------------------ demo fixture
def sample_lh_payload(params: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    """Offline LH JSON fixture (`--demo` / tests). Includes a duplicate PAN_ID and a 토지 row that are dropped."""
    rows = [
        {"PAN_ID": "2026000901", "PAN_NM": "[샘플] 3기 신도시 공공분양", "UPP_AIS_TP_CD": "05",
         "UPP_AIS_TP_NM": "분양주택", "AIS_TP_CD_NM": "공공분양", "CNP_CD_NM": "인천광역시", "PAN_SS": "공고중",
         "PAN_NT_ST_DT": "2026.11.22", "CLSG_DT": "2026.12.09", "DTL_URL": "https://apply.lh.or.kr", "ALL_CNT": "4"},
        {"PAN_ID": "2026000902", "PAN_NM": "[샘플] 서울 행복주택 입주자 모집", "UPP_AIS_TP_CD": "06",
         "UPP_AIS_TP_NM": "임대주택", "AIS_TP_CD_NM": "행복주택", "CNP_CD_NM": "서울특별시", "PAN_SS": "접수중",
         "PAN_NT_ST_DT": "2026.11.25", "CLSG_DT": "2026.12.12", "DTL_URL": "https://apply.lh.or.kr", "ALL_CNT": "4"},
        {"PAN_ID": "2026000902", "PAN_NM": "[샘플] 서울 행복주택 입주자 모집", "UPP_AIS_TP_CD": "06",
         "UPP_AIS_TP_NM": "임대주택", "AIS_TP_CD_NM": "행복주택", "CNP_CD_NM": "서울특별시", "PAN_SS": "접수중",
         "PAN_NT_ST_DT": "2026.11.25", "CLSG_DT": "2026.12.12", "DTL_URL": "https://apply.lh.or.kr", "ALL_CNT": "4"},
        {"PAN_ID": "2026000903", "PAN_NM": "[샘플] 토지 분양", "UPP_AIS_TP_CD": "01", "UPP_AIS_TP_NM": "토지",
         "AIS_TP_CD_NM": "용지", "CNP_CD_NM": "경기도", "PAN_SS": "공고중", "PAN_NT_ST_DT": "2026.11.20",
         "ALL_CNT": "4"},
    ]
    return [{"dsSch": [dict(params or {})]}, {"dsList": rows, "resHeader": [{"SS_CODE": "Y"}]}]


__all__ = [
    "ALERT_POLICIES",
    "LhCollector",
    "LhNotice",
    "PROGRAM_TYPE_LABELS",
    "SOURCE_SCHEMA_SQL",
    "applyhome_project_id",
    "classify_program_type",
    "list_related_lh_sources",
    "migrate_applyhome_sources",
    "normalize_project_name",
    "parse_lh_payload",
    "register_applyhome_notice",
    "sample_lh_payload",
    "store_lh_notices",
    "verify_source_mapping",
]
