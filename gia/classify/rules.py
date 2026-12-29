"""규칙 기반 관련성 점수 (docs/DESIGN.md 7.1, 7.3)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..normalize import mentions_gyeongnam, nfkc, regions_from_field

CORE_WORDS = [
    "시간강사", "외래강사", "외래교수", "초빙강사", "초빙교수", "교강사", "훈련교사", "강사",
    "지도자", "지도사", "튜터", "코치", "멘토", "한국어교원", "예술강사", "스포츠강사",
    # 체육센터는 가르치는 자리를 '강사'가 아니라 '수영강습'처럼 강습으로만 적는 일이 잦다.
    # 수강생 쪽 글에도 이 말이 나오지만 그쪽 제목은 EXCLUDE_TITLE 에서 걸린다
    "강습",
    # 유치원 방과후과정 교사 모집('살레시오성미유치원 방과후교사 모집', 2026-12-13)
    "방과후교사",
]
# 핵심어가 다른 낱말에 우연히 박힌 경우. 핵심어를 찾기 전에 지운다
# (하동 '섬진강사랑의집' 의 '강사' → 강사 공고로 잡혔다, 2026-10-04)
FALSE_CORE_COMPOUNDS = ["강사랑"]
# 사람이 아니라 운영 기관·법인을 뽑는 공고. 제목만으로 강사 공고가 아니라고 단정할 수 있다
# ('방과후학교 개인위탁 외부강사' 처럼 사람을 뽑는 '위탁'은 걸리지 않게 '수탁'·'민간위탁'만 본다)
ORG_RECRUIT_WORDS = ["수탁기관", "수탁운영", "수탁법인", "수탁자 모집", "수탁자 공개모집", "민간위탁",
                     # 시설 운영을 통째로 맡길 곳을 뽑는 공고 (의령 '청소년수련관 위탁운영자 모집',
                     # 고성 '청소년수련원 위탁운영 단체(법인) 모집', 2026-10-14). 본문의 '지도사'로 잡혔다
                     "위탁운영자", "위탁 운영자", "위탁운영 단체", "위탁운영단체", "위탁운영 법인", "위탁운영법인",
                     # 사업에 참여할 기업·기관을 뽑는 공고 (의령 '청년 일경험 참여기업 모집',
                     # 합천 '장애인일자리사업 수행기관 모집', 2026-11-01 강사잇다 보류 줄)
                     "참여기업", "참여 기업", "수행기관", "수행 기관",
                     # 물품·급식을 맡길 업체를 뽑는 공고 (거제 '방과후아카데미 급식업체 공개모집', 2026-12-28)
                     "급식업체", "급식 업체", "납품업체", "납품 업체"]
# 사람을 뽑는 공고가 아니라 그 뒤의 결과·일정 안내이거나 행사·심사위원 모집.
# 제목에 '강사'가 있어도 강사 구인이 아니다 ('평생학습강좌 강사 채용 서류전형 합격자 및 면접 심사 안내',
# '청소년활동 지도자대회 개최안내', '제안서 평가위원(후보자) 공개모집', 2026-11-01 강사잇다 보류 줄)
NOT_HIRING_TITLE = ["합격자", "면접시험", "면접 시험", "면접심사", "면접 심사", "서류전형 결과", "서류 전형 결과",
                    "전형결과", "전형 결과", "위촉대상자", "위촉 대상자", "개최안내", "개최 안내", "평가위원",
                    # 위원회 위원 모집, 설문·조사 참여 요청 (거제 '대중교통정책위원회 위원 모집',
                    # 청소년활동진흥센터 '청소년지도사 디지털·AI 역량현황 조사 참여 요청', 2026-11-22)
                    "위원 모집", "위원 공개모집", "위원회 위원", "조사 참여", "설문 참여", "설문조사"]
# 강좌를 들을 사람을 뽑는 공고 (함양 '국민체육센터 겨울방학 수영특강반 모집', 2026-12-28). '수강생 모집 강사 채용'처럼
# 강사 핵심어가 함께 있으면 강사 공고일 수 있어, 핵심어가 없을 때만 본다
LEARNER_RECRUIT = ["수강생 모집", "수강생모집", "수강생 공개모집", "특강반 모집", "특강반모집"]
# 목록의 직종 칸(경남교육청 구인포털 '함안  ｜ 결원대체강사')이 강사 직종이면 제목에 '강사'가 없어도 제목 핵심어로 친다.
# '기간제교원(강사 제외)' 처럼 '강사'가 든 다른 직종과 헷갈리지 않게 직종 이름 그대로만 본다
CATEGORY_CORE = ["결원대체강사", "기타각종강사", "방과후학교강사"]
HIRE_WORDS = ["모집", "채용", "공모", "위촉", "공개채용", "인력풀", "선발", "공개모집", "구인", "채용공고", "위촉공고", "초빙",
              # 고용24 구인 제목('훈련교사를 찾습니다', '강사님 모십니다')과 방과후 '개인위탁 외부강사 공고' (2026-11-22)
              "찾습니다", "모십니다", "구합니다", "개인위탁",
              # 유치원·학교 방과후 '특성화활동 위탁 공고'·'외부강사 위탁' — 사람을 뽑는 위탁(기관 위탁은
              # ORG_RECRUIT_WORDS 의 '민간위탁'·'위탁운영자' 등으로 따로 걸러진다) (2026-12-13)
              "위탁"]
LECTURE_WORDS = ["강의", "수업", "교육과정 운영", "프로그램 운영", "출강", "강좌", "교육 운영", "교육운영"]
EXCLUDE_TITLE = [
    "수강생", "교육생", "학생 모집", "참가자", "참여자", "합격자", "발표", "강사료", "지급",
    "만족도", "결과", "수료", "신청 안내", "교육 안내", "프로그램 안내", "입학", "수강 신청", "수강신청",
    "접수 안내", "참가 신청", "참가신청", "전임교원", "교원 임용", "교수 임용", "교원임용", "교수임용",
    # 뽑힌 사람 명단을 알리는 결과 공고 (함안 '민방위 교육 강사 위촉대상자 공고', 2026-10-09)
    "위촉대상자", "위촉 대상자",
]
PROCUREMENT_WORDS = ["입찰", "물품", "시설", "임대", "공사"]
SERVICE_OK_WORDS = ["강의 용역", "교육 용역", "교육 운영 용역", "강사 운영", "교육과정 운영 용역", "교육 위탁"]
OTHER_REGIONS = ["부산", "울산", "서울", "대구", "경기", "인천", "광주", "대전", "세종", "강원", "충북", "충남", "전북", "전남", "경북", "제주"]
# 제목이 이 직종만 가리키면 본문에 "지도자" 같은 단어가 스쳐도 강사 공고가 아니다.
# 제목에 강사 핵심어가 하나도 없을 때만 적용한다 (핵심어가 있으면 복합 모집일 수 있음).
NON_INSTRUCTOR_JOBS = [
    "청원경찰", "경비원", "미화원", "환경미화", "조리원", "조리사", "영양사", "운전원", "운전기사",
    "사무보조", "행정보조", "사무원", "경리", "매표", "안내원", "청사관리", "시설관리원", "관리원",
    "당직", "수납원", "간호조무", "사회복무", "공무직", "생활지도원", "보안관",
    # 가르치는 자리면 제목에 과목이나 '강사'·'지도자'가 함께 붙는다. 그 말이 하나도
    # 없이 '기간제근로자'만 있으면 행정·관리 자리다
    "기간제근로자", "초단시간근로자",
    # 청소년상담복지센터의 상담 인력 (김해 '시간제 청소년동반자 채용', 2026-11-22)
    "청소년동반자",
    # 학교 교육공무직. 구인포털 직종 칸을 '기타각종강사'로 골라도 강사 자리가 아니다
    # (이방초 '집중돌봄교실 겨울방학 중 돌봄전담사 기간제(대체인력) 모집', 2026-11-23)
    "전담사", "실무원", "실무사",
    # 장례식장 운영 인력, 가축 방역 수의사 (하동 '고전장례식장 단시간 근로자', 고성 '공수의사 위촉', 2026-12-28).
    # 체육센터 '기간제(초단시간) 근로자'는 수영강사 자리가 많아 넣지 않는다
    "장례식장", "공수의사", "수의사",
]

FIELD_KEYWORDS: dict[str, list[str]] = {
    "school": ["방과후", "늘봄", "돌봄", "기간제", "학교스포츠", "학교예술", "초등학교", "중학교", "고등학교", "교육지원청"],
    "vocational": ["훈련교사", "폴리텍", "자격증", "산업기술", "국가기간", "직업훈련", "훈련과정", "기능사", "산업기사", "용접", "전기"],
    "arts": ["예술강사", "음악", "미술", "공예", "무용", "연극", "국악", "합창", "오케스트라", "문화예술", "서예", "사진"],
    "sports": ["생활체육", "수영", "헬스", "요가", "체육센터", "필라테스", "스포츠", "체육", "골프", "탁구", "배드민턴"],
    "it_digital": ["디지털배움터", "코딩", "SW", "소프트웨어", "AI", "인공지능", "스마트폰", "디지털", "정보화", "컴퓨터", "3D프린터", "드론"],
    "counsel_welfare": ["상담", "부모교육", "노인", "장애인", "청소년", "복지", "심리", "사회서비스", "돌봄", "치매"],
    "safety_health": ["안전교육", "심폐소생술", "보건", "성교육", "소방", "안전", "응급처치", "금연", "건강"],
    "language_kor": ["한국어", "다문화", "이주민", "이주여성", "결혼이민자"],
    "corporate": ["리더십", "직무", "서비스교육", "조직문화", "CS", "기업교육", "임직원"],
    "lifelong": ["평생학습", "평생교육", "문화센터", "주민자치", "취미", "어학", "시민강좌", "문해", "성인문해", "도서관", "여성회관"],
}
EMPLOYMENT_KEYWORDS: list[tuple[str, list[str]]] = [
    ("시간강사", ["시간강사", "시간제", "시간 강사"]),
    ("기간제", ["기간제", "계약직", "임기제", "한시"]),
    ("용역", ["용역", "입찰", "위탁"]),
    ("프리랜서", ["프리랜서", "위촉", "인력풀", "외래", "초빙", "외부강사"]),
]
_WORKPLACE_RE = re.compile(r"(?:근무지|근무 지역|근무장소|소재지|근무처)\s*[:：]?\s*(.{0,30})")


@dataclass
class RuleResult:
    score: int
    reasons: list[str] = field(default_factory=list)
    field: str = "other"
    employment_type: str = "기타"


def _core_hits(text: str) -> list[str]:
    for w in FALSE_CORE_COMPOUNDS:
        text = text.replace(w, " ")
    return [w for w in CORE_WORDS if w in text]


def score_posting(title: str, body: str = "", region_text: str | None = None, org_name: str | None = None) -> RuleResult:
    t = nfkc(title)
    b = nfkc(body)[:4000]
    r = nfkc(region_text or "")
    score = 0
    reasons: list[str] = []

    core_t = _core_hits(t) or [w for w in CATEGORY_CORE if w in r]
    if core_t:
        score += 50
        reasons.append(f"+50 제목 핵심어({core_t[0]})")
    else:
        core_b = _core_hits(b)
        if core_b:
            score += 25
            reasons.append(f"+25 본문 핵심어({core_b[0]})")
        else:
            score -= 30
            reasons.append("-30 핵심어 없음")

    hire = [w for w in HIRE_WORDS if w in t]
    if hire:
        score += 20
        reasons.append(f"+20 채용어({hire[0]})")

    lect = [w for w in LECTURE_WORDS if w in b or w in t]
    if lect:
        score += 10
        reasons.append(f"+10 강의어({lect[0]})")

    region_blob = " ".join([t, r, nfkc(org_name or ""), b[:2000]])
    # 지역 칸('김해 ｜ 방과후학교강사')의 맨 시군 이름도 경남으로 친다. 경남교육청 공고는 본문에 '경남'이
    # 없을 때가 많아 지역 점수를 못 받고 판별 유보로 떨어졌다 (2026-12-13)
    if mentions_gyeongnam(region_blob) or regions_from_field(r):
        score += 15
        reasons.append("+15 경남 지역")

    if not core_t:
        jobs = [w for w in NON_INSTRUCTOR_JOBS if w in t]
        if jobs:
            score -= 40
            reasons.append(f"-40 비강사 직종({jobs[0]})")

    excl = [w for w in EXCLUDE_TITLE + ORG_RECRUIT_WORDS if w in t]
    if excl:
        score -= 60
        reasons.append(f"-60 제외어({excl[0]})")

    proc = [w for w in PROCUREMENT_WORDS if w in t]
    # 제목에 강사 핵심어와 채용어가 함께 있으면 '공사'·'시설'은 과목·장소 이름이다
    # ('내선 전기공사 산업기사 강사진 모집', '체육시설 강사 모집', 2026-11-22)
    if proc and core_t and hire:
        proc = []
    if proc and not any(w in t for w in SERVICE_OK_WORDS):
        score -= 30
        reasons.append(f"-30 조달어({proc[0]})")

    other = _other_region(t, r, b)
    if other:
        score -= 50
        reasons.append(f"-50 타지역({other})")

    score = max(0, min(100, score))
    return RuleResult(score=score, reasons=reasons, field=guess_field(t, b), employment_type=guess_employment(t, b))


def vendor_contract(title: str) -> bool:
    """위탁업체(계약) 공고 — 사용자에게만 메일로 따로 보내고 강사잇다·공개 사이트에는 올리지 않는다 (2026-12-13 요청).

    '방과후학교 개인위탁 외부강사 모집'은 강사 한 사람을 뽑는 구인이라 그대로 강사잇다에 올린다.
    위탁업체는 '업체위탁', '위탁 계약 공고', '특성화활동 위탁 공고'처럼 제목에 강사를 뽑는다는 말이 없는 위탁이다.
    """
    t = nfkc(title)
    if "위탁" not in t or re.search(r"개인\s*위탁", t):
        return False
    if "업체" in t or "계약" in t:
        return True
    return not _core_hits(t)


def title_veto(title: str) -> str | None:
    """제목만 보고 강사 공고가 아니라고 단정되면 그 사유를, 아니면 None 을 돌려준다.

    저장된 공고에는 본문이 통째로 남지 않는다(발췌뿐이다). 그래서 이미 저장된 것을
    지금 규칙으로 전부 다시 채점하면, 본문에서 나오던 지역·강의어 점수를 잃어 멀쩡한
    공고가 기준 아래로 떨어진다. 실제로 이 저장소의 40건을 재채점해 보면 10건이
    그렇게 내려갔다 — 규칙이 달라져서가 아니라 본문이 없어서다.

    그래서 본문이 있든 없든 결론이 같은 판정만 여기서 본다. NON_INSTRUCTOR_JOBS 는
    본래 그런 규칙이다. 제목이 그 직종만 가리키고 강사 핵심어가 하나도 없으면, 본문에
    '지도자'가 스쳐도 강사 공고가 아니다.
    """
    t = nfkc(title)
    org = [w for w in ORG_RECRUIT_WORDS if w in t]
    if org:
        return f"기관 모집({org[0]})"
    notice = [w for w in NOT_HIRING_TITLE if w in t]
    if notice:
        return f"구인 아님({notice[0]})"
    # '기간제 교원(강사제외) 채용' — 제목이 스스로 강사 자리가 아니라고 밝힌다. '강사' 글자가 핵심어로 잡히므로
    # 핵심어 검사보다 먼저 본다 (남지초, 2026-11-02)
    if re.search(r"강사\s*제외", t):
        return "비강사 직종(강사 제외)"
    if _core_hits(t):
        return None
    learner = [w for w in LEARNER_RECRUIT if w in t]
    if learner:
        return f"구인 아님({learner[0]})"
    jobs = [w for w in NON_INSTRUCTOR_JOBS if w in t]
    return f"비강사 직종({jobs[0]})" if jobs else None


def _other_region(title: str, region_text: str, body: str) -> str | None:
    _has_gn = mentions_gyeongnam

    if region_text:
        hits = [o for o in OTHER_REGIONS if o in region_text]
        if hits and not _has_gn(region_text):
            return hits[0]
        return None
    for m in _WORKPLACE_RE.finditer(body):
        seg = m.group(1)
        hits = [o for o in OTHER_REGIONS if o in seg]
        if hits and not _has_gn(seg):
            return hits[0]
    return None


def guess_field(title: str, body: str = "") -> str:
    t = title
    b = body[:3000]
    best, best_n = "other", 0
    for code, words in FIELD_KEYWORDS.items():
        n = sum(3 for w in words if w in t) + sum(1 for w in words if w in b)
        if n > best_n:
            best, best_n = code, n
    return best


def guess_employment(title: str, body: str = "") -> str:
    blob = title + " " + body[:2000]
    for code, words in EMPLOYMENT_KEYWORDS:
        if any(w in blob for w in words):
            return code
    return "기타"
