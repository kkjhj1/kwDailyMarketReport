"""City catalog & free-text resolver for the Travel Pathfinder bot.

- CURATED: the verified `data/destinations_meta.json` cities (FlightEngine.destinations).
- FALLBACK: Korean-traveller favourite cities with conservative region-level defaults only.
  FALLBACK metadata never claims seasons, visa rules or hotel facts (DATA-01): every such field
  says "확인 필요" and the formatter suppresses savings/experience hooks for them.
- Unknown 3-letter codes are always rejected (no arbitrary IATA passthrough).
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass
from typing import Optional

from travel_brief.models import DestinationMeta

FALLBACK_CAUTION_NOTE = "계절 정보 확인 필요"
FALLBACK_VISA_INFO = "입국 조건 확인 필요"
FALLBACK_HOTEL_NAME = "시내 3성급 호텔 기준"
FALLBACK_HOTEL_FEATURES = "실시간 요금·재고 확인 필요"

# One-line experience hooks for CURATED cities only (shown as motivation, never for FALLBACK).
CURATED_EXPERIENCE_HOOKS: dict[str, str] = {
    "FUK": "하카타 야타이 포장마차 & 유후인 온천 당일치기",
    "NRT": "시부야 스카이 야경 & 츠키지 아침 스시",
    "KIX": "도톤보리 먹방 & 교토 당일치기",
    "DAD": "미케비치 산책 & 바나힐 골든브릿지",
    "CXR": "빈원더스 & 머드 스파 휴양",
    "BKK": "루프탑 바 야경 & 짜뚜짝 주말시장",
    "TPE": "스린 야시장 & 지우펀 홍등 골목",
    "GUM": "투몬비치 스노클링 & 면세 쇼핑",
    "DPS": "우붓 라이스테라스 & 짱구 선셋",
    "SIN": "마리나베이 야경 & 호커센터 미식",
}

# Conservative (non-zero) region profiles for FALLBACK cities.
_REGION_PROFILES: dict[str, dict] = {
    "JP": {"region": "동아시아", "baseline": 380000, "hotel": 120000, "meal": 65000,
           "airlines": ["제주항공", "진에어", "티웨이항공", "대한항공"]},
    "CN": {"region": "동아시아", "baseline": 360000, "hotel": 110000, "meal": 55000,
           "airlines": ["대한항공", "아시아나항공", "제주항공"]},
    "HKMO": {"region": "동아시아", "baseline": 420000, "hotel": 160000, "meal": 70000,
             "airlines": ["대한항공", "아시아나항공", "제주항공", "티웨이항공"]},
    "TW": {"region": "동아시아", "baseline": 380000, "hotel": 100000, "meal": 50000,
           "airlines": ["대한항공", "티웨이항공", "제주항공"]},
    "MN": {"region": "동아시아", "baseline": 550000, "hotel": 110000, "meal": 45000,
           "airlines": ["대한항공", "제주항공"]},
    "SEA": {"region": "동남아", "baseline": 480000, "hotel": 90000, "meal": 45000,
            "airlines": ["제주항공", "진에어", "티웨이항공", "대한항공"]},
    "PAC": {"region": "태평양", "baseline": 560000, "hotel": 220000, "meal": 90000,
            "airlines": ["제주항공", "티웨이항공", "아시아나항공"]},
    "HAWAII": {"region": "태평양", "baseline": 1200000, "hotel": 300000, "meal": 120000,
               "airlines": ["대한항공", "아시아나항공", "하와이안항공"]},
    "EU": {"region": "유럽", "baseline": 1500000, "hotel": 230000, "meal": 110000,
           "airlines": ["대한항공", "아시아나항공"]},
    "OCE": {"region": "오세아니아", "baseline": 1200000, "hotel": 210000, "meal": 100000,
            "airlines": ["대한항공", "제주항공"]},
    "NA": {"region": "북미", "baseline": 1450000, "hotel": 260000, "meal": 130000,
           "airlines": ["대한항공", "아시아나항공", "에어프레미아"]},
}
# NOTE: the profile key "SEA" above is the internal Southeast-Asia *budget profile* (legacy name kept intact).
# It is never a region code nor a city code: the UI region is `SEASIA`, and `SEA` as a city is Seattle.

# ----------------------------------------------------------------------
# 8 UI regions (strictly disjoint from IATA codes) and travel themes
# ----------------------------------------------------------------------
REGION_LABELS: dict[str, str] = {
    "JP": "🇯🇵 일본",
    "TWHK": "🏮 대만·홍콩",
    "CNMN": "🇨🇳 중국·몽골",
    "SEASIA": "🌴 동남아",
    "PAC": "🏝️ 괌·하와이",
    "OCE": "🦘 대양주",
    "NA": "🗽 북미",
    "EU": "🏰 유럽",
}
REGION_CODES: tuple[str, ...] = tuple(REGION_LABELS)
BRIEF_REGION_CHOICES: tuple[str, ...] = ("ALL",) + REGION_CODES
THEME_CODES: tuple[str, ...] = ("ALL", "RESORT", "CITY")
THEME_LABELS: dict[str, str] = {"ALL": "✨ 전체", "RESORT": "🏖️ 휴양", "CITY": "🏙️ 관광"}
CITY_THEMES = ("resort", "city", "both")

# code: (name, country, flag, profile, flight_hours, currency, aliases, region_code, theme)
# ICN nonstop destinations only. FALLBACK metadata stays conservative (DATA-01, see module docstring).
_FALLBACK_CITIES: dict[str, tuple[str, str, str, str, float, str, tuple[str, ...], str, str]] = {
    # --- JP 일본 ---
    "CTS": ("삿포로", "일본", "🇯🇵", "JP", 2.8, "JPY", ("신치토세", "홋카이도", "sapporo", "chitose"), "JP", "both"),
    "OKA": ("오키나와", "일본", "🇯🇵", "JP", 2.3, "JPY", ("나하", "okinawa", "naha"), "JP", "resort"),
    "NGO": ("나고야", "일본", "🇯🇵", "JP", 1.9, "JPY", ("주부", "nagoya"), "JP", "city"),
    "MYJ": ("마쓰야마", "일본", "🇯🇵", "JP", 1.6, "JPY", ("마츠야마", "matsuyama"), "JP", "city"),
    "KMJ": ("구마모토", "일본", "🇯🇵", "JP", 1.4, "JPY", ("kumamoto",), "JP", "city"),
    "KOJ": ("가고시마", "일본", "🇯🇵", "JP", 1.6, "JPY", ("kagoshima",), "JP", "both"),
    "OIT": ("오이타", "일본", "🇯🇵", "JP", 1.4, "JPY", ("벳푸", "oita", "beppu"), "JP", "both"),
    "HIJ": ("히로시마", "일본", "🇯🇵", "JP", 1.6, "JPY", ("hiroshima",), "JP", "city"),
    "TAK": ("다카마쓰", "일본", "🇯🇵", "JP", 1.6, "JPY", ("타카마쓰", "takamatsu"), "JP", "city"),
    "OKJ": ("오카야마", "일본", "🇯🇵", "JP", 1.6, "JPY", ("okayama",), "JP", "city"),
    "KMQ": ("고마쓰", "일본", "🇯🇵", "JP", 1.8, "JPY", ("가나자와", "komatsu", "kanazawa"), "JP", "city"),
    "FSZ": ("시즈오카", "일본", "🇯🇵", "JP", 2.0, "JPY", ("shizuoka",), "JP", "city"),
    "TOY": ("도야마", "일본", "🇯🇵", "JP", 1.9, "JPY", ("토야마", "toyama"), "JP", "city"),
    "SDJ": ("센다이", "일본", "🇯🇵", "JP", 2.2, "JPY", ("sendai",), "JP", "city"),
    "AOJ": ("아오모리", "일본", "🇯🇵", "JP", 2.4, "JPY", ("aomori",), "JP", "both"),
    "NGS": ("나가사키", "일본", "🇯🇵", "JP", 1.3, "JPY", ("nagasaki",), "JP", "city"),
    "KKJ": ("기타큐슈", "일본", "🇯🇵", "JP", 1.3, "JPY", ("키타큐슈", "kitakyushu"), "JP", "city"),
    "KIJ": ("니가타", "일본", "🇯🇵", "JP", 2.0, "JPY", ("niigata",), "JP", "city"),
    "ISG": ("이시가키", "일본", "🇯🇵", "JP", 2.8, "JPY", ("ishigaki",), "JP", "resort"),
    # --- TWHK 대만·홍콩 ---
    "HKG": ("홍콩", "홍콩", "🇭🇰", "HKMO", 3.8, "HKD", ("hongkong",), "TWHK", "city"),
    "MFM": ("마카오", "마카오", "🇲🇴", "HKMO", 3.7, "MOP", ("macau", "macao"), "TWHK", "city"),
    "KHH": ("가오슝", "대만", "🇹🇼", "TW", 2.8, "TWD", ("까오슝", "kaohsiung"), "TWHK", "city"),
    "RMQ": ("타이중", "대만", "🇹🇼", "TW", 2.6, "TWD", ("taichung",), "TWHK", "city"),
    # --- CNMN 중국·몽골 ---
    "TAO": ("칭다오", "중국", "🇨🇳", "CN", 1.6, "CNY", ("청도", "qingdao"), "CNMN", "city"),
    "PVG": ("상하이", "중국", "🇨🇳", "CN", 2.0, "CNY", ("상해", "푸둥", "shanghai"), "CNMN", "city"),
    "PEK": ("베이징", "중국", "🇨🇳", "CN", 2.3, "CNY", ("북경", "beijing"), "CNMN", "city"),
    "ULN": ("울란바토르", "몽골", "🇲🇳", "MN", 3.5, "MNT", ("몽골", "ulaanbaatar"), "CNMN", "both"),
    "SHE": ("선양", "중국", "🇨🇳", "CN", 1.8, "CNY", ("심양", "shenyang"), "CNMN", "city"),
    "DLC": ("다롄", "중국", "🇨🇳", "CN", 1.4, "CNY", ("대련", "dalian"), "CNMN", "city"),
    "YNJ": ("옌지", "중국", "🇨🇳", "CN", 2.0, "CNY", ("연길", "백두산", "yanji"), "CNMN", "both"),
    "CAN": ("광저우", "중국", "🇨🇳", "CN", 3.8, "CNY", ("guangzhou",), "CNMN", "city"),
    "SZX": ("선전", "중국", "🇨🇳", "CN", 3.8, "CNY", ("심천", "shenzhen"), "CNMN", "city"),
    "TFU": ("청두", "중국", "🇨🇳", "CN", 4.2, "CNY", ("성도", "chengdu"), "CNMN", "city"),
    "CKG": ("충칭", "중국", "🇨🇳", "CN", 3.9, "CNY", ("중경", "chongqing"), "CNMN", "city"),
    "XIY": ("시안", "중국", "🇨🇳", "CN", 3.1, "CNY", ("서안", "xian"), "CNMN", "city"),
    "HGH": ("항저우", "중국", "🇨🇳", "CN", 2.2, "CNY", ("항주", "hangzhou"), "CNMN", "city"),
    "SYX": ("싼야", "중국", "🇨🇳", "CN", 5.0, "CNY", ("하이난", "산야", "sanya", "hainan"), "CNMN", "resort"),
    "KMG": ("쿤밍", "중국", "🇨🇳", "CN", 4.8, "CNY", ("곤명", "kunming"), "CNMN", "both"),
    "HRB": ("하얼빈", "중국", "🇨🇳", "CN", 2.5, "CNY", ("harbin",), "CNMN", "city"),
    "WEH": ("웨이하이", "중국", "🇨🇳", "CN", 1.2, "CNY", ("위해", "weihai"), "CNMN", "city"),
    "XMN": ("샤먼", "중국", "🇨🇳", "CN", 3.2, "CNY", ("하문", "xiamen"), "CNMN", "city"),
    # --- SEASIA 동남아 (budget profile key "SEA" = Southeast Asia; NOT Seattle) ---
    "CEB": ("세부", "필리핀", "🇵🇭", "SEA", 4.5, "PHP", ("막탄", "cebu"), "SEASIA", "resort"),
    "KLO": ("보라카이", "필리핀", "🇵🇭", "SEA", 4.3, "PHP", ("칼리보", "boracay", "kalibo"), "SEASIA", "resort"),
    "MNL": ("마닐라", "필리핀", "🇵🇭", "SEA", 4.0, "PHP", ("manila",), "SEASIA", "city"),
    "CRK": ("클락", "필리핀", "🇵🇭", "SEA", 4.0, "PHP", ("클라크", "clark"), "SEASIA", "both"),
    "TAG": ("보홀", "필리핀", "🇵🇭", "SEA", 4.5, "PHP", ("팡라오", "bohol", "panglao"), "SEASIA", "resort"),
    "HAN": ("하노이", "베트남", "🇻🇳", "SEA", 4.5, "VND", ("hanoi",), "SEASIA", "city"),
    "SGN": ("호치민", "베트남", "🇻🇳", "SEA", 5.3, "VND", ("호찌민", "사이공", "hochiminh", "saigon"), "SEASIA", "city"),
    "PQC": ("푸꾸옥", "베트남", "🇻🇳", "SEA", 5.5, "VND", ("푸쿠옥", "phuquoc"), "SEASIA", "resort"),
    "HPH": ("하이퐁", "베트남", "🇻🇳", "SEA", 4.3, "VND", ("하롱베이", "haiphong", "halong"), "SEASIA", "both"),
    "DLI": ("달랏", "베트남", "🇻🇳", "SEA", 5.0, "VND", ("dalat",), "SEASIA", "both"),
    "BKI": ("코타키나발루", "말레이시아", "🇲🇾", "SEA", 5.0, "MYR", ("코타", "kotakinabalu"), "SEASIA", "resort"),
    "KUL": ("쿠알라룸푸르", "말레이시아", "🇲🇾", "SEA", 6.5, "MYR", ("kualalumpur",), "SEASIA", "city"),
    "CNX": ("치앙마이", "태국", "🇹🇭", "SEA", 5.8, "THB", ("chiangmai",), "SEASIA", "both"),
    "HKT": ("푸껫", "태국", "🇹🇭", "SEA", 6.3, "THB", ("푸켓", "phuket"), "SEASIA", "resort"),
    "VTE": ("비엔티안", "라오스", "🇱🇦", "SEA", 5.0, "LAK", ("라오스", "vientiane"), "SEASIA", "both"),
    "PNH": ("프놈펜", "캄보디아", "🇰🇭", "SEA", 5.5, "KHR", ("phnompenh",), "SEASIA", "city"),
    "SAI": ("시엠립", "캄보디아", "🇰🇭", "SEA", 5.5, "KHR", ("씨엠립", "앙코르와트", "siemreap", "angkor"), "SEASIA", "city"),
    "RGN": ("양곤", "미얀마", "🇲🇲", "SEA", 6.0, "MMK", ("yangon",), "SEASIA", "city"),
    "CGK": ("자카르타", "인도네시아", "🇮🇩", "SEA", 7.0, "IDR", ("jakarta",), "SEASIA", "city"),
    "BWN": ("반다르스리브가완", "브루나이", "🇧🇳", "SEA", 5.2, "BND", ("브루나이", "brunei"), "SEASIA", "city"),
    # --- PAC 괌·하와이 ---
    "SPN": ("사이판", "미국", "🇺🇸", "PAC", 4.3, "USD", ("saipan",), "PAC", "resort"),
    "ROR": ("팔라우", "팔라우", "🇵🇼", "PAC", 4.8, "USD", ("코로르", "palau", "koror"), "PAC", "resort"),
    "HNL": ("하와이", "미국", "🇺🇸", "HAWAII", 8.5, "USD", ("호놀룰루", "오아후", "hawaii", "honolulu"), "PAC", "both"),
    # --- OCE 대양주 ---
    "SYD": ("시드니", "호주", "🇦🇺", "OCE", 10.5, "AUD", ("sydney",), "OCE", "both"),
    "MEL": ("멜버른", "호주", "🇦🇺", "OCE", 10.5, "AUD", ("멜번", "melbourne"), "OCE", "city"),
    "BNE": ("브리즈번", "호주", "🇦🇺", "OCE", 9.8, "AUD", ("골드코스트", "brisbane"), "OCE", "both"),
    "AKL": ("오클랜드", "뉴질랜드", "🇳🇿", "OCE", 11.0, "NZD", ("뉴질랜드", "auckland"), "OCE", "both"),
    # --- NA 북미 (Seattle `SEA` lives here as a city) ---
    "YVR": ("밴쿠버", "캐나다", "🇨🇦", "NA", 10.0, "CAD", ("벤쿠버", "vancouver"), "NA", "city"),
    "SEA": ("시애틀", "미국", "🇺🇸", "NA", 10.0, "USD", ("seattle",), "NA", "city"),
    "LAX": ("로스앤젤레스", "미국", "🇺🇸", "NA", 11.0, "USD", ("엘에이", "로스엔젤레스", "losangeles"), "NA", "city"),
    "SFO": ("샌프란시스코", "미국", "🇺🇸", "NA", 10.5, "USD", ("sanfrancisco",), "NA", "city"),
    "LAS": ("라스베이거스", "미국", "🇺🇸", "NA", 11.0, "USD", ("라스베가스", "lasvegas"), "NA", "city"),
    "JFK": ("뉴욕", "미국", "🇺🇸", "NA", 14.0, "USD", ("newyork", "nyc"), "NA", "city"),
    "EWR": ("뉴어크", "미국", "🇺🇸", "NA", 14.0, "USD", ("뉴왁", "newark"), "NA", "city"),
    "BOS": ("보스턴", "미국", "🇺🇸", "NA", 13.5, "USD", ("boston",), "NA", "city"),
    "IAD": ("워싱턴DC", "미국", "🇺🇸", "NA", 13.5, "USD", ("워싱턴", "washington"), "NA", "city"),
    "ORD": ("시카고", "미국", "🇺🇸", "NA", 13.0, "USD", ("chicago",), "NA", "city"),
    "ATL": ("애틀랜타", "미국", "🇺🇸", "NA", 14.0, "USD", ("아틀란타", "atlanta"), "NA", "city"),
    "DFW": ("댈러스", "미국", "🇺🇸", "NA", 13.0, "USD", ("달라스", "dallas"), "NA", "city"),
    "IAH": ("휴스턴", "미국", "🇺🇸", "NA", 13.5, "USD", ("houston",), "NA", "city"),
    "DTW": ("디트로이트", "미국", "🇺🇸", "NA", 12.5, "USD", ("detroit",), "NA", "city"),
    "MSP": ("미니애폴리스", "미국", "🇺🇸", "NA", 12.0, "USD", ("minneapolis",), "NA", "city"),
    "DEN": ("덴버", "미국", "🇺🇸", "NA", 12.0, "USD", ("denver",), "NA", "city"),
    "SLC": ("솔트레이크시티", "미국", "🇺🇸", "NA", 11.5, "USD", ("솔트레이크", "saltlakecity"), "NA", "city"),
    "YYZ": ("토론토", "캐나다", "🇨🇦", "NA", 13.0, "CAD", ("toronto",), "NA", "city"),
    "MEX": ("멕시코시티", "멕시코", "🇲🇽", "NA", 14.0, "MXN", ("멕시코", "mexicocity"), "NA", "city"),
    # --- EU 유럽 ---
    "CDG": ("파리", "프랑스", "🇫🇷", "EU", 14.0, "EUR", ("paris",), "EU", "city"),
    "LHR": ("런던", "영국", "🇬🇧", "EU", 14.5, "GBP", ("london",), "EU", "city"),
    "FCO": ("로마", "이탈리아", "🇮🇹", "EU", 13.5, "EUR", ("rome", "roma"), "EU", "city"),
    "PRG": ("프라하", "체코", "🇨🇿", "EU", 12.5, "CZK", ("prague",), "EU", "city"),
    "ZAG": ("자그레브", "크로아티아", "🇭🇷", "EU", 13.0, "EUR", ("크로아티아", "zagreb"), "EU", "city"),
    "FRA": ("프랑크푸르트", "독일", "🇩🇪", "EU", 13.0, "EUR", ("frankfurt",), "EU", "city"),
    "MUC": ("뮌헨", "독일", "🇩🇪", "EU", 13.0, "EUR", ("munich",), "EU", "city"),
    "AMS": ("암스테르담", "네덜란드", "🇳🇱", "EU", 13.0, "EUR", ("amsterdam",), "EU", "city"),
    "MAD": ("마드리드", "스페인", "🇪🇸", "EU", 14.5, "EUR", ("madrid",), "EU", "city"),
    "BCN": ("바르셀로나", "스페인", "🇪🇸", "EU", 14.0, "EUR", ("barcelona",), "EU", "city"),
    "MXP": ("밀라노", "이탈리아", "🇮🇹", "EU", 13.5, "EUR", ("milan", "milano"), "EU", "city"),
    "VCE": ("베네치아", "이탈리아", "🇮🇹", "EU", 13.5, "EUR", ("베니스", "venice"), "EU", "city"),
    "IST": ("이스탄불", "튀르키예", "🇹🇷", "EU", 12.0, "TRY", ("터키", "istanbul"), "EU", "city"),
    "VIE": ("비엔나", "오스트리아", "🇦🇹", "EU", 12.5, "EUR", ("vienna", "wien"), "EU", "city"),
    "ZRH": ("취리히", "스위스", "🇨🇭", "EU", 13.0, "CHF", ("스위스", "zurich"), "EU", "city"),
    "HEL": ("헬싱키", "핀란드", "🇫🇮", "EU", 13.0, "EUR", ("helsinki",), "EU", "city"),
    "WAW": ("바르샤바", "폴란드", "🇵🇱", "EU", 12.5, "PLN", ("warsaw",), "EU", "city"),
    "BUD": ("부다페스트", "헝가리", "🇭🇺", "EU", 12.5, "HUF", ("budapest",), "EU", "city"),
    "LIS": ("리스본", "포르투갈", "🇵🇹", "EU", 15.0, "EUR", ("lisbon",), "EU", "city"),
}

# MOFA uses country ISO-2 rows, while several destinations are territories or
# sub-regions of a country.  Keep this mapping independent from the UI region
# taxonomy so an advisory for mainland US can never silently become an advisory
# for Guam, Hawaii, or the Northern Mariana Islands.
_COUNTRY_ISO2 = {
    "일본": "JP", "홍콩": "HK", "마카오": "MO", "대만": "TW", "중국": "CN", "몽골": "MN",
    "필리핀": "PH", "베트남": "VN", "말레이시아": "MY", "태국": "TH", "라오스": "LA",
    "캄보디아": "KH", "미얀마": "MM", "인도네시아": "ID", "브루나이": "BN", "팔라우": "PW",
    "호주": "AU", "뉴질랜드": "NZ", "캐나다": "CA", "멕시코": "MX", "프랑스": "FR", "영국": "GB",
    "이탈리아": "IT", "체코": "CZ", "크로아티아": "HR", "독일": "DE", "네덜란드": "NL",
    "스페인": "ES", "튀르키예": "TR", "오스트리아": "AT", "스위스": "CH", "핀란드": "FI",
    "폴란드": "PL", "헝가리": "HU", "포르투갈": "PT", "미국": "US",
}

CITY_MOFA_SCOPE: dict[str, tuple[str, Optional[str]]] = {
    "HKG": ("HK", None), "MFM": ("MO", None), "TPE": ("TW", None), "KHH": ("TW", None), "RMQ": ("TW", None),
    "GUM": ("US", "Guam"), "SPN": ("US", "Northern Mariana"), "HNL": ("US", "Hawaii"),
    "NRT": ("JP", None), "KIX": ("JP", None), "FUK": ("JP", None), "DAD": ("VN", None),
    "CXR": ("VN", None), "BKK": ("TH", None), "DPS": ("ID", None), "SIN": ("SG", None),
}
for _code, _spec in _FALLBACK_CITIES.items():
    if _code in CITY_MOFA_SCOPE:
        continue
    _iso = _COUNTRY_ISO2.get(_spec[1])
    if _iso:
        CITY_MOFA_SCOPE[_code] = (_iso, "mainland" if _iso == "US" else None)

# Coordinates are deliberately plain data (lat, lon), suitable for Open-Meteo.
CITY_COORDS: dict[str, tuple[float, float]] = {
    "ICN": (37.4602, 126.4407), "NRT": (35.7720, 140.3929), "KIX": (34.4347, 135.2440), "FUK": (33.5859, 130.4507),
    "CTS": (43.1730, 141.6920), "OKA": (26.1958, 127.6459), "NGO": (34.8584, 136.8052), "HKG": (22.3080, 113.9185),
    "MFM": (22.1496, 113.5916), "TPE": (25.0797, 121.2342), "KHH": (22.5771, 120.3500), "RMQ": (24.2647, 120.6206),
    "TAO": (36.2661, 120.3744), "PVG": (31.1443, 121.8083), "PEK": (40.0799, 116.6031), "ULN": (47.8431, 106.7662),
    "DAD": (16.0439, 108.1994), "CXR": (12.2275, 109.1923), "BKK": (13.6900, 100.7501), "CEB": (10.3075, 123.9794),
    "MNL": (14.5086, 121.0194), "HAN": (21.2212, 105.8072), "SGN": (10.8188, 106.6520), "PQC": (10.1698, 103.9931),
    "BKI": (5.9372, 116.0512), "KUL": (2.7456, 101.7072), "CNX": (18.7668, 98.9626), "HKT": (8.1132, 98.3169),
    "DPS": (-8.7482, 115.1672), "SIN": (1.3644, 103.9915), "SPN": (15.1190, 145.7294), "GUM": (13.4834, 144.7960),
    "HNL": (21.3187, -157.9225), "ROR": (7.3673, 134.5440), "SYD": (-33.9399, 151.1753), "MEL": (-37.6690, 144.8410),
    "BNE": (-27.3842, 153.1175), "AKL": (-37.0082, 174.7850), "YVR": (49.1947, -123.1792), "SEA": (47.4502, -122.3088),
    "LAX": (33.9416, -118.4085), "SFO": (37.6213, -122.3790), "LAS": (36.0840, -115.1537), "JFK": (40.6413, -73.7781),
    "EWR": (40.6895, -74.1745), "BOS": (42.3656, -71.0096), "IAD": (38.9531, -77.4565), "ORD": (41.9742, -87.9073),
    "CDG": (49.0097, 2.5479), "LHR": (51.4700, -0.4543), "FCO": (41.8003, 12.2389), "PRG": (50.1008, 14.2632),
    "FRA": (50.0379, 8.5622), "AMS": (52.3105, 4.7683), "MAD": (40.4983, -3.5676), "BCN": (41.2974, 2.0833),
}


def resolve_mofa_scope(code: str) -> Optional[tuple[str, Optional[str]]]:
    return CITY_MOFA_SCOPE.get((code or "").strip().upper())


def resolve_city_coords(code: str) -> Optional[tuple[float, float]]:
    return CITY_COORDS.get((code or "").strip().upper())

# Region/theme tags for the CURATED JSON cities (their metadata comes from `data/destinations_meta.json`).
_CURATED_TAGS: dict[str, tuple[str, str]] = {
    "NRT": ("JP", "city"),
    "KIX": ("JP", "city"),
    "FUK": ("JP", "city"),
    "TPE": ("TWHK", "city"),
    "DAD": ("SEASIA", "both"),
    "CXR": ("SEASIA", "resort"),
    "BKK": ("SEASIA", "city"),
    "DPS": ("SEASIA", "resort"),
    "SIN": ("SEASIA", "city"),
    "GUM": ("PAC", "resort"),
}

# City picker order: Korean-traveller popularity first, then Korean alphabetical (가나다) for the rest.
_POPULARITY_ORDER: tuple[str, ...] = (
    "NRT", "KIX", "FUK", "CTS", "OKA", "NGO",
    "TPE", "HKG", "KHH", "MFM",
    "PVG", "TAO", "PEK", "ULN", "YNJ", "DLC",
    "DAD", "BKK", "CXR", "CEB", "DPS", "SGN", "HAN", "PQC", "SIN", "BKI", "HKT", "KLO", "CNX",
    "GUM", "SPN", "HNL", "ROR",
    "SYD", "MEL", "BNE", "AKL",
    "LAX", "JFK", "YVR", "SFO", "SEA", "LAS",
    "CDG", "LHR", "FCO", "PRG", "BCN", "IST", "FRA", "ZAG",
)
_POPULARITY_RANK: dict[str, int] = {}
for _i, _c in enumerate(_POPULARITY_ORDER):
    _POPULARITY_RANK.setdefault(_c, _i)


def is_region_code(code: Optional[str]) -> bool:
    """UI region codes only (`SEASIA`, never the Seattle IATA code `SEA`)."""
    return (code or "").strip().upper() in REGION_LABELS


def normalize_region(code: Optional[str]) -> str:
    c = (code or "").strip().upper()
    return c if c in BRIEF_REGION_CHOICES else "ALL"


def normalize_theme(code: Optional[str]) -> str:
    c = (code or "").strip().upper()
    return c if c in THEME_CODES else "ALL"


def region_label(code: Optional[str]) -> str:
    c = (code or "").strip().upper()
    return "🌏 전체" if c == "ALL" else REGION_LABELS.get(c, c)


def theme_matches(city_theme: Optional[str], theme_filter: Optional[str]) -> bool:
    """ALL matches everything; RESORT/CITY also match `both` cities."""
    f = normalize_theme(theme_filter)
    if f == "ALL":
        return True
    t = (city_theme or "").strip().lower()
    return t == "both" or t == f.lower()


def city_region_theme(code: Optional[str]) -> tuple[str, str]:
    """(region_code, theme) for any catalog city (curated or fallback); ("", "") when unknown."""
    c = (code or "").strip().upper()
    spec = _FALLBACK_CITIES.get(c)
    if spec is not None:
        return spec[7], spec[8]
    return _CURATED_TAGS.get(c, ("", ""))

# Extra aliases for CURATED cities (names from the JSON are indexed automatically).
_CURATED_ALIASES: dict[str, tuple[str, ...]] = {
    "NRT": ("TYO", "나리타", "하네다", "동경", "tokyo"),
    "KIX": ("OSA", "간사이", "오오사카", "osaka"),
    "FUK": ("하카타", "fukuoka"),
    "DAD": ("danang",),
    "CXR": ("나뜨랑", "냐짱", "캄란", "nhatrang"),
    "BKK": ("수완나품", "bangkok"),
    "TPE": ("타이페이", "대만", "taipei"),
    "GUM": ("guam",),
    "DPS": ("덴파사르", "bali"),
    "SIN": ("싱가폴", "singapore"),
}

_COUNTRY_FLAGS: dict[str, str] = {
    "일본": "🇯🇵", "베트남": "🇻🇳", "태국": "🇹🇭", "대만": "🇹🇼", "미국": "🇺🇸",
    "인도네시아": "🇮🇩", "싱가포르": "🇸🇬",
}

# ----------------------------------------------------------------------
# Country watch scopes (MVP 5 countries). `@` prefix keeps them disjoint from IATA codes so they fit
# the existing `UNIQUE(chat_id, dest_code)` watch identity. Member airports are an explicit allowlist
# (every code exists in the CURATED JSON or the FALLBACK table above) — never a free-form fan-out.
# ----------------------------------------------------------------------
COUNTRY_WATCH_PREFIX = "@"
_WATCH_COUNTRIES: dict[str, dict] = {
    "@JP": {"name": "일본", "flag": "🇯🇵", "codes": ("NRT", "KIX", "FUK", "CTS", "OKA"),
            "aliases": ("일본", "일본전체", "japan", "jp")},
    "@VN": {"name": "베트남", "flag": "🇻🇳", "codes": ("DAD", "CXR", "HAN", "SGN", "PQC"),
            "aliases": ("베트남", "베트남전체", "vietnam", "vn")},
    "@TH": {"name": "태국", "flag": "🇹🇭", "codes": ("BKK", "CNX", "HKT"),
            "aliases": ("태국", "태국전체", "thailand", "th")},
    "@TW": {"name": "대만", "flag": "🇹🇼", "codes": ("TPE", "KHH"),
            # bare "대만" stays the TPE city alias (legacy search contract)
            "aliases": ("대만전체", "taiwan", "tw")},
    "@PH": {"name": "필리핀", "flag": "🇵🇭", "codes": ("CEB", "KLO", "MNL"),
            "aliases": ("필리핀", "필리핀전체", "philippines", "ph")},
}


def is_country_watch_code(code: Optional[str]) -> bool:
    return (code or "").strip().upper() in _WATCH_COUNTRIES


def resolve_watch_target_codes(code: Optional[str]) -> tuple[str, ...]:
    """`@JP` -> its member airports; a plain code -> `(code,)`; empty -> `()`."""
    c = (code or "").strip().upper()
    if not c:
        return ()
    spec = _WATCH_COUNTRIES.get(c)
    if spec is not None:
        return tuple(spec["codes"])
    if c.startswith(COUNTRY_WATCH_PREFIX):
        return ()  # unknown country scope never fans out
    return (c,)


def get_watch_country_meta(code: Optional[str]) -> Optional[dict]:
    c = (code or "").strip().upper()
    spec = _WATCH_COUNTRIES.get(c)
    if spec is None:
        return None
    return {
        "code": c,
        "name": spec["name"],
        "flag": spec["flag"],
        "label": f"{spec['flag']} {spec['name']} 전체",
        "codes": tuple(spec["codes"]),
    }


def list_watch_countries() -> list[dict]:
    return [m for m in (get_watch_country_meta(c) for c in _WATCH_COUNTRIES) if m is not None]


_ZERO_WIDTH_RE = re.compile(r"[​-‏⁠﻿­]")
_WS_RE = re.compile(r"\s+")
_STRIP_PUNCT_RE = re.compile(r"[-()._·,/!?~]")
_QUERY_SUFFIXES = ("여행지", "여행", "특가", "항공권", "비행기", "항공", "가고싶어요", "가고싶어", "가자")
_SUGGEST_CUTOFF = 0.6  # difflib ratio floor for typo suggestions (tuned on 2~4 char Korean typos)


@dataclass(frozen=True)
class CityResolution:
    code: str
    display_name: str
    meta: DestinationMeta
    metadata_quality: str


def normalize_city_query(text: str) -> str:
    """NFKC → zero-width 제거 → 공백 축약 → `-`/`()`/`.` 등 제거 → casefold."""
    s = unicodedata.normalize("NFKC", text or "")
    s = _ZERO_WIDTH_RE.sub("", s)
    s = _WS_RE.sub(" ", s).strip()
    s = _STRIP_PUNCT_RE.sub("", s)
    s = _WS_RE.sub(" ", s).strip()
    return s.casefold()


def _lookup_key(text: str) -> str:
    return normalize_city_query(text).replace(" ", "")


def build_fallback_meta(code: str) -> Optional[DestinationMeta]:
    spec = _FALLBACK_CITIES.get(code)
    if spec is None:
        return None
    name, country, _flag, profile_key, hours, currency, _aliases, region_code, theme = spec
    profile = _REGION_PROFILES[profile_key]
    baseline = int(profile["baseline"])
    return DestinationMeta(
        code=code,
        name=name,
        country=country,
        region=profile["region"],
        flight_time_hours=float(hours),
        visa_info=FALLBACK_VISA_INFO,
        best_months=[],
        caution_months=[],
        caution_note=FALLBACK_CAUTION_NOTE,
        flight_baseline_krw=baseline,
        flight_deal_threshold_krw=round(int(baseline * 0.85), -3),
        hotel_night_avg_krw=int(profile["hotel"]),
        daily_meal_transit_krw=int(profile["meal"]),
        currency=currency,
        tips="",
        recommended_hotel_name=FALLBACK_HOTEL_NAME,
        recommended_hotel_grade="",
        recommended_hotel_features=FALLBACK_HOTEL_FEATURES,
        flight_min_floor_krw=0,
        airlines=list(profile["airlines"]),
        metadata_quality="FALLBACK",
        experience_hook="",
        region_code=region_code,
        theme=theme,
        profile_key=profile_key,
    )


class CityCatalog:
    """Resolves free text / codes to CURATED or FALLBACK destinations without mutating the engine."""

    def __init__(self, curated_destinations: dict[str, DestinationMeta]):
        self._curated: dict[str, DestinationMeta] = dict(curated_destinations or {})
        self._fallback: dict[str, DestinationMeta] = {}
        for code in _FALLBACK_CITIES:
            if code in self._curated:
                continue  # a curated JSON entry always wins over the fallback profile
            meta = build_fallback_meta(code)
            if meta is not None:
                self._fallback[code] = meta

        self._index: dict[str, str] = {}
        for code, meta in {**self._fallback, **self._curated}.items():
            self._register(code, code)
            self._register(meta.name, code)
        for code, spec in _FALLBACK_CITIES.items():
            for alias in spec[6]:
                self._register(alias, code)
        for code, aliases in _CURATED_ALIASES.items():
            if code not in self._curated:
                continue
            for alias in aliases:
                self._register(alias, code)

    def _register(self, alias: str, code: str) -> None:
        key = _lookup_key(alias)
        if key:
            self._index.setdefault(key, code)

    # ------------------------------------------------------------------
    @property
    def curated_codes(self) -> set[str]:
        return set(self._curated)

    @property
    def fallback_codes(self) -> set[str]:
        return set(self._fallback)

    def is_curated(self, code: str) -> bool:
        return (code or "").upper() in self._curated

    def is_known_code(self, code: str) -> bool:
        c = (code or "").upper()
        return c in self._curated or c in self._fallback

    def get(self, code: str) -> Optional[CityResolution]:
        c = (code or "").strip().upper()
        meta = self._curated.get(c) or self._fallback.get(c)
        if meta is None:
            return None
        return CityResolution(
            code=c,
            display_name=f"{self.flag_for(c)} {meta.name}".strip(),
            meta=meta,
            metadata_quality=meta.metadata_quality,
        )

    def flag_for(self, code: str) -> str:
        spec = _FALLBACK_CITIES.get(code)
        if spec is not None and code not in self._curated:
            return spec[2]
        meta = self._curated.get(code)
        return _COUNTRY_FLAGS.get(meta.country, "✈️") if meta else "✈️"

    def resolve(self, query: str) -> Optional[CityResolution]:
        """Returns the resolution for a city name/alias/code, or None (unknown 3-letter codes rejected)."""
        key = _lookup_key(query)
        if not key:
            return None
        code = self._index.get(key)
        if code is None:
            for suffix in _QUERY_SUFFIXES:
                if key.endswith(suffix) and len(key) > len(suffix):
                    code = self._index.get(key[: -len(suffix)])
                    if code:
                        break
        if code is None:
            # Arbitrary IATA-like codes never pass through: only catalog codes resolve.
            return None
        return self.get(code)

    def suggest_cities(self, query: str, limit: int = 3) -> list[CityResolution]:
        """Typo-tolerant "did you mean" candidates (e.g. `오시카` -> 오사카). Never auto-resolves:
        callers only offer the results as 1-tap buttons. Unrelated text returns `[]`."""
        key = _lookup_key(query)
        for suffix in _QUERY_SUFFIXES:
            if key.endswith(suffix) and len(key) > len(suffix):
                key = key[: -len(suffix)]
                break
        if len(key) < 2 or limit <= 0:
            return []
        if len(key) == 3 and key.isascii() and key.isalpha():
            # IATA-like 3-letter ASCII tokens are never fuzzy-matched (`XYZ` must not suggest `YYZ`):
            # only an exact code / alias hit counts.
            exact = self._index.get(key)
            res = self.get(exact) if exact else None
            return [res] if res is not None else []
        matches = difflib.get_close_matches(
            key, list(self._index.keys()), n=max(limit * 4, 8), cutoff=_SUGGEST_CUTOFF
        )
        out: list[CityResolution] = []
        seen: set[str] = set()
        for alias in matches:
            code = self._index[alias]
            if code in seen:
                continue
            seen.add(code)
            res = self.get(code)
            if res is not None:
                out.append(res)
            if len(out) >= limit:
                break
        return out

    def resolve_country(self, query: str) -> Optional[str]:
        """Free text (`일본`, `베트남 전체`, `@JP`) -> country watch scope, or None. City aliases win:
        a text that resolves to a city (e.g. `대만` -> TPE) is never treated as a country."""
        raw = (query or "").strip()
        if is_country_watch_code(raw):
            return raw.upper()
        key = _lookup_key(raw)
        if not key or key in self._index:
            return None
        for code, spec in _WATCH_COUNTRIES.items():
            if key in {_lookup_key(a) for a in spec["aliases"]}:
                return code
        return None

    def watch_target_codes(self, code: str) -> tuple[str, ...]:
        """Catalog-verified airports a watch scope expands to (unknown members are dropped)."""
        return tuple(c for c in resolve_watch_target_codes(code) if self.is_known_code(c))

    def custom_destinations_for(self, code: str) -> Optional[dict[str, DestinationMeta]]:
        """Request-scoped mapping for FALLBACK cities (None for curated / unknown codes)."""
        c = (code or "").upper()
        meta = self._fallback.get(c)
        return {c: meta} if meta is not None else None

    def suggestion_names(self, limit: int = 12) -> list[str]:
        picks = ["CTS", "OKA", "NGO", "CEB", "HAN", "SGN", "BKI", "PQC", "HKG", "SPN", "HNL", "PVG"]
        return [self._fallback[c].name for c in picks if c in self._fallback][:limit]

    # ------------------------------------------------------------------
    # 8-region / theme views (shared by search & watch pickers and Track A segments)
    # ------------------------------------------------------------------
    def all_codes(self) -> list[str]:
        return list(self._curated) + [c for c in self._fallback if c not in self._curated]

    def region_of(self, code: str) -> str:
        c = (code or "").strip().upper()
        region, _ = city_region_theme(c)
        if region:
            return region
        res = self.get(c)
        return res.meta.region_code if res else ""

    def theme_of(self, code: str) -> str:
        c = (code or "").strip().upper()
        _, theme = city_region_theme(c)
        if theme:
            return theme
        res = self.get(c)
        return res.meta.theme if res else ""

    def popularity_key(self, code: str) -> tuple[int, str]:
        res = self.get(code)
        return _POPULARITY_RANK.get(code, len(_POPULARITY_ORDER)), (res.meta.name if res else code)

    def cities_in_region(self, region: str, theme: str = "ALL") -> list[str]:
        """Catalog cities of one UI region (theme-filtered), popularity first then Korean alphabetical.
        `region="ALL"` means every region."""
        reg = normalize_region(region)
        out = [
            c for c in self.all_codes()
            if (reg == "ALL" or self.region_of(c) == reg) and theme_matches(self.theme_of(c), theme)
        ]
        return sorted(out, key=self.popularity_key)

    def region_city_counts(self) -> dict[str, int]:
        counts = {r: 0 for r in REGION_CODES}
        for c in self.all_codes():
            r = self.region_of(c)
            if r in counts:
                counts[r] += 1
        return counts

    def destinations_for(self, codes) -> dict[str, DestinationMeta]:
        """`{code: meta}` for known codes, with region/theme tags guaranteed on the returned metas."""
        out: dict[str, DestinationMeta] = {}
        for c in codes:
            res = self.get(c)
            if res is None:
                continue
            meta = res.meta
            if not meta.region_code or not meta.theme:
                region, theme = city_region_theme(res.code)
                if region and not meta.region_code:
                    meta.region_code = region
                if theme and not meta.theme:
                    meta.theme = theme
            out[res.code] = meta
        return out
