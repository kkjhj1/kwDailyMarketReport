"""Curated offline 집콕·OTT catalog for YOLO Bot (욜로봇).

- Content metadata (`OttContent`) is stable editorial data.
- Platform availability (`OttAvailability`) is a point-in-time snapshot: `checked_at` + 48h TTL.  Once the
  TTL has passed the card hides the provider badge and asks the user to verify via a search link.
  Platform mapping is mostly each service's own originals (stable); licensed films can move.
- Coverage: 5 platforms (nf/tv/cp/dp/yt), 4 moods, short (<= 90m) + series, 6 anchor candidates.
"""
from __future__ import annotations

from yolo_brief.ott import OttAvailability, OttContent, search_url_for

CATALOG_CHECKED_AT = "2026-12-05T09:00:00+09:00"

OTT_CONTENTS: tuple[OttContent, ...] = (
    # ---------------------------------------------------------------- Netflix
    OttContent(
        id="n01", title="흑백요리사: 요리 계급 전쟁", runtime_min=60, is_series=True,
        genres=("예능", "서바이벌", "요리"), moods=("dopamine", "light"),
        creators=("김학민", "김은지"), tone_tags=("빠른전개", "경쟁", "먹방"),
        pairing_snack="편의점 컵라면 + 삼각김밥", solo_note="한 회씩 끊어 보기 좋은 요리 서바이벌",
        rating=4.6, is_anchor_candidate=True, anchor_label="🍳 흑백요리사",
    ),
    OttContent(
        id="n02", title="오징어 게임", runtime_min=55, is_series=True,
        genres=("스릴러", "서바이벌", "드라마"), moods=("dopamine", "immerse"),
        creators=("황동혁",), tone_tags=("쫄깃함", "빠른전개", "경쟁"),
        pairing_snack="달고나 대신 초코과자 한 봉", solo_note="불 끄고 몰아보기 추천",
        rating=4.5, is_anchor_candidate=True, anchor_label="🦑 오징어게임",
    ),
    OttContent(
        id="n03", title="더 글로리", runtime_min=55, is_series=True,
        genres=("드라마", "복수", "스릴러"), moods=("immerse", "dopamine"),
        creators=("김은숙", "안길호"), tone_tags=("쫄깃함", "묵직함"),
        pairing_snack="아이스 아메리카노 + 바둑알 초콜릿", solo_note="주말 하루 정주행용",
        rating=4.5,
    ),
    OttContent(
        id="n04", title="나의 아저씨", runtime_min=75, is_series=True,
        genres=("드라마", "휴먼"), moods=("heal", "immerse"),
        creators=("김원석", "박해영"), tone_tags=("잔잔함", "위로", "묵직함"),
        pairing_snack="따뜻한 보리차 + 붕어빵", solo_note="퇴근 후 한 회씩 천천히",
        rating=4.8, is_anchor_candidate=True, anchor_label="🌙 나의아저씨",
    ),
    OttContent(
        id="n05", title="나의 문어 선생님", runtime_min=85, is_series=False,
        genres=("다큐", "자연"), moods=("heal", "immerse"),
        creators=("피파 얼릭",), tone_tags=("잔잔함", "위로", "자연"),
        pairing_snack="귤 한 바구니", solo_note="혼자 조용히 보기 좋은 바닷속 다큐",
        rating=4.5,
    ),
    OttContent(
        id="n06", title="클라우스", runtime_min=97, is_series=False,
        genres=("애니메이션", "가족", "판타지"), moods=("heal", "light"),
        creators=("세르히오 파블로스",), tone_tags=("따뜻함", "위로"),
        pairing_snack="핫초코 + 마시멜로", solo_note="겨울 밤 담요 덮고 보기",
        rating=4.5,
    ),
    OttContent(
        id="n07", title="박나래의 농염주의보", runtime_min=65, is_series=False,
        genres=("코미디", "스탠드업"), moods=("light", "dopamine"),
        creators=("박나래",), tone_tags=("빠른전개", "수다"),
        pairing_snack="맥주 한 캔 + 감자칩", solo_note="1시간 안에 끝나는 웃음 충전",
        rating=4.0,
    ),
    # ---------------------------------------------------------------- TVING
    OttContent(
        id="t01", title="환승연애", runtime_min=90, is_series=True,
        genres=("예능", "연애", "리얼리티"), moods=("dopamine", "immerse"),
        creators=("이진주",), tone_tags=("과몰입", "감정선"),
        pairing_snack="떡볶이 1인분 + 쿨피스", solo_note="혼자 소리 지르며 보기",
        rating=4.4,
    ),
    OttContent(
        id="t02", title="술꾼도시여자들", runtime_min=30, is_series=True,
        genres=("코미디", "드라마", "우정"), moods=("light", "heal"),
        creators=("김정식", "위소영"), tone_tags=("빠른전개", "수다", "위로"),
        pairing_snack="하이볼 한 잔 + 마른안주", solo_note="30분짜리라 부담 없음",
        rating=4.3,
    ),
    OttContent(
        id="t03", title="여고추리반", runtime_min=70, is_series=True,
        genres=("예능", "추리"), moods=("immerse", "light"),
        creators=("정종연",), tone_tags=("두뇌", "쫄깃함"),
        pairing_snack="팝콘 + 콜라", solo_note="혼자 추리하며 보는 맛",
        rating=4.3,
    ),
    OttContent(
        id="t04", title="유미의 세포들", runtime_min=60, is_series=True,
        genres=("로맨스", "드라마", "애니메이션"), moods=("heal", "light"),
        creators=("이상엽",), tone_tags=("따뜻함", "감정선", "위로"),
        pairing_snack="딸기 우유 + 마카롱", solo_note="혼자 공감하며 웃는 로코",
        rating=4.4,
    ),
    OttContent(
        id="t05", title="서복", runtime_min=114, is_series=False,
        genres=("SF", "드라마", "액션"), moods=("immerse",),
        creators=("이용주",), tone_tags=("묵직함", "철학"),
        pairing_snack="편의점 샌드위치 + 우유", solo_note="생각할 거리 남는 SF",
        rating=3.7,
    ),
    # ---------------------------------------------------------------- Coupang Play
    OttContent(
        id="c01", title="SNL 코리아", runtime_min=70, is_series=True,
        genres=("코미디", "예능"), moods=("light", "dopamine"),
        creators=("안상휘",), tone_tags=("빠른전개", "풍자"),
        pairing_snack="치킨 반 마리", solo_note="짧은 코너만 골라 보기",
        rating=4.0,
    ),
    OttContent(
        id="c02", title="소년시대", runtime_min=50, is_series=True,
        genres=("코미디", "드라마", "학원"), moods=("light", "heal"),
        creators=("이명우",), tone_tags=("레트로", "따뜻함", "빠른전개"),
        pairing_snack="옛날 과자 종합세트", solo_note="80년대 감성 혼웃음",
        rating=4.6, is_anchor_candidate=True, anchor_label="😂 소년시대",
    ),
    OttContent(
        id="c03", title="어느 날", runtime_min=60, is_series=True,
        genres=("스릴러", "법정", "드라마"), moods=("immerse",),
        creators=("이명우",), tone_tags=("묵직함", "쫄깃함"),
        pairing_snack="블랙커피", solo_note="한 번 시작하면 멈추기 어려움",
        rating=4.4,
    ),
    OttContent(
        id="c04", title="안나", runtime_min=60, is_series=True,
        genres=("드라마", "스릴러"), moods=("immerse",),
        creators=("이주영",), tone_tags=("묵직함", "감정선"),
        pairing_snack="레드와인 한 잔 + 치즈", solo_note="조용한 밤에 몰입",
        rating=4.3,
    ),
    OttContent(
        id="c05", title="사랑 이후에 오는 것들", runtime_min=50, is_series=True,
        genres=("로맨스", "드라마"), moods=("heal",),
        creators=("문현성",), tone_tags=("잔잔함", "감정선"),
        pairing_snack="녹차 라떼 + 카스텔라", solo_note="비 오는 날 감성 충전",
        rating=4.0,
    ),
    # ---------------------------------------------------------------- Disney+
    OttContent(
        id="d01", title="무빙", runtime_min=50, is_series=True,
        genres=("액션", "히어로", "드라마"), moods=("dopamine", "immerse"),
        creators=("강풀", "박인제"), tone_tags=("빠른전개", "감정선"),
        pairing_snack="돈가스 도시락", solo_note="액션과 가족 서사를 한 번에",
        rating=4.7, is_anchor_candidate=True, anchor_label="🦸 무빙",
    ),
    OttContent(
        id="d02", title="카지노", runtime_min=60, is_series=True,
        genres=("범죄", "드라마"), moods=("immerse", "dopamine"),
        creators=("강윤성",), tone_tags=("묵직함", "쫄깃함"),
        pairing_snack="육포 + 탄산수", solo_note="느와르 정주행",
        rating=4.2,
    ),
    OttContent(
        id="d03", title="토이 스토리", runtime_min=81, is_series=False,
        genres=("애니메이션", "가족", "모험"), moods=("light", "heal"),
        creators=("존 라세터", "픽사"), tone_tags=("따뜻함", "레트로"),
        pairing_snack="팝콘 + 사이다", solo_note="80분 추억 충전",
        rating=4.6,
    ),
    OttContent(
        id="d04", title="인사이드 아웃", runtime_min=95, is_series=False,
        genres=("애니메이션", "가족", "휴먼"), moods=("heal", "light"),
        creators=("피트 닥터", "픽사"), tone_tags=("따뜻함", "위로", "감정선"),
        pairing_snack="아이스크림 한 컵", solo_note="감정 정리하고 싶은 날",
        rating=4.7, is_anchor_candidate=True, anchor_label="🧠 인사이드아웃",
    ),
    OttContent(
        id="d05", title="소울", runtime_min=100, is_series=False,
        genres=("애니메이션", "음악", "휴먼"), moods=("heal", "immerse"),
        creators=("피트 닥터", "픽사"), tone_tags=("잔잔함", "철학", "위로"),
        pairing_snack="재즈 틀어놓고 피자 한 조각", solo_note="삶의 속도를 늦추고 싶을 때",
        rating=4.6,
    ),
    OttContent(
        id="d06", title="업", runtime_min=96, is_series=False,
        genres=("애니메이션", "모험", "가족"), moods=("heal", "light"),
        creators=("피트 닥터", "픽사"), tone_tags=("따뜻함", "위로"),
        pairing_snack="초코 머핀", solo_note="첫 10분은 휴지 준비",
        rating=4.6,
    ),
    # ---------------------------------------------------------------- YouTube (free)
    OttContent(
        id="y01", title="핑계고", runtime_min=60, is_series=False,
        genres=("토크", "예능"), moods=("light", "heal"),
        creators=("유재석",), tone_tags=("수다", "잔잔함"),
        pairing_snack="김밥 한 줄", solo_note="밥 먹으며 틀어두기 좋은 토크",
        rating=4.4,
    ),
    OttContent(
        id="y02", title="숏박스 장기연애", runtime_min=15, is_series=False,
        genres=("코미디", "콩트"), moods=("light", "dopamine"),
        creators=("숏박스",), tone_tags=("빠른전개", "공감"),
        pairing_snack="요거트 한 컵", solo_note="15분 컷 공감 콩트",
        rating=4.3,
    ),
    OttContent(
        id="y03", title="EBS 다큐프라임", runtime_min=50, is_series=False,
        genres=("다큐", "교양"), moods=("immerse", "heal"),
        creators=("EBS",), tone_tags=("잔잔함", "철학"),
        pairing_snack="따뜻한 허브티", solo_note="혼자 배우는 50분",
        rating=4.3,
    ),
    OttContent(
        id="y04", title="백종원 PAIK'S CUISINE", runtime_min=20, is_series=False,
        genres=("요리", "교양"), moods=("light",),
        creators=("백종원",), tone_tags=("먹방", "실용"),
        pairing_snack="보면서 바로 만드는 계란볶음밥", solo_note="1인분 레시피 바로 따라하기",
        rating=4.2,
    ),
)

_PLATFORMS: dict[str, tuple[str, ...]] = {
    "n01": ("nf",), "n02": ("nf",), "n03": ("nf",), "n04": ("nf", "tv"),
    "n05": ("nf",), "n06": ("nf",), "n07": ("nf",),
    "t01": ("tv",), "t02": ("tv",), "t03": ("tv",), "t04": ("tv",), "t05": ("tv",),
    "c01": ("cp",), "c02": ("cp",), "c03": ("cp",), "c04": ("cp",), "c05": ("cp",),
    "d01": ("dp",), "d02": ("dp",), "d03": ("dp",), "d04": ("dp",), "d05": ("dp",), "d06": ("dp",),
    "y01": ("yt",), "y02": ("yt",), "y03": ("yt",), "y04": ("yt",),
}

OTT_AVAILABILITY: dict[str, OttAvailability] = {
    c.id: OttAvailability(
        content_id=c.id,
        platforms=_PLATFORMS[c.id],
        checked_at=CATALOG_CHECKED_AT,
        ttl_hours=48,
        search_url=search_url_for(c.title),
    )
    for c in OTT_CONTENTS
}

__all__ = ["CATALOG_CHECKED_AT", "OTT_AVAILABILITY", "OTT_CONTENTS"]
