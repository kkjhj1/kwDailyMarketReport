"""Fact-checked solo-friendly seasonal & weather-fallback curations for YOLO Bot (욜로봇).
Covers all 4 SoloArchetypes across 4 Seasons + Indoor Rainy/Severe Weather Fallbacks.
Every curation strictly enforces [INV-01] with verified `solo_tags` and `https://` URLs.
v2.0: every curation carries magazine details (hero photo, timeline, 1-won budget, secret tip, maps).
Hero/gallery photos are Wikimedia Commons 1280px thumbnails; curations without a verified
photo render a gradient+emoji hero in the web magazine instead.
Phase A: every seed carries an explicit `TimeSlot`, plus a QUICK_2H rotation pool of
indoor / at-home / neighborhood 2-hour courses.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any
from urllib.parse import quote

from yolo_brief.models import (
    ActivityMode,
    BudgetLine,
    GalleryImage,
    Season,
    SettingType,
    SoloArchetype,
    TimelineEntry,
    TimeSlot,
    WeatherClass,
    YoloCuration,
)


def _naver_search(query: str) -> str:
    """Naver Map search deep link (never the bare map home)."""
    return f"https://map.naver.com/p/search/{quote(query)}"


def _youtube_search(query: str) -> str:
    """YouTube search results for at-home follow-along content."""
    return f"https://www.youtube.com/results?search_query={quote(query)}"


def _web_search(query: str) -> str:
    """Naver web search results for event schedules, tickets, and products."""
    return f"https://search.naver.com/search.naver?query={quote(query)}"


def _coupang_search(query: str) -> str:
    """Product search results (uses Naver search to avoid mobile 403 blocks)."""
    return _web_search(query)


_BASE_SEED_CURATIONS: list[YoloCuration] = [
    # =========================================================================
    # 1. ACTIVE_CHALLENGER (액티브 챌린저: 땀·성취·스포츠) - 정규 사계절
    # =========================================================================
    YoloCuration(
        id="ACT-SPR-01",
        title="여의도 벚꽃 마라톤 10K & 하프 솔로 런",
        summary="벚꽃 터널을 가르며 달리는 봄 대표 마라톤. 참가자 85% 이상이 나홀로 러너로 눈치 제로.",
        season=Season.SPRING,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="여의도 한강공원",
        cost_or_duration="참가비 4만원 · 2시간",
        action_url=_web_search("여의도 벚꽃 마라톤 대회 일정"),
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER,),
        solo_tags=("#1인참가환영", "#개인물품보관", "#기록칩제공"),
        priority=120,
        emoji="🏃",
    ),
    YoloCuration(
        id="ACT-SPR-02",
        title="한강 잠실-팔당 솔로 자전거 라이딩 코스",
        summary="봄바람 맞으며 달리는 왕복 50km 한강 자전거길과 초계국수 1인 식사 코스.",
        season=Season.SPRING,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="광나루~팔당 자전거길",
        cost_or_duration="따릉이/자차 · 3시간",
        action_url="https://www.bikeseoul.com/",
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER,),
        solo_tags=("#1인라이딩", "#혼밥가능식당연계", "#자전거인증센터"),
        priority=110,
        emoji="🚴",
    ),
    YoloCuration(
        id="ACT-SUM-01",
        title="반포 한강 나이트런 7K & 무소음 DJ 러닝",
        summary="열대야를 뚫고 밤 강변을 달리는 시티 나이트런. 개인 페이스로 자유롭게 완주.",
        season=Season.SUMMER,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="반포 한강공원 달빛광장",
        cost_or_duration="무료/크루 · 90분",
        action_url="https://hangang.seoul.go.kr/",
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER,),
        solo_tags=("#1인합류자유", "#야간안전코스", "#짐보관라커"),
        priority=120,
        emoji="🌙",
    ),
    YoloCuration(
        id="ACT-SUM-02",
        title="양양 죽도해변 1인 서핑 입문 클래스",
        summary="강습생 대부분이 혼자 오는 양양 서핑 원데이 강습 + 프리서핑 3시간.",
        season=Season.SUMMER,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="강원 양양 죽도해변",
        cost_or_duration="6만 5천원 · 3시간",
        action_url=_naver_search("양양 죽도해변 서핑 강습"),
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER, SoloArchetype.ROAD_NOMAD),
        solo_tags=("#1인강습90%", "#슈트보드대여", "#개인샤워부스"),
        location_area_code="5100000000",
        priority=115,
        emoji="🏄",
    ),
    YoloCuration(
        id="ACT-AUT-01",
        title="가을 메이저 마라톤 10K/풀코스 완주 챌린지",
        summary="러너들의 성지 가을 도심 마라톤. 오직 내 호흡과 발걸음에만 집중하는 시간.",
        season=Season.AUTUMN,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="잠실종합운동장~서울 도심",
        cost_or_duration="참가비 5만원 · 2~4시간",
        action_url=_web_search("가을 마라톤 대회 일정 접수"),
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER,),
        solo_tags=("#1인접수", "#완주메달각인", "#페이서운영"),
        priority=130,
        emoji="🏅",
    ),
    YoloCuration(
        id="ACT-AUT-02",
        title="북한산 숨은벽 단풍 능선 나홀로 산행",
        summary="가을 단풍과 기암괴석이 어우러진 서울 최고 조망 코스. 대중교통 접근성 최고.",
        season=Season.AUTUMN,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="북한산국립공원 밤골탐방지원센터",
        cost_or_duration="무료 · 3시간 30분",
        action_url="https://www.knps.or.kr/",
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER,),
        solo_tags=("#나홀로등산", "#탐방로정비우수", "#하산후1인해장국"),
        priority=125,
        emoji="🏔️",
    ),
    YoloCuration(
        id="ACT-AUT-03",
        title="서울둘레길 불암산 단풍 트레일 솔로 하이킹",
        summary="지하철역에서 바로 시작해 스탬프를 모으며 걷는 가을 숲길. 완만한 능선이라 혼자서도 부담 제로.",
        season=Season.AUTUMN,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="서울둘레길 1코스 (당고개역~화랑대역)",
        cost_or_duration="무료 · 4시간",
        action_url="https://gil.seoul.go.kr/",
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER,),
        solo_tags=("#나홀로트레킹", "#스탬프투어", "#역세권출발"),
        priority=118,
        emoji="🍂",
    ),
    YoloCuration(
        id="ACT-WIN-01",
        title="덕유산 눈꽃 상고대 곤돌라 & 향적봉 설산 트레킹",
        summary="아이젠 신고 오르는 은빛 눈꽃 터널. 곤돌라 탑승으로 초보 솔로 등산객도 안전 완주.",
        season=Season.WINTER,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="전북 무주 덕유산",
        cost_or_duration="왕복 2만 2천원 · 2시간",
        action_url="https://www.mdysresort.com/",
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER, SoloArchetype.ROAD_NOMAD),
        solo_tags=("#1인곤돌라예약", "#아이젠대여", "#등산셔틀운영"),
         priority=120,
        emoji="❄️",
    ),

    # =========================================================================
    # 1-B. ACTIVE_CHALLENGER 실내 스마트 대체 (Rainy/Severe Weather Fallbacks)
    # =========================================================================
    YoloCuration(
        id="ACT-FB-01",
        title="성수 실내 볼더링 클라이밍 1인 일일 체험",
        summary="비·눈·미세먼지 걱정 없는 쾌적한 대형 실내 암장. 초보자 1:1/소수 강습 후 자유 풀이.",
        season=Season.ALL,
        weather_class=WeatherClass.RAIN,
        activity_mode=ActivityMode.INDOOR,
        location_name="성수 대형 클라이밍짐",
        cost_or_duration="3만원 · 90분 강습+자유",
        action_url=_naver_search("성수 클라이밍"),
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER,),
        solo_tags=("#1인예약", "#혼자참여환영", "#암벽화대여"),
        is_fallback=True,
        fallback_for="RAIN,SNOW,DUST,HEAT,COLD",
        priority=130,
        emoji="🧗",
    ),
    YoloCuration(
        id="ACT-FB-02",
        title="강남 도심 실내 스마트 트레드밀 인터벌 센터",
        summary="악천후에도 러닝 루틴을 지키는 실내 러닝 센터. 케이던스·심박 코칭 및 샤워실 완비.",
        season=Season.ALL,
        weather_class=WeatherClass.RAIN,
        activity_mode=ActivityMode.INDOOR,
        location_name="강남/신사 러닝스튜디오",
        cost_or_duration="1만 8천원 · 60분",
        action_url=_naver_search("신사 러닝스튜디오"),
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER,),
        solo_tags=("#1인이용가능", "#개인샤워부스", "#러닝화렌탈"),
        is_fallback=True,
        fallback_for="RAIN,SNOW,DUST,HEAT,COLD",
        priority=120,
        emoji="🏃",
    ),
    YoloCuration(
        id="ACT-FB-03",
        title="올림픽공원 실내 수영장 1인 자유수영 & 사우나 리커버리",
        summary="비 오는 날에도 레인 하나를 차지하고 내 페이스로 1km 완영. 자유수영은 원래 혼자 오는 곳.",
        season=Season.ALL,
        weather_class=WeatherClass.RAIN,
        activity_mode=ActivityMode.INDOOR,
        location_name="서울 송파구 올림픽수영장",
        cost_or_duration="자유수영 6천원 · 2시간",
        action_url=_naver_search("올림픽공원 올림픽수영장"),
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER,),
        solo_tags=("#1인자유수영", "#실내전천후", "#개인락커"),
        is_fallback=True,
        fallback_for="RAIN,SNOW,DUST,HEAT,COLD",
        priority=115,
        emoji="🏊",
    ),

    # =========================================================================
    # 2. URBAN_HIPSTER (어반 힙스터: 문화·전시·미식)
    # =========================================================================
    YoloCuration(
        id="URB-SPR-01",
        title="성수·한남 봄 시즌 브랜드 팝업 & 로스터리 투어",
        summary="감각적인 봄 신작 전시 팝업과 1인 바 테이블이 준비된 스페셜티 드립커피 바.",
        season=Season.SPRING,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.INDOOR,
        location_name="서울 성수동 연무장길",
        cost_or_duration="무료 입장 · 커피 7천원",
        action_url="https://korean.visitseoul.net/",
        archetypes=(SoloArchetype.URBAN_HIPSTER,),
        solo_tags=("#1인바테이블", "#네이버사전예약", "#혼커성지"),
        priority=120,
        emoji="☕",
    ),
    YoloCuration(
        id="URB-SUM-01",
        title="국립현대미술관 서울관 야간 개장 & 하이볼 바",
        summary="에어컨 빵빵한 미술관에서 조용히 현대미술을 감상하고 삼청동 1인 바에서 하이볼 한 잔.",
        season=Season.SUMMER,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="서울 종로구 삼청동",
        cost_or_duration="관람료 4천원 · 2시간",
        action_url="https://www.mmca.go.kr/",
        archetypes=(SoloArchetype.URBAN_HIPSTER,),
        solo_tags=("#혼전시최적", "#오디오가이드", "#1인바환영"),
        priority=125,
        emoji="🎨",
    ),
    YoloCuration(
        id="URB-AUT-01",
        title="덕수궁 석조전 야간 산책 & 서촌 바이닐 LP바",
        summary="가을밤 고궁의 정취를 혼자 만끽한 뒤, 신청곡을 틀어주는 서촌 LP바 바텐더석에서 위스키.",
        season=Season.AUTUMN,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.INDOOR,
        location_name="서울 중구 정동·서촌",
        cost_or_duration="입장 1천원 · 위스키 1.8만원",
        action_url="https://royal.khs.go.kr/",
        archetypes=(SoloArchetype.URBAN_HIPSTER,),
        solo_tags=("#1인석완비", "#혼술환영", "#대화없는조용한바"),
        priority=130,
        emoji="🥃",
    ),
    YoloCuration(
        id="URB-AUT-02",
        title="국립중앙박물관 '사유의 방' 반가사유상 명상 & 용산 1인 돈카츠",
        summary="어둡고 고요한 전시실에서 두 반가사유상과 마주하는 혼자만의 사색 시간. 관람 무료.",
        season=Season.AUTUMN,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.INDOOR,
        location_name="서울 용산구 국립중앙박물관",
        cost_or_duration="무료 관람 · 식사 1.3만원",
        action_url="https://www.museum.go.kr/",
        archetypes=(SoloArchetype.URBAN_HIPSTER,),
        solo_tags=("#혼전시최적", "#무료관람", "#1인카운터석"),
        priority=125,
        emoji="🗿",
    ),
    YoloCuration(
        id="URB-AUT-03",
        title="을지로 인쇄골목 레트로 산책 & 세운상가 루프탑 1인 하이볼",
        summary="오래된 공구상가 사이 숨은 카페와 전시를 탐색하고, 세운 옥상 데크에서 가을 노을 한 잔.",
        season=Season.AUTUMN,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.INDOOR,
        location_name="서울 중구 을지로·세운상가",
        cost_or_duration="하이볼 1.2만원 · 3시간",
        action_url="https://korean.visitseoul.net/",
        archetypes=(SoloArchetype.URBAN_HIPSTER,),
        solo_tags=("#혼술환영", "#1인바석", "#골목탐방"),
        priority=118,
        emoji="🏙️",
    ),
    YoloCuration(
        id="URB-WIN-01",
        title="더현대 서울 크리스마스 빌리지 & 독립영화관 시네마테크",
        summary="화려한 겨울 실내 마켓 구경 후, 독립영화 전용관에서 나홀로 엔딩 크레딧까지 감상.",
        season=Season.WINTER,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="여의도·광화문",
        cost_or_duration="영화 1만원 · 3시간",
        action_url=_naver_search("더현대 서울 인디스페이스"),
        archetypes=(SoloArchetype.URBAN_HIPSTER,),
        solo_tags=("#1인관람80%", "#실내복합문화", "#혼영명당"),
        priority=120,
        emoji="🎬",
    ),

    # =========================================================================
    # 3. ROAD_NOMAD (로드 노마드: 혼여·방랑·풍경) - 정규 사계절
    # =========================================================================
    YoloCuration(
        id="NOM-SPR-01",
        title="KTX 경주 당일치기 벚꽃 능선 & 황리단길 1인 정식",
        summary="서울역에서 2시간이면 도착하는 봄의 경주. 자전거 대여로 대릉원·보문호 솔로 투어.",
        season=Season.SPRING,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="경북 경주시 일원",
        cost_or_duration="KTX 왕복 10만원 · 당일",
        action_url="https://www.korail.com/",
        archetypes=(SoloArchetype.ROAD_NOMAD,),
        solo_tags=("#KTX창측1인석", "#혼밥난이도하", "#스쿠터자전거대여"),
        priority=125,
        emoji="🚄",
    ),
    YoloCuration(
        id="NOM-SUM-01",
        title="강릉 정동심곡 바다부채길 & 안목해변 혼커 여행",
        summary="KTX로 닿는 강릉에서 해안단구 절벽 위 바다부채길을 혼자 걷고, 안목해변 1인 창가석 카페에서 바다멍.",
        season=Season.SUMMER,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="강원 강릉 정동진·심곡항·안목해변",
        cost_or_duration="KTX+입장 8만원 · 당일",
        action_url=_naver_search("강릉 정동심곡 바다부채길"),
        archetypes=(SoloArchetype.ROAD_NOMAD,),
        solo_tags=("#나홀로해안트레킹", "#KTX창측1인석", "#초당순두부1인분"),
        location_area_code="5100000000",
        priority=120,
        emoji="🌊",
    ),
    YoloCuration(
        id="NOM-AUT-01",
        title="강원 영월·정선 가을 억새밭 민둥산 & 고택 북스테이",
        summary="은빛 억새가 물결치는 가을 산길과 조용한 시골 책방이 있는 1인 독채 스테이.",
        season=Season.AUTUMN,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="강원 정선·영월",
        cost_or_duration="기차+숙박 12만원 · 1박2일",
        action_url=_naver_search("민둥산 정선 북스테이"),
        archetypes=(SoloArchetype.ROAD_NOMAD,),
        solo_tags=("#1인스테이환영", "#조용한독서공간", "#역세권픽업"),
        location_area_code="5100000000",
        priority=130,
        emoji="🌾",
    ),
    YoloCuration(
        id="NOM-AUT-02",
        title="KTX 전주 당일치기 한옥마을 은행나무길 & 1인 비빔밥 정식",
        summary="노랗게 물든 전주향교 은행나무 아래 혼자 걷기. 1인 상차림이 기본인 비빔밥·콩나물국밥 성지.",
        season=Season.AUTUMN,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="전북 전주 한옥마을·전주향교",
        cost_or_duration="KTX 왕복 7만원 · 당일",
        action_url="https://www.letskorail.com/",
        archetypes=(SoloArchetype.ROAD_NOMAD,),
        solo_tags=("#KTX창측1인석", "#1인상차림기본", "#도보여행최적"),
        location_area_code="2900000000",
        priority=125,
        emoji="🍁",
    ),
    YoloCuration(
        id="NOM-AUT-03",
        title="ITX-청춘 가평 자라섬 가을 꽃정원 & 남이섬 단풍 산책",
        summary="용산역에서 1시간, 창가 좌석에 앉아 떠나는 가을 강변 기차여행. 섬 산책로는 혼자 걷기 좋은 평지.",
        season=Season.AUTUMN,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="경기 가평 자라섬·남이섬",
        cost_or_duration="열차+입장 4만원 · 당일",
        action_url="https://namisum.com/",
        archetypes=(SoloArchetype.ROAD_NOMAD,),
        solo_tags=("#ITX1인좌석", "#평지산책로", "#혼밥가능식당"),
        priority=118,
        emoji="🚃",
    ),
    YoloCuration(
        id="NOM-WIN-01",
        title="속초 겨울 바다 혼술 여행 & 설악 척산온천 휴양",
        summary="겨울 동해 파도 소리를 들으며 즐기는 오징어순대 1인 포장 & 뜨끈한 천연 온천욕.",
        season=Season.WINTER,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="강원 속초시",
        cost_or_duration="고속버스+온천 6만원 · 당일",
        action_url=_naver_search("설악 척산온천 속초중앙시장"),
        archetypes=(SoloArchetype.ROAD_NOMAD,),
        solo_tags=("#우등버스1인석", "#1인온천욕", "#중앙시장1인포장"),
        location_area_code="5100000000",
        priority=125,
        emoji="♨️",
    ),

    # =========================================================================
    # 3-B. ROAD_NOMAD 실내 스마트 대체 (Rainy/Severe Weather Fallbacks)
    # =========================================================================
    YoloCuration(
        id="NOM-FB-01",
        title="도심 프라이빗 1인 히노끼 스파 & 북카페 스테이",
        summary="악천후로 장거리 이동이 부담스러울 때 떠나는 도심 속 나홀로 온천·만화·북캉스 라운지.",
        season=Season.ALL,
        weather_class=WeatherClass.RAIN,
        activity_mode=ActivityMode.INDOOR,
        location_name="서울 용산·파주 북시티",
        cost_or_duration="2만 5천원 · 4시간",
        action_url=_naver_search("서울 1인 히노끼 스파 북카페"),
        archetypes=(SoloArchetype.ROAD_NOMAD,),
        solo_tags=("#1인릴렉스룸", "#실내전천후", "#혼밥레스토랑내장"),
        is_fallback=True,
        fallback_for="RAIN,SNOW,DUST,HEAT,COLD",
        priority=128,
        emoji="🛁",
    ),
    YoloCuration(
        id="NOM-FB-02",
        title="코엑스 아쿠아리움 수중 터널 사색 & 별마당 도서관",
        summary="비 오는 날 더 몽환적인 대형 수조 앞 물멍 코스와 지하철 직결 실내 문화 산책.",
        season=Season.ALL,
        weather_class=WeatherClass.RAIN,
        activity_mode=ActivityMode.INDOOR,
        location_name="서울 강남구 삼성동 코엑스",
        cost_or_duration="입장권 2만 8천원 · 3시간",
        action_url="https://www.coexaqua.com/",
        archetypes=(SoloArchetype.ROAD_NOMAD, SoloArchetype.URBAN_HIPSTER),
        solo_tags=("#1인모바일티켓", "#지하철직결실내", "#물멍명소"),
        is_fallback=True,
        fallback_for="RAIN,SNOW,DUST,HEAT,COLD",
        priority=120,
        emoji="🐠",
    ),
    YoloCuration(
        id="NOM-FB-03",
        title="KTX 대전 당일 빵지순례 & 대전시립미술관 실내 산책",
        summary="비가 와도 역에서 역으로. 대전역 성심당 1인 빵 쇼핑과 지하철로 닿는 미술관 실내 코스.",
        season=Season.ALL,
        weather_class=WeatherClass.RAIN,
        activity_mode=ActivityMode.INDOOR,
        location_name="대전 중구·서구 일원",
        cost_or_duration="KTX 왕복 4.7만원 · 당일",
        action_url="https://www.letskorail.com/",
        archetypes=(SoloArchetype.ROAD_NOMAD,),
        solo_tags=("#KTX창측1인석", "#역세권실내코스", "#1인빵쇼핑"),
        is_fallback=True,
        fallback_for="RAIN,SNOW,DUST,HEAT,COLD",
        location_area_code="3000000000",
        priority=115,
        emoji="🥐",
    ),

    # =========================================================================
    # 4. WELLNESS_DEEPDIVER (웰니스 딥다이버: 홈바·휴식·취향)
    # =========================================================================
    YoloCuration(
        id="WEL-SPR-01",
        title="봄맞이 반려식물 플랜테리어 & 제철 바질페스토 1인 파스타",
        summary="방구석에 초록 생기를 더하는 몬스테라 분갈이와 향긋한 봄 바질 1인 브런치 레시피.",
        season=Season.SPRING,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="나만의 홈 라운지",
        cost_or_duration="재료비 2만원 · 90분",
        action_url="https://www.10000recipe.com/",
        archetypes=(SoloArchetype.WELLNESS_DEEPDIVER,),
        solo_tags=("#홈쿡1인분", "#방구석힐링", "#플랜테리어"),
        priority=120,
        emoji="🌿",
    ),
    YoloCuration(
        id="WEL-SUM-01",
        title="에어컨 풀가동 홈바 진토닉 레시피 & 미스터리 스릴러 정주행",
        summary="생라임과 로즈마리를 띄운 시그니처 진토닉 한 잔과 밤새 몰입하는 OTT 명작 시리즈.",
        season=Season.SUMMER,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="나만의 홈 시네마",
        cost_or_duration="예산 1만 5천원 · 3시간",
        action_url="https://www.netflix.com/kr/",
        archetypes=(SoloArchetype.WELLNESS_DEEPDIVER,),
        solo_tags=("#홈바1인레시피", "#OTT정주행", "#타인방해0%"),
        priority=125,
        emoji="🍸",
    ),
    YoloCuration(
        id="WEL-AUT-01",
        title="가을밤 방구석 북캉스 & 1인 가성비 피노누아 와인 마리아주",
        summary="빗소리·재즈 플레이리스트를 배경으로 읽는 가을 장편소설과 하프보틀 와인·브리치즈.",
        season=Season.AUTUMN,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="나만의 서재·침실",
        cost_or_duration="예산 3만원 · 2시간",
        action_url="https://product.kyobobook.co.kr/",
        archetypes=(SoloArchetype.WELLNESS_DEEPDIVER,),
        solo_tags=("#하프보틀1인와인", "#북캉스", "#심야독서"),
        priority=130,
        emoji="🍷",
    ),
    YoloCuration(
        id="WEL-AUT-02",
        title="제철 군밤·꿀고구마 에어프라이어 디저트 & LP 재즈 홈카페",
        summary="가을 제철 밤과 고구마를 에어프라이어에 굽고, 따뜻한 라떼와 재즈 플레이리스트로 완성하는 1인 디저트 타임.",
        season=Season.AUTUMN,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="나만의 홈 카페",
        cost_or_duration="재료비 1.2만원 · 60분",
        action_url="https://www.10000recipe.com/",
        archetypes=(SoloArchetype.WELLNESS_DEEPDIVER,),
        solo_tags=("#홈쿡1인분", "#홈카페", "#제철간식"),
        priority=122,
        emoji="🌰",
    ),
    YoloCuration(
        id="WEL-AUT-03",
        title="환절기 리셋 홈 요가 30분 & 대추생강차 셀프 웰니스 루틴",
        summary="일교차 큰 가을, 무료 요가 영상을 따라 몸을 풀고 직접 달인 대추생강차로 마무리하는 셀프 케어.",
        season=Season.AUTUMN,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="나만의 홈 스튜디오",
        cost_or_duration="재료비 8천원 · 90분",
        action_url="https://www.youtube.com/results?search_query=%ED%99%88%EC%9A%94%EA%B0%80+30%EB%B6%84",
        archetypes=(SoloArchetype.WELLNESS_DEEPDIVER,),
        solo_tags=("#1인홈트", "#셀프케어", "#타인방해0%"),
        priority=118,
        emoji="🧘",
    ),
    YoloCuration(
        id="WEL-WIN-01",
        title="겨울 시트러스 아로마 반신욕 & 드립백 홈카페 명상",
        summary="따뜻한 유자·히노끼 입욕제로 피로를 녹이고 푹신한 침구 속에서 즐기는 연말 사색.",
        season=Season.WINTER,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="나만의 홈 스파",
        cost_or_duration="입욕제 1만원 · 90분",
        action_url=_web_search("유자 히노끼 입욕제 추천"),
        archetypes=(SoloArchetype.WELLNESS_DEEPDIVER,),
        solo_tags=("#1인홈스파", "#아로마테라피", "#완벽한휴식"),
        priority=125,
        emoji="🕯️",
    ),
]


# =========================================================================
# v2.0 Visual Magazine Details (hero photo · timeline · 1-won budget · secret · maps)
# =========================================================================
_WM_THUMB = "https://thumb.wikimedia.org/wikipedia/commons/thumb/"


def _wm(hash_path: str, file_name: str) -> str:
    """Wikimedia Commons 1280px thumbnail URL (`file_name` must already be URL-encoded)."""
    return f"{_WM_THUMB}{hash_path}/{file_name}/1280px-{file_name}"


def _yolo_asset(filename: str) -> str:
    """GitHub Pages hosted local YOLO hero asset URL."""
    return f"https://kkjhj1.github.io/kwDailyMarketReport/reports/assets/yolo/{filename}"


def _v2(
    *,
    hero: tuple[str, str] = ("", ""),
    gallery: tuple[tuple[str, str], ...] = (),
    timeline: tuple[tuple[str, str, str], ...] = (),
    budget: tuple[tuple[str, int, str], ...] = (),
    secret: str = "",
    map_query: str = "",
) -> dict[str, Any]:
    return {
        "hero_image_url": hero[0],
        "hero_image_alt": hero[1],
        "gallery_images": tuple(GalleryImage(url=u, alt=a) for u, a in gallery),
        "timeline": tuple(TimelineEntry(time=t, spot=s, desc=d) for t, s, d in timeline),
        "budget_breakdown": tuple(BudgetLine(item=i, cost_krw=c, category=cat) for i, c, cat in budget),
        "solo_secrets": secret,
        "map_naver_url": f"https://map.naver.com/p/search/{quote(map_query)}" if map_query else "",
        "map_kakao_url": f"https://map.kakao.com/?q={quote(map_query)}" if map_query else "",
    }


_V2_DETAILS: dict[str, dict[str, Any]] = {
    # --- ACTIVE_CHALLENGER ---
    "ACT-SPR-01": _v2(
        hero=(_wm("3/3f", "Cherry_Blossom_in_Yeouido_Park_-_panoramio.jpg"), "여의도공원 벚꽃길"),
        gallery=((_wm("2/2d", "Cherry_Blossom_in_Yeouido_Park_-_panoramio_%282%29.jpg"), "여의도 벚꽃 터널"),),
        timeline=(
            ("07:30", "여의나루역 물품보관소", "개인 짐 맡기고 기록칩 부착, 혼자 가볍게 동적 스트레칭"),
            ("08:30", "여의도 한강공원 출발선", "벚꽃 터널 구간에서 내 페이스 유지하며 10K 질주"),
            ("10:30", "여의도 국밥 골목", "완주 메달 걸고 1인 국밥으로 회복 식사"),
        ),
        budget=(
            ("대회 참가비 (10K)", 40000, "ticket"),
            ("지하철 왕복", 2800, "transport"),
            ("완주 후 1인 국밥", 10000, "food"),
        ),
        secret="출발 그룹 맨 뒤에서 시작하면 벚꽃 구간을 사진 찍으며 여유롭게 달릴 수 있어요.",
        map_query="여의도한강공원",
    ),
    "ACT-SPR-02": _v2(
        hero=(_wm("8/8c", "Bicycle_path_of_Han_River%2C_Seoul.JPG"), "한강 자전거길"),
        gallery=((_wm("4/4d", "Han_river_bike_path_-_panoramio.jpg"), "한강 강변 자전거 도로"),),
        timeline=(
            ("09:00", "광나루 자전거공원", "따릉이 대여 후 안전모 착용, 국토종주 인증수첩 챙기기"),
            ("10:30", "팔당대교 인증센터", "인증 도장 찍고 강변 벤치에서 물 한 모금"),
            ("11:30", "팔당 초계국수 거리", "혼자 들어가도 1인분 주문 OK, 시원한 초계국수"),
        ),
        budget=(
            ("따릉이 1일권 (2시간)", 3000, "transport"),
            ("초계국수 1인분", 9000, "food"),
            ("이온음료·생수", 3000, "food"),
        ),
        secret="오전 9시 이전에 출발하면 주말 라이더 정체 없이 팔당까지 쭉 달릴 수 있어요.",
        map_query="광나루한강공원 자전거공원",
    ),
    "ACT-SUM-01": _v2(
        hero=(_wm("b/bf", "Banpo_Bridge_Moonlight_Rainbow_Fountain_at_night_-_2023-08-14.jpg"), "반포대교 달빛무지개분수 야경"),
        gallery=((_wm("4/41", "Jamsu_Bridge_at_Night.jpg"), "잠수교 야경"),),
        timeline=(
            ("19:30", "반포 한강공원 달빛광장", "라커에 짐 보관, 무선 이어폰으로 무소음 DJ 채널 접속"),
            ("20:00", "반포~잠수교 강변", "분수 쇼를 보며 7K 나이트런, 혼자 리듬 타기"),
            ("21:30", "세빛섬 편의점 테라스", "땀 식히며 1인 라면 한 그릇"),
        ),
        budget=(
            ("러닝 참가 (크루 무료)", 0, "ticket"),
            ("물품 보관 라커", 2000, "etc"),
            ("편의점 라면·음료", 6000, "food"),
            ("지하철 왕복", 2800, "transport"),
        ),
        secret="분수 쇼 시간(20시 전후)에 맞춰 잠수교를 지나면 최고의 러닝 배경을 독차지해요.",
        map_query="반포한강공원 달빛광장",
    ),
    "ACT-SUM-02": _v2(
        hero=(
            _wm("7/77", "Hajodae_Beach%2C_Yangyang_%28%EC%96%91%EC%96%91_%ED%95%98%EC%A1%B0%EB%8C%80_%ED%95%B4%EC%88%98%EC%9A%95%EC%9E%A5%29_-_panoramio.jpg"),
            "양양 해변 풍경",
        ),
        timeline=(
            ("07:00", "동서울터미널", "양양행 고속버스 1인석 탑승, 가는 길에 한숨 자기"),
            ("10:00", "죽도해변 서핑숍", "슈트·보드 대여 후 지상 강습 30분"),
            ("10:30", "죽도해변 라인업", "강사 밀착 코칭으로 첫 테이크오프 도전"),
            ("13:30", "해변 앞 물회집", "1인 물회로 바다 마무리"),
        ),
        budget=(
            ("서핑 입문 강습 (슈트·보드 포함)", 65000, "ticket"),
            ("고속버스 왕복", 34000, "transport"),
            ("1인 물회", 15000, "food"),
        ),
        secret="강습 예약 시 '1인 참가'라고 남기면 같은 회차 솔로 수강생과 자연스럽게 팀을 짜줘요.",
        map_query="양양 죽도해변",
    ),
    "ACT-AUT-01": _v2(
        hero=(_wm("f/f3", "Korea-Seoul_International_Marathon-01.jpg"), "서울 마라톤 주자들"),
        gallery=((_wm("6/6b", "Korea-Seoul_International_Marathon-05.jpg"), "서울 도심 마라톤 코스"),),
        timeline=(
            ("06:30", "잠실종합운동장 집결지", "물품 보관 후 기록칩 확인, 혼자 워밍업 조깅"),
            ("08:00", "출발 그룹 대기", "페이서 풍선 뒤에 서서 목표 기록 맞추기"),
            ("11:00", "피니시 라인", "완주 메달 각인 부스에서 내 기록 새기기"),
            ("12:00", "잠실새내 해장국집", "1인 뼈해장국으로 회복"),
        ),
        budget=(
            ("대회 참가비", 50000, "ticket"),
            ("지하철 왕복", 2800, "transport"),
            ("완주 후 1인 해장국", 11000, "food"),
        ),
        secret="페이서 풍선을 따라가면 혼자서도 페이스 관리가 쉬워 첫 풀코스 완주율이 확 올라가요.",
        map_query="잠실종합운동장",
    ),
    "ACT-AUT-02": _v2(
        hero=(_wm("2/29", "Bukhansan_National_Park_in_autumn.jpg"), "가을 단풍 든 북한산국립공원"),
        gallery=(
            (
                _wm("d/d3", "Landscape_of_Bukhansan_with_colored_leaves_in_September_%28from_southern_side%29.jpg"),
                "단풍 든 북한산 능선",
            ),
        ),
        timeline=(
            ("08:00", "밤골탐방지원센터", "탐방로 안내도 확인, 스틱 길이 조절"),
            ("09:30", "숨은벽 능선 전망대", "단풍과 인수봉을 한눈에, 혼자만의 인증샷"),
            ("11:30", "하산 후 효자동 해장국집", "1인 해장국으로 따뜻하게 마무리"),
        ),
        budget=(
            ("버스 왕복", 2800, "transport"),
            ("김밥·간식", 5000, "food"),
            ("하산 후 1인 해장국", 10000, "food"),
        ),
        secret="평일 오전에 오르면 숨은벽 전망 바위를 몇 분간 혼자 차지할 수 있어요.",
        map_query="북한산 밤골탐방지원센터",
    ),
    "ACT-AUT-03": _v2(
        hero=(_wm("5/5b", "%EB%B6%88%EC%95%94%EC%82%B0%EC%84%B1_%28%EC%84%9C%EC%9A%B8%ED%8A%B9%EB%B3%84%EC%8B%9C_%EA%B8%B0%EB%85%90%EB%AC%BC%29.jpg"), "불암산 가을 숲길 능선"),
        timeline=(
            ("09:00", "당고개역 스탬프함", "서울둘레길 1코스 첫 스탬프 찍고 출발"),
            ("11:00", "불암산 둘레 숲길", "단풍 터널을 따라 완만한 흙길 하이킹"),
            ("13:00", "화랑대 철도공원", "옛 기차역 풍경 구경 후 1인 칼국수"),
        ),
        budget=(
            ("지하철 왕복", 2800, "transport"),
            ("보온병 차·간식", 4000, "food"),
            ("1인 칼국수", 9000, "food"),
        ),
        secret="서울둘레길 앱으로 스탬프를 모으면 완주 인증서를 받을 수 있어 혼자 걷는 동기부여가 돼요.",
        map_query="서울둘레길 당고개역",
    ),
    "ACT-WIN-01": _v2(
        hero=(_wm("6/67", "Korea-Snow_in_Mt._Deogyu-Stairway-01.jpg"), "눈 덮인 덕유산 계단길"),
        timeline=(
            ("07:00", "서울남부터미널", "무주행 버스 탑승"),
            ("10:30", "무주덕유산리조트 곤돌라", "1인 예약 곤돌라로 설천봉까지 단숨에"),
            ("11:00", "향적봉 상고대 능선", "아이젠 착용 후 은빛 눈꽃 터널 트레킹"),
            ("13:00", "리조트 푸드코트", "1인 산채비빔밥으로 몸 녹이기"),
        ),
        budget=(
            ("곤돌라 왕복", 22000, "ticket"),
            ("아이젠 대여", 5000, "etc"),
            ("버스 왕복", 40000, "transport"),
            ("1인 산채비빔밥", 12000, "food"),
        ),
        secret="곤돌라는 주말 오전에 매진되니 전날 온라인 1인 예약이 필수예요.",
        map_query="무주덕유산리조트 곤돌라",
    ),
    "ACT-FB-01": _v2(
        hero=(
            # 원본 폭이 1280px 미만이라 썸네일 대신 원본 URL 사용
            "https://upload.wikimedia.org/wikipedia/commons/7/75/"
            "Bouldering_wall_%28Luch_Climbing_Gym%29_in_Saint-Petersburg%2C_Russia.jpg",
            "실내 볼더링 암벽",
        ),
        timeline=(
            ("14:00", "클라이밍짐 리셉션", "암벽화·초크 대여 후 안전 교육"),
            ("14:30", "초급 볼더링 존", "강사 1:1 무브 코칭으로 첫 문제 완등"),
            ("15:30", "자유 이용 시간", "혼자 색깔 난이도를 하나씩 정복"),
        ),
        budget=(
            ("원데이 강습 + 자유이용", 30000, "ticket"),
            ("암벽화·초크 대여", 5000, "etc"),
            ("프로틴 음료", 5000, "food"),
        ),
        secret="평일 낮 시간대는 강사 대 수강생 비율이 낮아 사실상 1:1 레슨이 돼요.",
        map_query="성수 클라이밍",
    ),
    "ACT-FB-02": _v2(
        hero=(
            _wm("0/01", "Young_man_running_on_treadmill_during_sports_training_in_a_gym.jpg"),
            "실내 트레드밀 러닝",
        ),
        timeline=(
            ("19:00", "러닝스튜디오 체크인", "러닝화 렌탈 후 심박계 연동"),
            ("19:10", "인터벌 세션", "코치 큐에 맞춰 혼자 집중하는 60분 인터벌"),
            ("20:10", "개인 샤워부스", "샤워 후 프로틴 쉐이크로 회복"),
        ),
        budget=(
            ("1회 이용권", 18000, "ticket"),
            ("프로틴 쉐이크", 6000, "food"),
        ),
        secret="첫 방문 시 케이던스 측정을 요청하면 내 러닝 자세 리포트를 무료로 받아볼 수 있어요.",
        map_query="신사 러닝스튜디오",
    ),
    "ACT-FB-03": _v2(
        hero=(_wm("9/91", "Starting_blocks_in_an_olympic_swimming_pool_with_lanes.jpg"), "실내 올림픽 규격 수영장 레인"),
        timeline=(
            ("10:00", "올림픽수영장 매표소", "자유수영 1회권 구매, 개인 락커 배정"),
            ("10:15", "자유수영 레인", "내 페이스로 1km 완영 도전"),
            ("11:30", "사우나·건식 휴게실", "근육 이완하며 리커버리"),
        ),
        budget=(
            ("자유수영 1회권", 6000, "ticket"),
            ("세면도구 소분 키트", 3000, "etc"),
            ("지하철 왕복", 2800, "transport"),
        ),
        secret="자유수영 시간표는 요일마다 달라요. 출발 전 홈페이지 시간표를 꼭 확인하세요.",
        map_query="올림픽수영장",
    ),
    # --- URBAN_HIPSTER ---
    "URB-SPR-01": _v2(
        hero=(_wm("a/a8", "Flowery_cafe_in_Seongsu-dong.jpg"), "성수동 꽃 카페"),
        gallery=((_wm("0/0c", "Cafe_storefront_in_Seongsu-dong.jpg"), "성수동 카페 외관"),),
        timeline=(
            ("13:00", "성수역 3번 출구", "연무장길 팝업 스토어 지도 확인"),
            ("13:30", "브랜드 팝업 스토어", "네이버 사전예약으로 대기 없이 입장"),
            ("15:00", "스페셜티 로스터리", "1인 바 테이블에서 핸드드립 시음"),
        ),
        budget=(
            ("팝업 입장", 0, "ticket"),
            ("핸드드립 커피", 7000, "food"),
            ("디저트", 6500, "food"),
            ("지하철 왕복", 2800, "transport"),
        ),
        secret="팝업은 평일 오픈 직후 30분이 가장 한산해 굿즈 재고도 넉넉해요.",
        map_query="성수동 연무장길",
    ),
    "URB-SUM-01": _v2(
        hero=(_wm("a/a9", "MMCA_Seoul.jpg"), "국립현대미술관 서울관"),
        gallery=((_wm("3/30", "MMCA_Seoul_2016.jpg"), "국립현대미술관 서울관 마당"),),
        timeline=(
            ("18:00", "국립현대미술관 서울관", "야간 개장 시간 입장, 오디오 가이드 대여"),
            ("20:00", "삼청동 골목", "한옥 사이 저녁 산책"),
            ("20:30", "삼청동 1인 바", "바 카운터에서 하이볼 한 잔"),
        ),
        budget=(
            ("전시 관람료", 4000, "ticket"),
            ("하이볼 1잔", 12000, "food"),
            ("버스", 1500, "transport"),
        ),
        secret="수·토 야간 개장 시간에는 관람객이 적어 대형 설치작품을 혼자 감상하기 좋아요.",
        map_query="국립현대미술관 서울관",
    ),
    "URB-AUT-01": _v2(
        hero=(_wm("3/35", "Seokjojeon.jpg"), "덕수궁 석조전"),
        gallery=((_wm("f/f6", "Seokjojeon_of_Deoksugung_palace.jpg"), "덕수궁 석조전 정원"),),
        timeline=(
            ("18:30", "덕수궁 대한문", "야간 관람 입장, 돌담길 따라 석조전으로"),
            ("19:30", "정동길", "가을 은행잎 깔린 길을 혼자 산책"),
            ("20:30", "서촌 바이닐 LP바", "바텐더석에서 신청곡 한 장과 위스키"),
        ),
        budget=(
            ("덕수궁 입장료", 1000, "ticket"),
            ("위스키 1잔", 18000, "food"),
            ("하우스 안주", 8000, "food"),
        ),
        secret="LP바 신청곡은 종이에 적어 내는 곳이 많아요. 대화 없이도 취향을 나눌 수 있는 방법.",
        map_query="덕수궁",
    ),
    "URB-AUT-02": _v2(
        hero=(_yolo_asset("URB-AUT-02.jpg"), "국립중앙박물관 사유의 방 사색 공간"),
        timeline=(
            ("10:00", "국립중앙박물관 상설전시관", "2층 '사유의 방'으로 직행"),
            ("10:30", "사유의 방", "어둠 속 두 반가사유상 앞에서 20분 멍때리기"),
            ("12:00", "이촌동 돈카츠집", "1인 카운터석에서 로스카츠"),
        ),
        budget=(
            ("상설전시 관람", 0, "ticket"),
            ("1인 돈카츠", 13000, "food"),
            ("지하철", 1500, "transport"),
        ),
        secret="개관 직후 사유의 방은 거의 비어 있어 진짜 '혼자만의 사색'이 가능해요.",
        map_query="국립중앙박물관",
    ),
    "URB-AUT-03": _v2(
        hero=(_wm("2/2c", "%EC%84%9C%EC%9A%B8_%EC%84%B8%EC%9A%B4%EC%83%81%EA%B0%80_%EB%AA%A8%EC%8A%B5.jpg"), "을지로 세운상가 전경"),
        timeline=(
            ("15:00", "을지로3가역", "인쇄골목 사이 숨은 카페·전시 탐색"),
            ("17:30", "세운상가 옥상 데크", "종묘 방향 가을 노을 감상"),
            ("18:30", "을지로 1인 바", "바 좌석에서 하이볼 한 잔과 노포 백반"),
        ),
        budget=(
            ("소규모 전시·굿즈", 5000, "ticket"),
            ("하이볼 1잔", 12000, "food"),
            ("노포 백반", 9000, "food"),
            ("지하철", 1500, "transport"),
        ),
        secret="세운상가 옥상은 일몰 30분 전에 도착해야 종묘 쪽 명당 벤치를 잡을 수 있어요.",
        map_query="세운상가",
    ),
    "URB-WIN-01": _v2(
        hero=(_wm("1/1f", "Christmas_Festival_at_Cheonggyecheon.jpg"), "청계천 크리스마스 축제 조명"),
        timeline=(
            ("14:00", "더현대 서울", "실내 크리스마스 빌리지 구경"),
            ("16:00", "광화문 독립영화관", "혼영 명당 좌석에서 엔딩 크레딧까지"),
            ("18:30", "청계천", "겨울 조명 길을 따라 혼자 산책"),
        ),
        budget=(
            ("독립영화 관람", 10000, "ticket"),
            ("핫초코", 6000, "food"),
            ("지하철", 1500, "transport"),
        ),
        secret="독립영화관은 평일 저녁 회차가 한산해 맨 뒷줄 가운데 '혼영 명당'을 쉽게 잡아요.",
        map_query="더현대 서울",
    ),
    # --- ROAD_NOMAD ---
    "NOM-SPR-01": _v2(
        hero=(
            _wm("d/d7", "Trees_surrounded_by_grassy_tumuli_at_sunset_in_Daereungwon_Tomb_Complex_of_Gyeongju_in_South_Korea.jpg"),
            "해 질 녘 경주 대릉원 고분",
        ),
        gallery=((_wm("9/94", "GyeongjuBurialMounds.JPG"), "경주 고분군"),),
        timeline=(
            ("08:00", "서울역", "KTX 창측 1인석으로 경주 출발"),
            ("10:30", "신경주역 앞 자전거 대여", "전기자전거로 보문호까지 벚꽃 라이딩"),
            ("13:00", "황리단길", "1인 쌈밥정식으로 점심"),
            ("15:00", "대릉원", "고분 사이 목련·벚꽃길 산책 후 귀경"),
        ),
        budget=(
            ("KTX 서울-경주 왕복", 98600, "transport"),
            ("자전거 대여 (3시간)", 9000, "transport"),
            ("1인 쌈밥정식", 15000, "food"),
        ),
        secret="대릉원 목련 포토스팟은 오전 이른 시간에 가야 줄 없이 혼자 사진을 남길 수 있어요.",
        map_query="경주 대릉원",
    ),
    "NOM-SUM-01": _v2(
        hero=(_wm("9/9a", "Beach_in_Gangneung_%2855439566654%29.jpg"), "강릉 해변"),
        timeline=(
            ("07:00", "서울역", "KTX 강릉행 창측 1인석"),
            ("09:30", "정동진 매표소", "정동심곡 바다부채길 입장 후 해안 데크길 편도 트레킹"),
            ("11:30", "심곡항", "항구 앞 1인 물회·순두부로 점심"),
            ("14:00", "안목해변 커피거리", "창가 1인석 카페에서 바다멍"),
            ("17:00", "강릉역", "귀경 열차 탑승"),
        ),
        budget=(
            ("KTX 서울-강릉 왕복", 55000, "transport"),
            ("바다부채길 입장료", 5000, "ticket"),
            ("1인 점심", 13000, "food"),
            ("안목 카페 음료", 7000, "food"),
            ("시내버스·택시", 6000, "transport"),
        ),
        secret="바다부채길은 강풍·높은 파도 때 통제되니 출발 전 운영 공지를 꼭 확인하고, 오전에 걸으면 역광 없이 바다색이 선명해요.",
        map_query="정동심곡 바다부채길",
    ),
    "NOM-AUT-01": _v2(
        hero=(_yolo_asset("NOM-AUT-01.jpg"), "정선 민둥산 가을 억새밭 능선"),
        timeline=(
            ("08:00", "청량리역", "민둥산역행 기차 1인석"),
            ("11:30", "민둥산 억새 능선", "은빛 억새밭을 따라 정상까지 하이킹"),
            ("15:00", "정선 곤드레밥집", "1인 곤드레밥 정식"),
            ("17:00", "고택 북스테이", "1인실 체크인 후 조용한 독서"),
        ),
        budget=(
            ("기차 왕복", 25000, "transport"),
            ("1인 북스테이 1박", 80000, "stay"),
            ("곤드레밥 정식", 12000, "food"),
            ("역 픽업·택시", 5000, "transport"),
        ),
        secret="민둥산 억새는 오후 역광 시간대에 은빛으로 가장 빛나요. 하산은 해 지기 1시간 전에.",
        map_query="민둥산",
    ),
    "NOM-AUT-02": _v2(
        hero=(_yolo_asset("NOM-AUT-02.jpg"), "전주향교 은행나무길과 한옥마을 가을"),
        timeline=(
            ("07:30", "용산역", "KTX 전주행 창측 1인석"),
            ("09:30", "전주 콩나물국밥집", "1인 상차림 국밥으로 아침"),
            ("11:00", "전주향교 은행나무길", "노란 은행잎 아래 혼자 걷기"),
            ("13:00", "한옥마을", "1인 비빔밥 정식 후 골목 산책"),
        ),
        budget=(
            ("KTX 용산-전주 왕복", 68000, "transport"),
            ("1인 비빔밥 정식", 15000, "food"),
            ("콩나물국밥", 8000, "food"),
            ("시내버스", 3000, "transport"),
        ),
        secret="전주향교 은행나무는 10월 말~11월 초 절정이에요. 오전 일찍 가야 한산해요.",
        map_query="전주향교",
    ),
    "NOM-AUT-03": _v2(
        hero=(_yolo_asset("NOM-AUT-03.jpg"), "가평 남이섬 가을 메타세쿼이아 단풍길"),
        timeline=(
            ("09:00", "용산역", "ITX-청춘 2층 창가 좌석으로 출발"),
            ("10:30", "자라섬", "가을 꽃정원 혼자 산책"),
            ("12:30", "남이섬", "배 타고 들어가 메타세쿼이아·단풍길 산책"),
            ("14:30", "남이섬 식당가", "1인 잣칼국수"),
        ),
        budget=(
            ("ITX-청춘 왕복", 14000, "transport"),
            ("남이섬 입장 (배 포함)", 16000, "ticket"),
            ("1인 잣칼국수", 10000, "food"),
        ),
        secret="ITX-청춘 2층 칸 좌석을 고르면 북한강 풍경을 더 높은 시야로 볼 수 있어요.",
        map_query="가평 자라섬",
    ),
    "NOM-WIN-01": _v2(
        hero=(_wm("e/e9", "Sokcho_Beach_20221209_003.jpg"), "겨울 속초해변"),
        gallery=((_wm("7/70", "Sokcho_Beach_20221209_011.jpg"), "속초해변의 겨울 바다"),),
        timeline=(
            ("08:00", "동서울터미널", "속초행 우등버스 1인석"),
            ("11:00", "속초해변", "겨울 파도 소리 들으며 해변 산책"),
            ("13:00", "속초관광수산시장", "오징어순대 1인 포장"),
            ("15:00", "척산온천", "뜨끈한 천연 온천욕 후 귀경"),
        ),
        budget=(
            ("고속버스 왕복", 40000, "transport"),
            ("척산온천 입욕", 10000, "ticket"),
            ("오징어순대 1인 포장", 12000, "food"),
            ("시내버스", 3000, "transport"),
        ),
        secret="우등버스 1열 단독 좌석(1인석)은 예매 오픈 직후 가장 먼저 매진돼요.",
        map_query="속초해수욕장",
    ),
    "NOM-FB-01": _v2(
        hero=("https://upload.wikimedia.org/wikipedia/commons/9/90/W%282010%29HINOKI-SOUKEN_O-bath.jpg", "편백나무 히노끼 탕 스파"),
        timeline=(
            ("13:00", "도심 히노끼 스파", "1인 릴렉스룸 체크인"),
            ("14:00", "히노끼 탕", "비 소리 들으며 반신욕"),
            ("15:30", "라운지 북카페", "만화·소설 골라 4시간 북캉스"),
        ),
        budget=(
            ("스파 이용권", 25000, "ticket"),
            ("북카페 음료", 7000, "food"),
            ("지하철 왕복", 2800, "transport"),
        ),
        secret="비 오는 평일 오후는 스파 이용객이 가장 적은 시간대예요.",
        map_query="파주 출판도시 북카페",
    ),
    "NOM-FB-02": _v2(
        hero=(_wm("f/fe", "Starfield_Library_COEX_20240218.jpg"), "코엑스 별마당 도서관"),
        gallery=((_wm("2/29", "Starfield_library_4.jpg"), "별마당 도서관 대형 서가"),),
        timeline=(
            ("11:00", "코엑스 아쿠아리움", "수중 터널에서 물멍"),
            ("13:00", "코엑스몰 식당가", "1인 라멘 카운터석"),
            ("14:00", "별마당 도서관", "대형 서가 앞에서 책 한 권과 사색"),
        ),
        budget=(
            ("아쿠아리움 입장권", 28000, "ticket"),
            ("1인 라멘", 11000, "food"),
            ("지하철 왕복", 2800, "transport"),
        ),
        secret="별마당 도서관 2층 난간 쪽 좌석은 서가 전체가 내려다보이는 숨은 명당이에요.",
        map_query="코엑스 아쿠아리움",
    ),
    "NOM-FB-03": _v2(
        hero=(_wm("2/20", "Daejeon_Museum_of_Art.jpg"), "대전시립미술관 외관"),
        timeline=(
            ("09:00", "서울역", "KTX 대전행 창측 1인석"),
            ("10:00", "대전역 성심당", "1인 빵 쇼핑 (튀김소보로·부추빵)"),
            ("12:00", "대전시립미술관", "지하철로 이동해 실내 전시 감상"),
            ("15:00", "대전역", "귀경 열차 탑승"),
        ),
        budget=(
            ("KTX 서울-대전 왕복", 47400, "transport"),
            ("성심당 빵 쇼핑", 15000, "food"),
            ("미술관 기획전 관람", 2000, "ticket"),
            ("대전 지하철", 2500, "transport"),
        ),
        secret="성심당 대전역점은 역사 안에 있어 비를 한 방울도 맞지 않고 빵지순례가 가능해요.",
        map_query="성심당 대전역점",
    ),
    # --- WELLNESS_DEEPDIVER (홈 코스: 지도 없음) ---
    "WEL-SPR-01": _v2(
        hero=(_yolo_asset("WEL-SPR-01.jpg"), "햇살 드는 베란다 몬스테라와 바질 파스타 브런치"),
        timeline=(
            ("10:00", "베란다", "몬스테라 분갈이와 잎 닦기"),
            ("11:30", "주방", "바질페스토 1인 파스타 만들기"),
            ("12:30", "창가 테이블", "초록 식물 옆에서 브런치"),
        ),
        budget=(
            ("소형 몬스테라 화분", 12000, "etc"),
            ("분갈이 흙", 3000, "etc"),
            ("바질·파스타 재료", 6000, "food"),
        ),
        secret="바질페스토는 한 번에 만들어 얼음틀에 소분 냉동하면 1인분씩 쓰기 좋아요.",
    ),
    "WEL-SUM-01": _v2(
        hero=(_yolo_asset("WEL-SUM-01.jpg"), "여름밤 라임 로즈마리 진토닉 홈바"),
        timeline=(
            ("21:00", "홈바", "진토닉 시그니처 한 잔 제조"),
            ("21:30", "소파", "미스터리 스릴러 시리즈 정주행 시작"),
        ),
        budget=(
            ("진 미니어처", 8000, "food"),
            ("토닉·라임·로즈마리", 7000, "food"),
            ("OTT (기존 구독)", 0, "etc"),
        ),
        secret="얼음은 큰 사각 얼음을 쓰면 천천히 녹아 마지막 한 모금까지 맛이 유지돼요.",
    ),
    "WEL-AUT-01": _v2(
        hero=(_yolo_asset("WEL-AUT-01.jpg"), "가을밤 재즈 조명 속 피노누아 와인과 소설"),
        timeline=(
            ("20:00", "서재", "재즈 플레이리스트 켜고 조명 낮추기"),
            ("20:30", "리딩 체어", "가을 장편소설과 하프보틀 피노누아"),
            ("22:00", "침실", "브리치즈 한 조각과 마지막 챕터"),
        ),
        budget=(
            ("하프보틀 피노누아", 22000, "food"),
            ("브리치즈", 8000, "food"),
        ),
        secret="하프보틀(375ml)은 혼자 한 번에 비우기 딱 좋은 양이라 남은 와인 걱정이 없어요.",
    ),
    "WEL-AUT-02": _v2(
        hero=(_yolo_asset("WEL-AUT-02.jpg"), "가을 창가 라떼와 따뜻한 군밤·꿀고구마"),
        timeline=(
            ("15:00", "주방", "밤에 칼집 내고 고구마와 함께 에어프라이어 투입"),
            ("15:40", "홈 카페", "라떼 내리고 LP 재즈 틀기"),
            ("16:00", "창가", "군밤·꿀고구마 디저트 타임"),
        ),
        budget=(
            ("생밤 1봉", 5000, "food"),
            ("꿀고구마", 5000, "food"),
            ("우유·원두", 2000, "food"),
        ),
        secret="밤은 칼집 낸 뒤 물에 10분 불렸다 200도 15분 구우면 껍질이 쉽게 까져요.",
    ),
    "WEL-AUT-03": _v2(
        hero=(_yolo_asset("WEL-AUT-03.jpg"), "아침 햇살 거실 요가 매트와 따뜻한 생강대추차"),
        timeline=(
            ("07:00", "거실 요가 매트", "무료 요가 영상 따라 30분 스트레칭"),
            ("08:00", "주방", "대추·생강 달여 차 만들기"),
            ("08:30", "창가", "따뜻한 차 한 잔과 저널링"),
        ),
        budget=(
            ("건대추", 4000, "food"),
            ("생강", 2000, "food"),
            ("꿀 소분", 2000, "food"),
        ),
        secret="대추생강차는 넉넉히 끓여 보온병에 담아두면 하루 종일 1인용으로 마실 수 있어요.",
    ),
    "WEL-WIN-01": _v2(
        hero=(_yolo_asset("WEL-WIN-01.jpg"), "겨울밤 유자 반신욕과 디카페인 드립커피"),
        timeline=(
            ("21:00", "욕실", "유자·히노끼 입욕제로 20분 반신욕"),
            ("21:40", "침실", "드립백 디카페인 커피 한 잔"),
            ("22:00", "침대", "푹신한 침구 속 연말 사색 노트"),
        ),
        budget=(
            ("유자 입욕제", 6000, "etc"),
            ("디카페인 드립백", 4000, "food"),
        ),
        secret="반신욕 물 온도는 38~40도, 20분 이내가 숙면에 가장 좋아요.",
    ),
}


# =========================================================================
# Phase A: explicit TimeSlot for every base seed (2시간 컷 / 반나절 / 하루·1박)
# =========================================================================
_Q2 = TimeSlot.QUICK_2H
_HALF = TimeSlot.HALF_DAY
_FULL = TimeSlot.FULL_OR_TRIP

_TIME_SLOTS: dict[str, TimeSlot] = {
    "ACT-SPR-01": _HALF, "ACT-SPR-02": _HALF, "ACT-SUM-01": _Q2, "ACT-SUM-02": _FULL,
    "ACT-AUT-01": _HALF, "ACT-AUT-02": _HALF, "ACT-AUT-03": _HALF, "ACT-WIN-01": _FULL,
    "ACT-FB-01": _Q2, "ACT-FB-02": _Q2, "ACT-FB-03": _Q2,
    "URB-SPR-01": _Q2, "URB-SUM-01": _Q2, "URB-AUT-01": _Q2, "URB-AUT-02": _Q2,
    "URB-AUT-03": _HALF, "URB-WIN-01": _HALF,
    "NOM-SPR-01": _FULL, "NOM-SUM-01": _FULL, "NOM-AUT-01": _FULL, "NOM-AUT-02": _FULL,
    "NOM-AUT-03": _FULL, "NOM-WIN-01": _FULL,
    "NOM-FB-01": _HALF, "NOM-FB-02": _HALF, "NOM-FB-03": _FULL,
    "WEL-SPR-01": _Q2, "WEL-SUM-01": _HALF, "WEL-AUT-01": _Q2, "WEL-AUT-02": _Q2,
    "WEL-AUT-03": _Q2, "WEL-WIN-01": _Q2,
}
assert set(_TIME_SLOTS) == {c.id for c in _BASE_SEED_CURATIONS}, "every base seed needs a TimeSlot"


# =========================================================================
# Phase A: QUICK_2H rotation pool (1인 실내·집콕·동네 2시간 컷 코스)
# =========================================================================
_QUICK_SEED_CURATIONS: list[YoloCuration] = [
    YoloCuration(
        id="ACT-Q2-01",
        title="동네 하천변 5K 솔로 런 & 10분 쿨다운 스트레칭",
        summary="집 앞 하천 산책로에서 혼자 페이스 조절하며 달리는 40분 루틴. 장비·예약 없이 바로 출발.",
        season=Season.ALL,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="우리 동네 하천 산책로",
        cost_or_duration="무료 · 60분",
        action_url=_naver_search("하천 산책로"),
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER,),
        solo_tags=("#1인러닝", "#예약불필요", "#동네코스"),
        priority=105,
        emoji="👟",
        time_slot=TimeSlot.QUICK_2H,
        **_v2(
            hero=(_wm("9/90", "Cheonggyecheon_stream_with_flowers_and_bridge_at_sunrise_near_Cheonggye_Plaza_in_Seoul.jpg"), "도심 하천 산책로 러닝 코스"),
            timeline=(
                ("07:00", "하천 산책로 입구", "동적 스트레칭 5분, 러닝 앱 켜고 목표 페이스 설정"),
                ("07:10", "하천 산책로", "2.5km 반환점까지 내 페이스로 왕복 5K"),
                ("07:45", "벤치 쉼터", "종아리·햄스트링 쿨다운 스트레칭 10분"),
            ),
            budget=(("이온음료", 2000, "food"),),
            secret="반환점을 다리 하나로 정해두면 매주 같은 코스로 기록 비교가 쉬워요.",
            map_query="하천 산책로",
        ),
    ),
    YoloCuration(
        id="ACT-Q2-02",
        title="구립 체육센터 헬스 일일권 & 인바디 체크",
        summary="저렴한 구립 체육센터 일일권으로 혼자 1시간 근력 루틴. 인바디로 내 몸 상태까지 기록.",
        season=Season.ALL,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="동네 구립 체육센터",
        cost_or_duration="일일권 5천원 · 90분",
        action_url=_naver_search("구립체육센터"),
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER,),
        solo_tags=("#1인일일권", "#개인락커", "#혼운환영"),
        priority=100,
        emoji="🏋️",
        time_slot=TimeSlot.QUICK_2H,
        **_v2(
            hero=(_wm("f/f1", "Colorful_dumbbells_of_various_sizes.jpg"), "실내 헬스장 덤벨 운동"),
            timeline=(
                ("19:00", "체육센터 안내데스크", "일일권 결제 후 락커 배정, 인바디 측정"),
                ("19:15", "웨이트존", "하체·등 위주 40분 서킷 루틴"),
                ("20:00", "샤워실", "샤워 후 단백질 음료로 마무리"),
            ),
            budget=(
                ("헬스 일일권", 5000, "ticket"),
                ("단백질 음료", 3000, "food"),
            ),
            secret="평일 19시 전이 가장 한산해서 기구 대기 없이 루틴을 끝낼 수 있어요.",
            map_query="구립체육센터",
        ),
    ),
    YoloCuration(
        id="ACT-Q2-03",
        title="실내 스피닝 원데이 클래스 45분 땀 폭발",
        summary="음악과 조명에 맞춰 혼자 페달만 밟으면 되는 실내 사이클. 1인 예약 기본, 대화 부담 제로.",
        season=Season.ALL,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="동네 스피닝 스튜디오",
        cost_or_duration="원데이 2만원 · 60분",
        action_url=_naver_search("스피닝 스튜디오"),
        archetypes=(SoloArchetype.ACTIVE_CHALLENGER,),
        solo_tags=("#1인예약", "#개인바이크", "#대화부담제로"),
        priority=98,
        emoji="🚲",
        time_slot=TimeSlot.QUICK_2H,
        **_v2(
            hero=(_wm("b/ba", "Exercise_bike_%282667274066%29.jpg"), "실내 사이클 스피닝 바이크"),
            timeline=(
                ("12:00", "스피닝 스튜디오", "클리트 슈즈 대여 후 안장 높이 세팅"),
                ("12:10", "바이크 존", "45분 인터벌 라이딩, 내 강도로 조절"),
                ("13:00", "근처 샐러드 가게", "1인 샐러드로 점심 마무리"),
            ),
            budget=(
                ("스피닝 원데이 클래스", 20000, "ticket"),
                ("1인 샐러드", 9000, "food"),
            ),
            secret="첫 방문이면 맨 뒷줄 바이크를 고르면 강사 시선 부담 없이 따라가기 좋아요.",
            map_query="스피닝 스튜디오",
        ),
    ),
    YoloCuration(
        id="URB-Q2-01",
        title="국립중앙박물관 '사유의 방' 1시간 명상 관람",
        summary="반가사유상 두 점만 놓인 어두운 전시실에서 혼자 머무는 1시간. 무료 관람, 혼자일수록 더 깊다.",
        season=Season.ALL,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="서울 용산 국립중앙박물관",
        cost_or_duration="무료 관람 · 90분",
        action_url="https://www.museum.go.kr/",
        archetypes=(SoloArchetype.URBAN_HIPSTER,),
        solo_tags=("#1인관람최적", "#무료입장", "#조용한전시"),
        priority=110,
        emoji="🗿",
        time_slot=TimeSlot.QUICK_2H,
        **_v2(
            hero=(_wm("a/a5", "Gilt_Bronze_%22Pensive_Bodhisattva%2C%22_Three_Kingdoms_Period%2C_Late_6th_Century_1a.jpg"), "국립중앙박물관 반가사유상"),
            timeline=(
                ("14:00", "이촌역 박물관 연결통로", "지하 통로로 비 맞지 않고 입장"),
                ("14:10", "사유의 방", "벽면 벤치에 앉아 반가사유상 20분 바라보기"),
                ("15:00", "박물관 카페", "창가 1인석에서 관람 메모 정리"),
            ),
            budget=(
                ("지하철 왕복", 2800, "transport"),
                ("카페 음료", 5000, "food"),
            ),
            secret="평일 오후 늦게 가면 사유의 방을 거의 혼자 쓰는 시간이 생겨요.",
            map_query="국립중앙박물관",
        ),
    ),
    YoloCuration(
        id="URB-Q2-02",
        title="동네 독립서점 1시간 큐레이션 탐방 & 필사 한 페이지",
        summary="사장님 큐레이션 서가를 혼자 천천히 둘러보고 고른 책 한 페이지를 필사하는 조용한 루틴.",
        season=Season.ALL,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="우리 동네 독립서점",
        cost_or_duration="책 1.5만원 · 60분",
        action_url=_naver_search("독립서점"),
        archetypes=(SoloArchetype.URBAN_HIPSTER, SoloArchetype.WELLNESS_DEEPDIVER),
        solo_tags=("#1인방문환영", "#조용한공간", "#필사노트"),
        priority=104,
        emoji="📚",
        time_slot=TimeSlot.QUICK_2H,
        **_v2(
            hero=(_wm("f/f2", "Strand_Bookstore_shelves.jpg"), "독립서점 서가 큐레이션"),
            timeline=(
                ("16:00", "독립서점", "주인장 추천 매대부터 한 바퀴 둘러보기"),
                ("16:30", "서점 한켠 테이블", "고른 책의 첫 장을 필사 노트에 옮겨 적기"),
            ),
            budget=(("독립출판 책 1권", 15000, "etc"),),
            secret="계산할 때 '혼자 읽기 좋은 책'을 물어보면 사장님만의 숨은 추천이 나와요.",
            map_query="독립서점",
        ),
    ),
    YoloCuration(
        id="URB-Q2-03",
        title="LP 청음 카페 1인석에서 앨범 한 장 완청",
        summary="헤드폰 1인석에서 앨범 한 장을 처음부터 끝까지 듣는 90분. 혼자라서 완성되는 감상.",
        season=Season.ALL,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="동네 LP 청음 카페",
        cost_or_duration="음료 포함 1만원 · 90분",
        action_url=_naver_search("LP 카페"),
        archetypes=(SoloArchetype.URBAN_HIPSTER,),
        solo_tags=("#1인청음석", "#헤드폰완비", "#혼카페"),
        priority=102,
        emoji="🎧",
        time_slot=TimeSlot.QUICK_2H,
        **_v2(
            hero=(_wm("5/5f", "Enjoying_a_cozy_afternoon_with_coffee_and_vinyl_records_at_home.jpg"), "바이닐 LP 레코드와 커피 청음"),
            timeline=(
                ("20:00", "LP 카페 카운터", "음료 주문 후 오늘의 앨범 한 장 고르기"),
                ("20:10", "1인 청음석", "A면부터 B면까지 헤드폰으로 완청"),
                ("21:20", "카페 창가", "가장 좋았던 트랙을 메모에 기록"),
            ),
            budget=(("음료 포함 청음비", 10000, "ticket"),),
            secret="신청곡 메모지에 앨범명을 적어두면 다음 방문 때 사장님이 기억해줘요.",
            map_query="LP 카페",
        ),
    ),
    YoloCuration(
        id="NOM-Q2-01",
        title="서울로7017 노을 산책 & 서울역 1인 라멘",
        summary="고가 보행길 위에서 기찻길과 노을을 내려다보는 짧은 도심 여행. 끝은 1인석 라멘.",
        season=Season.ALL,
        weather_class=WeatherClass.CLEAR,
        activity_mode=ActivityMode.OUTDOOR,
        location_name="서울 중구 서울로7017",
        cost_or_duration="식사 1.2만원 · 90분",
        action_url=_naver_search("서울로7017"),
        archetypes=(SoloArchetype.ROAD_NOMAD,),
        solo_tags=("#혼자산책", "#1인석라멘", "#도심노을"),
        priority=103,
        emoji="🌇",
        time_slot=TimeSlot.QUICK_2H,
        **_v2(
            hero=(_wm("a/a5", "Seoul_Sunset_%28192602565%29.jpeg"), "서울 도심 노을 전경"),
            timeline=(
                ("17:30", "서울로7017 만리동 쪽 입구", "고가 보행길 따라 서울역 방향으로 천천히 걷기"),
                ("18:00", "서울역 철길 전망 구간", "기차가 오가는 노을 풍경 감상"),
                ("18:40", "서울역 인근 라멘집", "1인 카운터석에서 라멘 한 그릇"),
            ),
            budget=(
                ("지하철 왕복", 2800, "transport"),
                ("1인 라멘", 12000, "food"),
            ),
            secret="만리동 쪽에서 시작하면 노을을 등지지 않고 정면으로 보며 걸을 수 있어요.",
            map_query="서울로7017",
        ),
    ),
    YoloCuration(
        id="NOM-Q2-02",
        title="국립항공박물관 1인 비행 시뮬레이터 & 활주로 뷰",
        summary="비 오는 날에도 조종석에 앉아 떠나는 2시간 짜리 여행. 김포공항 활주로 전망까지.",
        season=Season.ALL,
        weather_class=WeatherClass.RAIN,
        activity_mode=ActivityMode.INDOOR,
        location_name="서울 강서구 국립항공박물관",
        cost_or_duration="체험 1만원 · 2시간",
        action_url="https://www.aviation.or.kr/",
        archetypes=(SoloArchetype.ROAD_NOMAD,),
        solo_tags=("#1인체험예약", "#실내전천후", "#여행대리만족"),
        is_fallback=True,
        fallback_for="RAIN,SNOW,DUST,HEAT,COLD",
        priority=108,
        emoji="🛫",
        time_slot=TimeSlot.QUICK_2H,
        **_v2(
            hero=(_wm("f/fe", "Grumman_TBM-3R_VR-23_over_Korea_1953.jpg"), "국립항공박물관 항공기 전시"),
            timeline=(
                ("13:00", "국립항공박물관 체험관", "사전 예약한 비행 시뮬레이터 1인 탑승"),
                ("13:40", "상설 전시관", "실물 항공기 사이를 혼자 천천히 관람"),
                ("14:30", "옥상 전망대", "김포공항 활주로 이착륙 바라보기"),
            ),
            budget=(
                ("시뮬레이터 체험", 10000, "ticket"),
                ("지하철 왕복", 2800, "transport"),
            ),
            secret="체험 예약은 온라인으로 미리 해두면 1인 슬롯을 놓치지 않아요.",
            map_query="국립항공박물관",
        ),
    ),
    YoloCuration(
        id="WEL-Q2-01",
        title="집에서 핸드드립 1인 홈카페 & 20분 파워냅",
        summary="원두 한 봉으로 내 취향 커피를 내리고, 짧은 낮잠으로 주말 에너지를 리셋하는 집콕 루틴.",
        season=Season.ALL,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="나만의 홈카페",
        cost_or_duration="원두 1.2만원 · 60분",
        action_url=_coupang_search("스페셜티 원두"),
        archetypes=(SoloArchetype.WELLNESS_DEEPDIVER,),
        solo_tags=("#1인홈카페", "#집콕루틴", "#파워냅"),
        priority=106,
        emoji="☕",
        time_slot=TimeSlot.QUICK_2H,
        **_v2(
            hero=(_yolo_asset("WEL-Q2-01.jpg"), "따뜻한 집콕 핸드드립 커피 홈카페"),
            timeline=(
                ("14:00", "주방", "원두 15g 분쇄, 93도 물로 3분 핸드드립"),
                ("14:20", "창가", "커피와 함께 좋아하는 플레이리스트 3곡"),
                ("14:40", "소파", "알람 20분 맞추고 파워냅"),
            ),
            budget=(("스페셜티 원두 200g", 12000, "food"),),
            secret="커피를 마시고 바로 20분 낮잠을 자면 깰 때쯤 카페인이 돌아 개운해요.",
        ),
    ),
    YoloCuration(
        id="WEL-Q2-02",
        title="동네 마사지숍 60분 발 리셋 & 따뜻한 차",
        summary="1인 예약이 기본인 동네 발마사지로 한 주의 피로를 푸는 1시간. 대화 없이 쉬기만 하면 끝.",
        season=Season.ALL,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        location_name="우리 동네 마사지숍",
        cost_or_duration="4만원 · 60분",
        action_url=_naver_search("발마사지"),
        archetypes=(SoloArchetype.WELLNESS_DEEPDIVER,),
        solo_tags=("#1인예약", "#대화없는휴식", "#개별룸"),
        priority=100,
        emoji="🦶",
        time_slot=TimeSlot.QUICK_2H,
        **_v2(
            hero=(_wm("6/6f", "Herbal_Tea_01.jpg"), "휴식 후 마시는 따뜻한 허브티"),
            timeline=(
                ("18:00", "마사지숍", "족욕 10분으로 발 온도 올리기"),
                ("18:10", "개별 베드", "발·종아리 50분 마사지, 조용히 눈 감기"),
                ("19:05", "대기 라운지", "따뜻한 보리차 한 잔으로 마무리"),
            ),
            budget=(("발 마사지 60분", 40000, "etc"),),
            secret="예약할 때 '대화 없이 쉬고 싶어요'라고 남기면 조용히 케어해 줘요.",
            map_query="발마사지",
        ),
    ),
]


def _home_seed(
    *,
    id: str,
    title: str,
    summary: str,
    archetype: SoloArchetype,
    emoji: str,
    time_slot: TimeSlot,
    cost_or_duration: str,
    budget: tuple[tuple[str, int, str], ...],
    tags: tuple[str, str, str],
    mbti: tuple[str, str, str],
    howto: tuple[str, str, str],
    checklist: tuple[str, str, str],
    timeline: tuple[tuple[str, str, str], ...],
    secret: str,
    action_url: str,
    hero: tuple[str, str] = ("", ""),
) -> YoloCuration:
    """Build a complete, explicitly HOME-scoped Phase C curation."""
    return YoloCuration(
        id=id,
        title=title,
        summary=summary,
        season=Season.ALL,
        weather_class=WeatherClass.ALL,
        activity_mode=ActivityMode.INDOOR,
        setting=SettingType.HOME,
        location_name="집 또는 내 방",
        cost_or_duration=cost_or_duration,
        action_url=action_url,
        archetypes=(archetype,),
        solo_tags=tags,
        priority=108,
        emoji=emoji,
        time_slot=time_slot,
        hero_image_url=hero[0],
        hero_image_alt=hero[1],
        timeline=tuple(TimelineEntry(time=t, spot=s, desc=d) for t, s, d in timeline),
        budget_breakdown=tuple(BudgetLine(item=i, cost_krw=c, category=cat) for i, c, cat in budget),
        solo_secrets=secret,
        mbti_tags=mbti,
        how_to_steps=howto,
        checklist=checklist,
    )


# =========================================================================
# Phase C: HOME-only solo hobbies, routines, and self-development (14)
# =========================================================================
_HOME_SEED_CURATIONS: list[YoloCuration] = [
    _home_seed(
        id="ACT-HOME-01", title="폼롤러 전신 근막이완 30분", summary="집에서 뭉친 전신을 순서대로 풀며 운동 후 회복하는 혼자만의 리커버리 루틴.",
        archetype=SoloArchetype.ACTIVE_CHALLENGER, emoji="🧘", time_slot=TimeSlot.QUICK_2H,
        cost_or_duration="무료 · 30분", budget=(("폼롤러", 0, "etc"),),
        tags=("#집콕운동", "#근막이완", "#1인루틴"), mbti=("ISTP", "ESTP", "ISTJ"),
        howto=("매트를 펴고 종아리·허벅지·등 순서로 압박 강도를 정한다", "부위마다 60초씩 천천히 굴리며 통증이 아닌 시원함을 기준으로 멈춘다", "물 한 컵을 마시고 호흡과 몸의 가벼움을 1~5점으로 기록한다"),
        checklist=("폼롤러", "요가 매트", "물 한 컵"),
        timeline=(("19:00", "거실", "가벼운 관절 워밍업"), ("19:05", "매트", "하체와 등 근막이완"), ("19:30", "창가", "수분 보충과 컨디션 기록")),
        secret="아픈 곳을 세게 누르기보다 숨을 길게 내쉴 때 압력을 조금만 더하면 다음 날 몸이 편해요.",
        action_url=_youtube_search("폼롤러 전신 근막이완 루틴"),
        hero=(_wm("1/17", "Foam_rolling.jpg"), "폼롤러 전신 근막이완 운동"),
    ),
    _home_seed(
        id="ACT-HOME-02", title="20분 타바타 맨몸 인터벌", summary="좁은 방 한 칸에서도 점프와 스쿼트로 짧고 선명하게 땀내는 홈 챌린지.",
        archetype=SoloArchetype.ACTIVE_CHALLENGER, emoji="🔥", time_slot=TimeSlot.QUICK_2H,
        cost_or_duration="무료 · 20분", budget=(("맨몸 운동", 0, "etc"),),
        tags=("#타바타", "#맨몸운동", "#20분챌린지"), mbti=("ESTP", "ENTJ", "ESFP"),
        howto=("타이머를 20초 운동·10초 휴식으로 맞추고 스쿼트부터 시작한다", "버피·마운틴클라이머·런지 세 종목을 네 라운드 반복한다", "호흡을 가라앉히며 오늘의 라운드 수와 몸 상태를 체크한다"),
        checklist=("운동복", "타이머", "물"),
        timeline=(("18:30", "거실", "관절 워밍업"), ("18:35", "운동 공간", "타바타 네 라운드"), ("18:50", "매트", "쿨다운과 기록")),
        secret="아랫집을 배려해야 한다면 점프 대신 까치발 버피로 바꿔도 심박수는 충분히 올라가요.",
        action_url=_youtube_search("20분 타바타 홈트"),
        hero=(_wm("3/30", "Kettlebell_workout.jpg"), "홈트레이닝 인터벌 운동"),
    ),
    _home_seed(
        id="ACT-HOME-03", title="1평 코어 플랭크 챌린지", summary="매트 한 장이면 충분한 코어 집중 루틴으로 내 기록을 조용히 갱신한다.",
        archetype=SoloArchetype.ACTIVE_CHALLENGER, emoji="💪", time_slot=TimeSlot.QUICK_2H,
        cost_or_duration="무료 · 25분", budget=(("맨몸 코어 루틴", 0, "etc"),),
        tags=("#코어챌린지", "#1평운동", "#기록갱신"), mbti=("ISTJ", "INTJ", "ESTJ"),
        howto=("팔꿈치 플랭크 자세에서 머리부터 발끝까지 일직선을 만든다", "사이드 플랭크와 데드버그를 번갈아 하며 세 세트를 진행한다", "기록 앱에 버틴 시간과 허리·어깨의 느낌을 남긴다"),
        checklist=("요가 매트", "스톱워치", "수건"),
        timeline=(("07:30", "방 한 칸", "코어 워밍업"), ("07:35", "매트", "플랭크와 데드버그"), ("07:55", "바닥", "호흡과 기록")),
        secret="시간보다 자세가 우선이에요. 허리가 꺾이는 순간 무릎을 대고 정확하게 이어가세요.",
        action_url=_youtube_search("플랭크 코어 챌린지"),
        hero=(_wm("4/40", "Woman_on_a_yoga_mat_next_to_a_window_doing_lower_back_exercises_-_50401795697.jpg"), "창가 요가 매트 위 코어 운동"),
    ),
    _home_seed(
        id="URB-HOME-01", title="오일파스텔 1인 홈드로잉", summary="좋아하는 색 세 가지만 골라 빈 종이를 작은 전시 공간으로 만드는 저녁 취미.",
        archetype=SoloArchetype.URBAN_HIPSTER, emoji="🎨", time_slot=TimeSlot.QUICK_2H,
        cost_or_duration="재료비 1만원 · 60분", budget=(("오일파스텔 세트", 10000, "etc"),),
        tags=("#홈드로잉", "#오일파스텔", "#혼자취미"), mbti=("INFP", "ISFP", "ENTP"),
        howto=("창가에 종이와 오일파스텔을 펼치고 오늘의 색 세 가지를 고른다", "큰 도형부터 겹쳐 칠한 뒤 손가락이나 티슈로 경계를 부드럽게 문지른다", "작품에 제목과 날짜를 적어 벽이나 앨범에 보관한다"),
        checklist=("오일파스텔", "두꺼운 종이", "티슈"),
        timeline=(("20:00", "책상", "색 세 가지 고르기"), ("20:10", "드로잉 자리", "큰 형태와 질감 표현"), ("20:50", "벽면", "제목을 붙여 전시")),
        secret="완성도를 올리려면 새 색을 계속 추가하기보다 처음 고른 세 색의 농도만 바꿔보세요.",
        action_url=_youtube_search("오일파스텔 드로잉 초보"),
        hero=(_wm("c/c0", "Oil_pastel_painting.jpg"), "오일파스텔 홈드로잉 작품"),
    ),
    _home_seed(
        id="URB-HOME-02", title="세계 미술관 온라인 투어 & 도슨트", summary="입장료 없이 세계 미술관을 골라 한 작품을 깊게 보는 집 안의 문화 산책.",
        archetype=SoloArchetype.URBAN_HIPSTER, emoji="🖼️", time_slot=TimeSlot.QUICK_2H,
        cost_or_duration="무료 · 45분", budget=(("온라인 미술관 투어", 0, "ticket"),),
        tags=("#온라인투어", "#무료문화생활", "#도슨트"), mbti=("INTJ", "INFJ", "INTP"),
        howto=("오늘 보고 싶은 도시와 미술관을 정하고 공식 온라인 컬렉션을 연다", "대표 작품 한 점을 확대해 도슨트 설명을 들으며 세부를 관찰한다", "작품에서 발견한 색·질감·질문을 한 줄씩 메모한다"),
        checklist=("이어폰", "노트", "따뜻한 음료"),
        timeline=(("21:00", "책상", "미술관과 전시 선택"), ("21:10", "모니터", "작품 감상과 도슨트"), ("21:40", "노트", "감상 세 줄 기록")),
        secret="작품을 여러 점 훑기보다 한 점을 10분 이상 확대해 보면 온라인 투어도 실제 관람처럼 깊어져요.",
        action_url=_youtube_search("온라인 미술관 투어 도슨트"),
        hero=(_wm("e/eb", "Peter_Paul_Rubens_-_The_Fall_of_Phaeton_%28National_Gallery_of_Art%29.jpg"), "세계 미술관 명화 컬렉션"),
    ),
    _home_seed(
        id="URB-HOME-03", title="독립·단편영화 방구석 큐레이션", summary="상영관 대신 집의 조명을 낮추고 오늘의 단편 세 편을 나만의 테마로 엮는다.",
        archetype=SoloArchetype.URBAN_HIPSTER, emoji="🎬", time_slot=TimeSlot.HALF_DAY,
        cost_or_duration="무료 · 90분", budget=(("공개 단편영화 감상", 0, "ticket"),),
        tags=("#단편영화", "#홈시네마", "#나만의큐레이션"), mbti=("INFJ", "INFP", "INTP"),
        howto=("공식 공개 플랫폼에서 한 가지 주제의 단편 세 편을 고른다", "휴대폰 알림을 끄고 작품마다 인상 깊은 장면 하나를 표시한다", "세 작품의 공통점과 다음에 볼 감독을 메모해 플레이리스트를 만든다"),
        checklist=("이어폰 또는 스피커", "간식", "감상 노트"),
        timeline=(("20:00", "거실", "상영작 세 편 선택"), ("20:10", "소파", "단편 감상"), ("21:40", "노트", "감독과 장면 기록")),
        secret="러닝타임이 짧은 작품부터 시작하면 마지막 영화까지 집중력이 살아 있어요.",
        action_url=_youtube_search("독립 단편영화"),
        hero=(_wm("8/89", "Film_projector_%28Cinema-vikonda%2C_Koryazhma%29.jpg"), "독립·단편영화 영사기 홈시네마"),
    ),
    _home_seed(
        id="URB-HOME-04", title="만년필 손글씨 필사", summary="좋아하는 문장 한 페이지를 천천히 옮겨 쓰며 화면에서 멀어지는 밤 루틴.",
        archetype=SoloArchetype.URBAN_HIPSTER, emoji="✒️", time_slot=TimeSlot.QUICK_2H,
        cost_or_duration="1만원 · 40분", budget=(("필사 노트와 잉크", 10000, "etc"),),
        tags=("#손글씨", "#필사", "#느린취미"), mbti=("ISFP", "INFJ", "ISTJ"),
        howto=("오늘 옮겨 쓸 문장과 만년필의 잉크 색을 고른다", "문장 사이 간격을 일정하게 두고 소리 내지 않고 한 줄씩 필사한다", "마지막 줄에 날짜와 오늘의 기분을 짧게 적는다"),
        checklist=("만년필", "필사 노트", "좋아하는 문장"),
        timeline=(("21:30", "책상", "잉크와 문장 고르기"), ("21:35", "노트", "한 페이지 필사"), ("22:05", "노트", "날짜와 감정 기록")),
        secret="처음부터 예쁜 글씨를 목표로 하지 말고 잉크가 종이에 스미는 속도를 느껴보세요.",
        action_url=_youtube_search("만년필 필사"),
        hero=(_wm("a/ab", "Writing_with_a_fountain_pen_%28Unsplash%29.jpg"), "만년필 손글씨 필사 노트"),
    ),
    _home_seed(
        id="NOM-HOME-01", title="방구석 세계여행 4K 다큐 + 야식 페어링", summary="떠나고 싶은 도시의 풍경과 그 지역의 한입 야식을 함께 즐기는 여행 전야.",
        archetype=SoloArchetype.ROAD_NOMAD, emoji="🌍", time_slot=TimeSlot.HALF_DAY,
        cost_or_duration="1만 5천원 · 90분", budget=(("세계여행 다큐 야식", 15000, "food"),),
        tags=("#방구석세계여행", "#4K다큐", "#야식페어링"), mbti=("INFP", "ISFP", "ENFP"),
        howto=("오늘 갈 도시를 고르고 4K 다큐와 그 지역 간식을 준비한다", "지도를 옆에 띄워 다큐 속 장소를 표시하며 천천히 감상한다", "가장 가고 싶은 장소와 실제 여행 때 할 일을 한 줄로 적는다"),
        checklist=("4K 화면", "지역 간식", "세계지도 앱"),
        timeline=(("19:30", "주방", "야식과 여행 도시 준비"), ("19:45", "거실", "다큐와 지도 감상"), ("21:15", "노트", "다음 여행 한 줄 계획")),
        secret="간식 포장지에 도시 이름을 써두면 다큐를 보는 동안 작은 여행 기념품처럼 남아요.",
        action_url=_youtube_search("4K 세계여행 다큐"),
        hero=(_wm("7/73", "Seoul_city_skyline_at_night_from_Namsan_Mountain_%2849174548523%29.jpg"), "밤 도시 스카이라인과 야경"),
    ),
    _home_seed(
        id="NOM-HOME-02", title="다음 혼여 1인 루트 지도 스크랩", summary="무료 지도와 사진만으로 다음 혼자 여행의 하루 동선을 미리 설계하는 놀이.",
        archetype=SoloArchetype.ROAD_NOMAD, emoji="🗺️", time_slot=TimeSlot.QUICK_2H,
        cost_or_duration="무료 · 60분", budget=(("온라인 지도 스크랩", 0, "etc"),),
        tags=("#혼여계획", "#루트스크랩", "#무료취미"), mbti=("INTJ", "INFP", "ISTP"),
        howto=("가고 싶은 도시의 역과 핵심 장소 세 곳을 지도에 저장한다", "도보·대중교통 시간을 확인해 아침부터 저녁까지 선으로 잇는다", "혼자 먹기 좋은 식당과 비상 플랜 하나를 추가해 저장한다"),
        checklist=("지도 앱", "여행 노트", "충전된 휴대폰"),
        timeline=(("10:00", "책상", "도시와 장소 고르기"), ("10:10", "지도 앱", "동선과 이동시간 확인"), ("10:50", "노트", "식사와 비상 플랜 저장")),
        secret="첫 장소와 마지막 장소를 기차역으로 고정하면 하루가 훨씬 현실적인 루트로 정리돼요.",
        action_url=_youtube_search("혼자 여행 루트 짜기"),
        hero=(_wm("2/23", "Turgot_map_Paris_KU_04.jpg"), "여행 루트 스크랩 지도"),
    ),
    _home_seed(
        id="NOM-HOME-03", title="가상 열차 드라이브 ASMR 홈카페", summary="창밖 풍경 영상과 열차 소리를 틀어 두고 집을 나서지 않는 느린 이동 시간.",
        archetype=SoloArchetype.ROAD_NOMAD, emoji="🚆", time_slot=TimeSlot.QUICK_2H,
        cost_or_duration="5천원 · 60분", budget=(("홈카페 음료와 간식", 5000, "food"),),
        tags=("#열차ASMR", "#홈카페", "#가상드라이브"), mbti=("ISFP", "INFP", "ISTP"),
        howto=("창가 자리를 만들고 열차 전면 영상과 주행 소리를 재생한다", "여행지에 어울리는 커피나 차를 내려 창밖 화면을 보며 마신다", "도착역에 도착하면 다음에 실제로 가고 싶은 이유를 메모한다"),
        checklist=("이어폰", "머그컵", "창가 자리"),
        timeline=(("15:00", "창가", "열차 영상과 음료 준비"), ("15:10", "의자", "가상 이동 감상"), ("16:00", "노트", "도착역 메모")),
        secret="영상의 이동 시간과 음료를 맞추면 집에서도 실제 출발 직전의 설렘이 생겨요.",
        action_url=_youtube_search("기차 창밖 풍경 ASMR"),
        hero=(_wm("3/31", "Train_window_of_the_West_Somerset_Railway_2025-07-27.jpg"), "기차 창밖 풍경 가상 드라이브"),
    ),
    _home_seed(
        id="WEL-HOME-01", title="원팬 15분 1인 파스타 요리", summary="설거지 부담을 줄이고 한 팬으로 완성하는 따뜻한 1인 저녁 셰프 타임.",
        archetype=SoloArchetype.WELLNESS_DEEPDIVER, emoji="🍝", time_slot=TimeSlot.QUICK_2H,
        cost_or_duration="8천원 · 30분", budget=(("파스타와 채소 재료", 8000, "food"),),
        tags=("#원팬요리", "#15분레시피", "#혼밥"), mbti=("ISFJ", "ISFP", "ISTJ"),
        howto=("팬 하나에 면·물·채소를 넣고 오늘의 소스를 고른다", "중불에서 면이 익을 때까지 저으며 간과 농도를 맞춘다", "좋아하는 접시에 담고 한 끼의 만족도를 기록한다"),
        checklist=("작은 팬", "파스타면", "채소와 소스"),
        timeline=(("18:30", "주방", "재료와 팬 준비"), ("18:35", "가스레인지", "원팬 조리"), ("18:50", "식탁", "천천히 식사")),
        secret="면수는 처음부터 다 붓지 말고 조금씩 더하면 소스가 자연스럽게 걸쭉해져요.",
        action_url=_youtube_search("원팬 파스타 1인분"),
        hero=(_wm("5/5b", "Spaghetti_with_meatballs_3.jpg"), "따뜻한 1인분 파스타 접시"),
    ),
    _home_seed(
        id="WEL-HOME-02", title="논알콜 1인 목테일 홈바", summary="술 없이도 잔과 향을 고르는 재미를 누리는 차분한 금요일 밤 홈바.",
        archetype=SoloArchetype.WELLNESS_DEEPDIVER, emoji="🍹", time_slot=TimeSlot.QUICK_2H,
        cost_or_duration="1만 2천원 · 40분", budget=(("과일·탄산수·허브", 12000, "food"),),
        tags=("#논알콜홈바", "#목테일", "#혼자마시는밤"), mbti=("INFP", "ISFJ", "INTP"),
        howto=("투명한 잔과 얼음, 과일·허브·탄산수를 취향대로 꺼낸다", "향을 먼저 맡고 색이 예쁜 순서로 재료를 겹쳐 목테일을 만든다", "완성한 잔의 이름을 붙이고 음악 한 곡을 끝까지 듣는다"),
        checklist=("긴 잔", "얼음", "과일과 허브"),
        timeline=(("20:00", "주방", "재료와 잔 세팅"), ("20:10", "홈바", "목테일 만들기"), ("20:25", "소파", "음악과 천천히 음미")),
        secret="탄산수는 마지막에 잔 벽을 타고 부으면 색 층이 남아 사진도 예쁘게 나와요.",
        action_url=_youtube_search("논알콜 목테일 만들기"),
        hero=(_wm("e/ec", "Elegant_cocktail_garnished_with_citrus_twist_presented_in_a_stylish_glass_on_a_wooden_bar.jpg"), "시트러스 가니시 논알콜 목테일"),
    ),
    _home_seed(
        id="WEL-HOME-03", title="무료 온라인 명강·영어/코딩 30분 자기계발", summary="비용 없이 오늘의 지식을 한 조각 쌓는 부담 없는 집중 학습 루틴.",
        archetype=SoloArchetype.WELLNESS_DEEPDIVER, emoji="💡", time_slot=TimeSlot.QUICK_2H,
        cost_or_duration="무료 · 30분", budget=(("무료 온라인 강의", 0, "ticket"),),
        tags=("#무료자기계발", "#영어공부", "#코딩학습"), mbti=("INTJ", "ISTJ", "INTP"),
        howto=("공식 무료 강의에서 오늘 끝낼 30분짜리 한 강의를 고른다", "25분 동안 영상을 보고 핵심 개념 세 줄을 손으로 적는다", "마지막 5분에 배운 내용을 내 일이나 다음 학습 목표에 연결한다"),
        checklist=("노트", "이어폰", "집중 타이머"),
        timeline=(("07:30", "책상", "강의와 목표 선택"), ("07:35", "노트북", "25분 집중 학습"), ("08:00", "노트", "핵심 세 줄 복습")),
        secret="강의 목록을 오래 고르는 시간이 공부보다 길어지지 않게 첫 번째 후보를 바로 재생하세요.",
        action_url=_youtube_search("K-MOOC 무료 강의"),
        hero=(_wm("b/b6", "Coffee_and_workspace_setup_on_a_desk_during_a_productive_morning_session.jpg"), "노트북과 커피가 있는 집중 학습 책상"),
    ),
    _home_seed(
        id="WEL-HOME-04", title="디지털 디톡스 60분 명상", summary="알림과 화면을 내려놓고 호흡·감각·침묵으로 하루의 속도를 낮추는 홈 루틴.",
        archetype=SoloArchetype.WELLNESS_DEEPDIVER, emoji="🌙", time_slot=TimeSlot.QUICK_2H,
        cost_or_duration="무료 · 60분", budget=(("명상 루틴", 0, "etc"),),
        tags=("#디지털디톡스", "#60분명상", "#홈루틴"), mbti=("INFJ", "ISFJ", "INFP"),
        howto=("휴대폰을 다른 방에 두고 조명을 낮춰 앉을 자리를 만든다", "10분 호흡·20분 바디스캔·20분 침묵·10분 기록 순서로 진행한다", "마지막에 지금 느끼는 감각 세 가지와 내일의 한 가지 의도를 적는다"),
        checklist=("타이머", "방석", "물 한 컵"),
        timeline=(("21:00", "거실", "휴대폰과 알림 내려놓기"), ("21:05", "방석", "호흡·바디스캔·침묵"), ("21:55", "노트", "감각과 내일의 의도 기록")),
        secret="명상이 잘되지 않아도 괜찮아요. 생각이 떠오른 횟수보다 다시 호흡으로 돌아온 횟수를 세어보세요.",
        action_url=_youtube_search("디지털 디톡스 명상 가이드"),
        hero=(_wm("d/db", "Heilig_Kreuz_Kerzenlabyrinth_15122012_02.JPG"), "고요한 촛불 명상 공간"),
    ),
]


def _pb(
    diff: int,
    social: str,
    pace: str,
    mbti: tuple[str, ...],
    howto: tuple[str, str, str],
    check: tuple[str, str, str],
) -> dict[str, Any]:
    return {
        "solo_difficulty": diff,
        "social_fit": social,
        "pace_fit": pace,
        "mbti_tags": mbti,
        "how_to_steps": howto,
        "checklist": check,
    }


_PHASE_B_DETAILS: dict[str, dict[str, Any]] = {
    # 1. ACTIVE_CHALLENGER
    "ACT-SPR-01": _pb(
        3, "E", "J", ("ESTP", "ENTJ", "ESFP"),
        ("대회 공식 사이트에서 10K 또는 하프 1인 참가 접수 및 배번호 수령", "출발 1시간 전 여의도 탈의·물품보관소에 짐 맡기고 워밍업", "내 페이스 그룹 풍선을 따라 달리고 완주 후 기록증·간식 수령"),
        ("배번호·기록칩", "러닝화·러닝벨트", "보관용 여벌 겉옷"),
    ),
    "ACT-SPR-02": _pb(
        2, "I", "P", ("ISTP", "ESTP", "ISFP"),
        ("광나루 자전거공원 또는 따릉이 대여소에서 안장 높이·브레이크 점검", "한강 남단·북단 자전거도로를 따라 팔당대교 인증센터까지 주행", "팔당 초계국수집 1인 테이블에서 점심 식사 후 복귀"),
        ("자전거 또는 따릉이 앱", "헬멧·장갑", "생수 500ml·선글라스"),
    ),
    "ACT-SUM-01": _pb(
        2, "E", "P", ("ESFP", "ESTP", "ENFP"),
        ("반포 한강공원 지하철역 물품보관함에 가방을 맡기고 가볍게 스트레칭", "러닝 앱을 켜고 잠수교~한남대교 야경 코스를 7K 페이스로 러닝", "달빛광장 계단에서 강바람 맞으며 쿨다운 및 무알콜 맥주 한 캔"),
        ("야간 반사 러닝복", "무선 이어폰", "물품보관함용 교통카드"),
    ),
    "ACT-SUM-02": _pb(
        4, "E", "J", ("ESTP", "ENFP", "ESFP"),
        ("양양 죽도해변 서핑샵에 '1인 입문 강습+렌탈 패키지' 사전 예약", "이론·모래사장 패들링 30분 교육 후 강사와 함께 입수해 테이크오프 연습", "남은 2시간 동안 혼자 파도를 타며 프리서핑 후 개인 부스 샤워"),
        ("수영복·래시가드", "선크림·세면도구", "방수팩·슬리퍼"),
    ),
    "ACT-AUT-01": _pb(
        4, "E", "J", ("ENTJ", "ESTJ", "ESTP"),
        ("사전 수령한 기록칩을 신발끈에 단단히 고정하고 출발 C~D그룹 대기", "전반 5km는 목표 페이스보다 10초 천천히 달리며 오버페이스 방지", "피니시 통과 후 메달 각인 부스에서 내 완주 기록 각인"),
        ("기록칩·배번호", "에너지젤 2개", "완주 후 갈아입을 상의"),
    ),
    "ACT-AUT-02": _pb(
        3, "I", "J", ("ISTP", "INTJ", "ISTJ"),
        ("구파발역에서 버스로 밤골탐방지원센터 하차 후 스틱·등산화 끈 조절", "숨은벽 능선 이정표를 따라 조망 바위까지 일정한 호흡으로 등반", "백운대 갈림길에서 하산 후 효자동 해장국집 1인석에서 식사"),
        ("접지력 좋은 등산화", "생수 1L·행동식", "바람막이 자켓"),
    ),
    "ACT-AUT-03": _pb(
        2, "I", "P", ("ISFP", "ISTJ", "INFP"),
        ("당고개역 3번 출구 앞 빨간 우체통 스탬프함에서 첫 스탬프 날인", "주황색 서울둘레길 리본만 따라 완만한 불암산 숲길 트레킹", "화랑대 철도공원 도착 후 종점 스탬프 찍고 인근 칼국수 1인 식사"),
        ("서울둘레길 스탬프북/앱", "트레킹화", "보온병·가벼운 간식"),
    ),
    "ACT-WIN-01": _pb(
        4, "I", "J", ("ISTP", "INTJ", "ESTJ"),
        ("진부역 도착 후 오대산 선재길 입구에서 아이젠과 스패츠 착용", "얼어붙은 계곡과 눈 덮인 전나무 숲 평지 트레킹 코스를 따라 산행", "월정사 찻집에서 따뜻한 전통차로 언 몸 녹이기"),
        ("등산용 아이젠·스패츠", "방한 장갑·핫팩", "보온병 따뜻한 물"),
    ),
    "ACT-FB-01": _pb(
        3, "I", "J", ("ISTP", "ESTP", "INTP"),
        ("편한 반팔·긴바지(또는 레깅스) 차림으로 방문해 '1인 일일체험+암벽화 대여' 신청", "강사에게 15분 기초 낙법과 홀드 색상 규칙 배우기", "가장 쉬운 초보 테이프(V0~V1) 문제부터 혼자 루트를 풀며 완등 도전"),
        ("움직임 편한 운동복", "양말(대여화 착용용)", "손톱깎이·개인 텀블러"),
    ),
    "ACT-FB-02": _pb(
        2, "I", "J", ("ENTJ", "ESTJ", "INTJ"),
        ("러닝스튜디오 앱에서 1인 트레드밀 슬롯과 러닝화 렌탈 예약", "워밍업 10분 후 화면 가이드에 맞춰 30분 고강도 인터벌 질주", "1인 독립 샤워부스에서 샤워 후 리커버리 라운지 휴식"),
        ("실내 러닝복", "스포츠 타월", "무선 이어폰"),
    ),
    "ACT-FB-03": _pb(
        2, "I", "P", ("ISTJ", "ISTP", "INTJ"),
        ("올림픽수영장 매표소 키오스크에서 '일일 자유수영 1인권' 발권", "초급·중급·상급 레인 중 내 속도에 맞는 레인에 들어가 50분 랩 스윔", "온수 샤워 및 체온유지실에서 근육 이완 후 귀가"),
        ("실내용 수영복·수경", "실리콘 수모(필수)", "세면도구·수건"),
    ),
    # 2. URBAN_HIPSTER
    "URB-SPR-01": _pb(
        1, "E", "P", ("ENFP", "ENTP", "ISFP"),
        ("성수역 3번 출구에서 시작해 연무장길 팝업스토어 현장 웨이팅 등록", "대기 시간 동안 인근 로스터리 카페 테라스 1인석에서 봄 시즌 커피 시음", "팝업 전시 관람 및 1인 굿즈 수령 후 서울숲 산책"),
        ("보조배터리", "가벼운 에코백", "선글라스"),
    ),
    "URB-SUM-01": _pb(
        1, "I", "J", ("INTJ", "INFJ", "INTP"),
        ("미술관 앱에서 1인 관람권 예매 및 오디오 도슨트 다운로드", "이어폰을 끼고 시원한 전시실을 내 속도대로 90분간 천천히 감상", "저녁엔 인근 독립영화관 심야 1인 좌석에서 영화 한 편 관람"),
        ("이어폰(오디오가이드용)", "얇은 가디건(냉방 대비)", "모바일 예매권"),
    ),
    "URB-AUT-01": _pb(
        3, "I", "P", ("INFJ", "INTJ", "INFP"),
        ("덕수궁 대한문에서 야간 관람 입장 후 석조전 정원 산책", "정동길을 거쳐 서촌 바이닐 LP바로 이동해 바텐더 카운터 1인석 착석", "위스키나 하이볼 1잔 주문 후 메모지에 듣고 싶은 LP 신청곡 작성"),
        ("신분증(LP바 입장용)", "가을 코트·자켓", "신청할 좋아하는 곡 제목 2개"),
    ),
    "URB-AUT-02": _pb(
        1, "I", "P", ("INTP", "INFJ", "INFP"),
        ("이촌역 지하 연결통로로 국립중앙박물관 상설전시관 무료 입장", "2층 '사유의 방' 어두운 통로를 지나 반가사유상 앞 벤치에서 20분 침묵 명상", "이촌동 1인 바 테이블 돈카츠 식당에서 조용히 식사"),
        ("무음 카메라/스마트폰", "작은 메모 수첩", "편한 단화"),
    ),
    "URB-AUT-03": _pb(
        2, "E", "P", ("ENTP", "ESTP", "ENFP"),
        ("을지로3가역 골목의 숨은 독립 갤러리와 레트로 인쇄소 골목 산책", "일몰 30분 전 세운상가 옥상 데크에 올라 종묘 방향 노을 감상", "인근 1인 바 좌석이 있는 하이볼 바에서 가볍게 혼술 한 잔"),
        ("필름카메라 또는 스마트폰", "가벼운 겉옷", "신분증"),
    ),
    "URB-WIN-01": _pb(
        2, "E", "J", ("ENFJ", "ESFJ", "ENTP"),
        ("더현대 서울 크리스마스 마켓 1인 사전예약 또는 현장 QR 대기 등록", "트리 포토존과 마켓 오너먼트 부스를 혼자 여유롭게 구경", "지하 푸드코트 1인 카운터에서 따뜻한 뱅쇼와 타파스 시식"),
        ("사전예약 확인 문자", "보조배터리", "코트 보관용 가벼운 차림"),
    ),
    # 3. ROAD_NOMAD
    "NOM-SPR-01": _pb(
        3, "I", "J", ("INFP", "ISFP", "INFJ"),
        ("코레일톡 앱에서 경주행 KTX 창측 1인석(또는 특실 1인 단독석) 예매", "경주역 도착 후 황리단길 대릉원 돌담길과 벚꽃 산책로 도보 투어", "1인 반상 한정식 식당에서 식사 후 저녁 KTX로 복귀"),
        ("코레일톡 승차권", "보조배터리", "편한 워킹화"),
    ),
    "NOM-SUM-01": _pb(
        3, "I", "J", ("INFP", "ENFP", "ISFP"),
        ("코레일톡에서 강릉행 KTX 창측 1인석 예매 후 바다부채길 당일 운영 공지 확인", "정동 또는 심곡 매표소에서 입장해 해안 데크길을 편도로 혼자 걷기", "안목해변 커피거리 1인 창가석 카페에서 휴식 후 귀경"),
        ("기차 승차권", "선글라스·모자", "미끄럼 방지 운동화"),
    ),
    "NOM-AUT-01": _pb(
        4, "I", "J", ("INFJ", "INFP", "INTJ"),
        ("청량리역에서 민둥산역행 열차 탑승 후 오후 역광 시간대에 맞춰 억새 능선 산행", "하산 후 정선 시장에서 1인 곤드레밥 정식 식사", "사전 예약한 1인 전용 고택 북스테이에 체크인해 심야 독서"),
        ("트레킹화·바람막이", "1박 세면도구", "읽고 싶었던 책 1권"),
    ),
    "NOM-AUT-02": _pb(
        3, "I", "J", ("ISFP", "INFP", "ESFP"),
        ("용산역에서 아침 KTX 창측 좌석으로 전주역 이동", "오전 일찍 전주향교 노란 은행나무길을 혼자 산책하며 사진 촬영", "1인 상차림이 기본인 콩나물국밥·비빔밥 맛집 투어 후 귀경"),
        ("KTX 왕복 승차권", "카메라/보조배터리", "가벼운 크로스백"),
    ),
    "NOM-AUT-03": _pb(
        2, "I", "P", ("ISFP", "INFP", "ENFP"),
        ("용산역 또는 청량리역에서 ITX-청춘 2층 창가 좌석 탑승 후 가평역 하차", "자라섬 가을 꽃정원과 남이섬 메타세쿼이아 단풍길을 평지 산책", "남이섬 내 1인 주문 가능한 잣칼국수 식사 후 귀경"),
        ("ITX-청춘 승차권", "편한 운동화", "가벼운 겉옷"),
    ),
    "NOM-WIN-01": _pb(
        3, "I", "J", ("ISTP", "INFP", "INFJ"),
        ("청량리역에서 태백행 열차 탑승해 설경 감상", "눈꽃 트레킹 또는 스파 리조트 1인 노천온천 입욕으로 피로 해소", "따뜻한 황태해장국 1인 식사 후 저녁 열차로 복귀"),
        ("방한화·장갑", "수영복(스파용)", "보조배터리"),
    ),
    "NOM-FB-01": _pb(
        2, "I", "P", ("INFP", "INTP", "ISFP"),
        ("고양·파주 대형 복합몰 북카페 라운지 또는 아쿠아리움 실내 입장", "비 오는 창밖을 보며 1인 리클라이너 좌석에서 여행 에세이 독서", "푸드홀 1인 철판요리 카운터에서 늦은 점심 식사"),
        ("교통카드/자차키", "에세이 도서 또는 태블릿", "이어폰"),
    ),
    "NOM-FB-02": _pb(
        2, "I", "J", ("ISFJ", "ISTJ", "INFJ"),
        ("도심 프리미엄 스파(씨메르/아쿠아필드 등) 1인 찜질·스파권 온라인 예매", "릴렉스룸 1인 리클라이너 베드에서 개인 모니터와 함께 반나절 휴식", "풋스파와 편백나무방에서 땀을 뺀 뒤 식혜와 구운 계란으로 마무리"),
        ("모바일 입장 바우처", "개인 세면도구", "편한 슬리퍼/양말"),
    ),
    "NOM-FB-03": _pb(
        3, "I", "J", ("INTJ", "INFJ", "ISTJ"),
        ("인천공항 자기부상열차 노선 인근 호텔 또는 공항 전망 라운지 방문", "통유리 너머 비 내리는 활주로와 이착륙하는 비행기를 보며 커피 한 잔", "공항 지하 1인 식사 전문 식당가에서 세계 미식 투어"),
        ("공항철도 교통카드", "노이즈캔슬링 헤드폰", "여권 느낌의 여행 노트"),
    ),
    # 4. WELLNESS_DEEPDIVER
    "WEL-SPR-01": _pb(
        1, "I", "P", ("ISFJ", "INFP", "ISFP"),
        ("동네 화원에서 키우기 쉬운 반려식물(몬스테라/테이블야자) 1포트와 토분 구매", "베란다나 창가 테이블에 분갈이 후 햇살이 드는 코너에 배치", "봄 제철 바질·방울토마토로 1인 콜드 파스타를 만들어 브런치"),
        ("분갈이용 작은 모종삽", "바질·파스타면", "좋아하는 플레이리스트"),
    ),
    "WEL-SUM-01": _pb(
        1, "I", "P", ("INTP", "ISTP", "INTJ"),
        ("에어컨을 24도로 맞추고 하이볼 글라스에 얼음과 위스키·탄산수·레몬 조각 세팅", "스마트폰을 방해금지 모드로 바꾸고 암막 커튼 닫기", "벼르고 있던 명작 미니시리즈 4부작을 끊김 없이 정주행"),
        ("하이볼용 얼음·레몬", "OTT 구독 계정", "가벼운 핑거푸드 안주"),
    ),
    "WEL-AUT-01": _pb(
        1, "I", "J", ("INFJ", "INTJ", "INFP"),
        ("방 조명을 스탠드 하나만 남기고 빗소리·재즈 배경음악 재생", "375ml 하프보틀 피노누아 와인을 오픈해 브리치즈·크래커와 세팅", "2시간 동안 스마트폰을 멀리 두고 장편소설 한 권에 몰입"),
        ("하프보틀 와인·오프너", "브리치즈·크래커", "가을 장편소설 1권"),
    ),
    "WEL-AUT-02": _pb(
        1, "I", "P", ("ISFP", "ISFJ", "INFP"),
        ("생밤에 열십자 칼집을 내어 물에 10분 불린 뒤 꿀고구마와 에어프라이어 200도 15분 조리", "드립 커피 또는 따뜻한 우유 라떼를 내려 창가 테이블에 세팅", "LP 재즈 채널을 틀어두고 갓 구운 군밤·고구마 디저트 타임"),
        ("생밤·꿀고구마", "에어프라이어 종이호일", "드립백·우유"),
    ),
    "WEL-AUT-03": _pb(
        1, "I", "J", ("ISFJ", "INFJ", "ISTJ"),
        ("거실에 요가 매트를 깔고 30분 모닝 스트레칭·호흡 루틴 따라 하기", "대추와 생강을 달여 따뜻한 한방차 한 잔 우리기", "몸이 이완된 상태에서 오늘의 감정과 컨디션을 5줄 일기로 기록"),
        ("요가 매트", "대추·생강차 티백/재료", "개인 저널 노트"),
    ),
    "WEL-WIN-01": _pb(
        1, "I", "J", ("ISTJ", "ISFJ", "INTJ"),
        ("욕조에 39도 따뜻한 물을 받고 유자 또는 히노끼 입욕제 투입", "욕실 조명을 낮추고 20분간 반신욕으로 체온과 혈액순환 회복", "보송한 타월로 닦은 뒤 디카페인 드립 커피와 함께 침대 속 휴식"),
        ("입욕제(배스밤/솔트)", "미온수 한 컵(수분보충)", "디카페인 드립백"),
    ),
    # 5. QUICK_2H Pool (10 items)
    "ACT-Q2-01": _pb(
        1, "I", "P", ("ISTP", "ESTP", "ISTJ"),
        ("러닝화를 신고 집 앞 하천 산책로 입구에서 5분간 발목·무릎 동적 스트레칭", "러닝 앱을 켜고 2.5km 반환점까지 대화 가능한 편안한 페이스로 왕복 5K 달리기", "벤치에서 이온음료를 마시며 10분간 종아리·햄스트링 쿨다운"),
        ("러닝화", "스마트폰/워치", "이온음료 또는 생수"),
    ),
    "ACT-Q2-02": _pb(
        2, "I", "P", ("ISTJ", "ESTJ", "ENTJ"),
        ("동네 구립 체육센터 일일권 키오스크에서 1인 헬스 일일권 발권", "탈의 후 인바디 기기에서 체성분 측정 및 결과지 출력", "대근육(하체·등·가슴) 위주로 45분간 집중 웨이트 후 샤워"),
        ("실내용 운동화(필수)", "운동복·개인 수건", "단백질 보충 음료"),
    ),
    "ACT-Q2-03": _pb(
        2, "E", "J", ("ESFP", "ESTP", "ENFJ"),
        ("스피닝 스튜디오 원데이 클래스를 예약하고 수업 15분 전 도착해 전용 슈즈 대여", "강사에게 초보자임을 알리고 뒷줄 바이크의 안장 높이를 내 골반 높이에 세팅", "신나는 비트와 암전 조명 속에서 눈치 보지 않고 45분간 페달링"),
        ("땀 흡수 잘되는 운동복", "생수 500ml 이상", "개인 스포츠 타월"),
    ),
    "URB-Q2-01": _pb(
        1, "I", "P", ("INTJ", "INFJ", "INTP"),
        ("이촌역 박물관 나들길을 통해 상설전시관으로 무료 입장", "다른 전시실을 건너뛰고 2층 '사유의 방'으로 바로 직행해 30분간 고요히 감상", "관람 후 박물관 거울못 산책로를 한 바퀴 걸으며 생각 정리"),
        ("편한 신발", "무음 설정 스마트폰", "작은 메모장"),
    ),
    "URB-Q2-02": _pb(
        1, "I", "P", ("INFP", "INFJ", "ISFP"),
        ("동네 독립서점에 들어가 사장님이 손글씨로 적어둔 추천 코너부터 천천히 구경", "마음에 와닿는 문장이 있는 독립출판물 1권 구매", "서점 한켠이나 인근 조용한 카페에서 첫 페이지를 필사 노트에 기록"),
        ("필사 노트와 펜", "독서용 안경", "에코백"),
    ),
    "URB-Q2-03": _pb(
        2, "I", "P", ("INTP", "INFP", "ISFP"),
        ("LP 청음 카페 카운터에서 음료를 주문하고 벽면 레코드 중 오늘의 앨범 1장 선택", "1인 전용 턴테이블·헤드폰 좌석에 앉아 바늘을 올리고 A면부터 B면까지 완청", "가장 좋았던 트랙 번호와 감상을 휴대폰 메모에 남기기"),
        ("읽을거리 한 권", "충전된 스마트폰", "여유로운 90분"),
    ),
    "NOM-Q2-01": _pb(
        1, "I", "P", ("ISFP", "INFP", "ENFP"),
        ("일몰 40분 전 만리동 광장 쪽에서 서울로7017 고가 산책로 진입", "서울역 기찻길 위로 넘어가는 붉은 노을을 감상하며 천천히 도보 이동", "서울역 인근 1인 바 좌석 라멘집에서 따뜻한 라멘 한 그릇으로 마무리"),
        ("편한 운동화", "가벼운 겉옷", "스마트폰 카메라"),
    ),
    "NOM-Q2-02": _pb(
        2, "I", "J", ("ISTP", "INTP", "ENFP"),
        ("국립항공박물관 홈페이지에서 1인 조종·관제 시뮬레이터 체험 슬롯 예약", "비 오는 날에도 쾌적한 실내 전시관에서 실물 항공기 역사 관람", "3층 야외/실내 전망대에서 김포공항 활주로 비행기 이착륙 감상"),
        ("사전 체험 예약 내역", "신분증", "지하철 교통카드"),
    ),
    "WEL-Q2-01": _pb(
        1, "I", "P", ("ISTJ", "INTJ", "ISFJ"),
        ("원두 15g을 갈아 92~94도 물로 3분간 천천히 핸드드립 커피 추출", "창가 의자에 앉아 좋아하는 음악 3곡을 들으며 커피 완음", "타이머를 정확히 20분 맞추고 소파나 침대에서 카페인 파워냅"),
        ("드립백 또는 원두·드리퍼", "가장 아끼는 머그컵", "안대 또는 담요"),
    ),
    "WEL-Q2-02": _pb(
        2, "I", "J", ("ISFJ", "ISTJ", "INFJ"),
        ("네이버 예약으로 동네 마사지숍 '1인 발·아로마 60분 코스' 예약 시 '조용한 휴식 희망' 체크", "따뜻한 아로마 족욕 10분으로 발 끝 온도를 높인 뒤 개별 베드에 눕기", "50분간 눈을 감고 종아리·발바닥 지압을 받으며 무념무상 휴식"),
        ("사전 예약 확인", "걷기 편한 양말/신발", "머리끈(긴 머리)"),
    ),
}


_PHASE_B_DETAILS.update(
    {
        c.id: _pb(
            2 if c.id.startswith(("ACT-", "NOM-")) else 1,
            "I",
            "P",
            tuple(c.mbti_tags),
            tuple(c.how_to_steps),  # type: ignore[arg-type]
            tuple(c.checklist),  # type: ignore[arg-type]
        )
        for c in _HOME_SEED_CURATIONS
    }
)


_RAW_CURATIONS: list[YoloCuration] = [
    replace(c, **_V2_DETAILS.get(c.id, {}), time_slot=_TIME_SLOTS[c.id])
    for c in _BASE_SEED_CURATIONS
] + _QUICK_SEED_CURATIONS + _HOME_SEED_CURATIONS

_SETTINGS: dict[str, SettingType] = {
    **{c.id: SettingType.OUTDOOR for c in _BASE_SEED_CURATIONS if c.id.startswith(("ACT-", "NOM-")) and "FB" not in c.id},
    **{c.id: SettingType.URBAN for c in _BASE_SEED_CURATIONS if c.id.startswith(("ACT-", "NOM-")) and "FB" in c.id},
    **{c.id: SettingType.URBAN for c in _BASE_SEED_CURATIONS if c.id.startswith("URB-")},
    **{c.id: SettingType.HOME for c in _BASE_SEED_CURATIONS if c.id.startswith("WEL-")},
    "ACT-Q2-01": SettingType.OUTDOOR,
    "ACT-Q2-02": SettingType.URBAN,
    "ACT-Q2-03": SettingType.URBAN,
    "URB-Q2-01": SettingType.URBAN,
    "URB-Q2-02": SettingType.URBAN,
    "URB-Q2-03": SettingType.URBAN,
    "NOM-Q2-01": SettingType.OUTDOOR,
    "NOM-Q2-02": SettingType.URBAN,
    "WEL-Q2-01": SettingType.HOME,
    "WEL-Q2-02": SettingType.URBAN,
    **{c.id: SettingType.HOME for c in _HOME_SEED_CURATIONS},
}
assert set(_SETTINGS) == {c.id for c in _RAW_CURATIONS}, "every seed needs an explicit SettingType"
assert set(_PHASE_B_DETAILS) == {c.id for c in _RAW_CURATIONS}, "every seed needs Phase B details"

def _win(valid_from: str, valid_until: str) -> dict[str, Any]:
    return {"valid_from": valid_from, "valid_until": valid_until}


def _temp(min_c: float | None = None, max_c: float | None = None) -> dict[str, Any]:
    return {"min_temp_c": min_c, "max_temp_c": max_c}


# 운영 기간(매년 반복 MM-DD) & 체감온도 적합 범위. 실내 코스는 제한하지 않아
# 모든 성향이 겨울/여름 x 0/15/30°C 에서 3개 이상 후보를 유지한다.
_WINDOW_TEMP_RULES: dict[str, dict[str, Any]] = {
    # 시즌 한정 이벤트
    "URB-WIN-01": _win("11-01", "12-31"),   # 더현대 크리스마스 빌리지
    "NOM-AUT-02": {**_win("10-20", "11-20"), **_temp(0.0, 28.0)},  # 전주향교 은행나무 절정기
    # 날씨 민감 야외 코스
    "ACT-SPR-01": _temp(0.0, 25.0),    # 마라톤
    "ACT-SPR-02": _temp(5.0, 28.0),    # 장거리 라이딩
    "ACT-SUM-01": _temp(None, 31.0),   # 나이트런
    "ACT-SUM-02": _temp(18.0, None),   # 서핑 입문
    "ACT-AUT-01": _temp(0.0, 25.0),    # 마라톤
    "ACT-AUT-02": _temp(-5.0, 28.0),   # 산행
    "ACT-AUT-03": _temp(-5.0, 28.0),   # 둘레길 하이킹
    "ACT-WIN-01": _temp(-15.0, 8.0),   # 설산 상고대 트레킹
    "ACT-Q2-01": _temp(-5.0, 30.0),    # 동네 5K 런
    "NOM-SPR-01": _temp(5.0, 30.0),    # 경주 자전거 투어
    "NOM-SUM-01": _temp(None, 32.0),   # 바다부채길 해안 트레킹
    "NOM-AUT-01": _temp(-3.0, 28.0),   # 민둥산 억새 산행
    "NOM-AUT-03": _temp(0.0, 30.0),    # 자라섬·남이섬 산책
    "NOM-WIN-01": _temp(-8.0, None),   # 속초 겨울바다
    "NOM-Q2-01": _temp(-5.0, 31.0),    # 서울로 노을 산책
}
assert set(_WINDOW_TEMP_RULES) <= {c.id for c in _RAW_CURATIONS}, "unknown curation id in window/temp rules"

SEED_CURATIONS: list[YoloCuration] = [
    replace(
        c,
        setting=_SETTINGS[c.id],
        **_PHASE_B_DETAILS[c.id],
        **_WINDOW_TEMP_RULES.get(c.id, {}),
    )
    for c in _RAW_CURATIONS
]
