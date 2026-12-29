import pytest

from gia.classify.rules import guess_employment, guess_field, score_posting

INCLUDE = [
    ("2026년 하반기 평생학습관 시민강좌 강사 모집", "근무지: 창원시 평생학습관. 강의 가능한 분", None),
    ("한국폴리텍VII대학 진주캠퍼스 2학기 시간강사 채용 공고", "", "경남"),
    ("늘봄학교 프로그램 강사 인력풀 모집", "경남교육청 관내 초등학교 방과후 수업", None),
    ("생활체육지도자 채용 공고", "김해시 체육센터", None),
]
EXCLUDE = [
    ("2026 시민강좌 수강생 모집 안내", "강사: 홍길동", "경남"),
    ("강사 합격자 발표", "", "경남"),
    ("체육시설 물품 구매 입찰 공고", "강사 휴게실 비품", "경남"),
    ("2026년 하반기 시간강사 모집", "근무지: 부산광역시 해운대구", "부산"),
    # '섬진강사랑의집' 의 '강사' 는 핵심어가 아니고, 수탁 법인을 뽑는 공고다 (하동, 2026-10-04)
    ("장애인거주시설(섬진강사랑의집) 수탁운영법인 모집 공고", "", "경남 하동"),
    ("하동군 노인복지관 민간위탁 수탁기관 공개모집", "", "경남 하동"),
    # 시설 위탁운영자(단체)를 뽑는 공고. 본문에 '청소년지도사' 배치 조건이 있어 잡혔다 (2026-10-14)
    ("의령군 청소년수련관 위탁운영자 모집 공고", "청소년지도사 2급 이상 1명 이상 배치", "경남 의령"),
    ("경상남도 청소년수련원 위탁운영 단체(법인) 모집 공고", "청소년지도사 배치", "경남 고성"),
]


@pytest.mark.parametrize("title,body,region", INCLUDE)
def test_include(title, body, region):
    assert score_posting(title, body, region).score >= 70


@pytest.mark.parametrize("title,body,region", EXCLUDE)
def test_exclude(title, body, region):
    assert score_posting(title, body, region).score < 30


def test_service_contract_not_penalized():
    r = score_posting("2026 직원 교육 운영 용역 입찰 공고 (강사 운영 포함)", "강의 운영 업체 모집", "경남")
    assert not any("조달어" in x for x in r.reasons)


def test_field_and_employment():
    assert guess_field("디지털배움터 스마트폰 교육 강사", "") == "it_digital"
    assert guess_field("수영 강사 모집", "체육센터") == "sports"
    assert guess_employment("시간강사 모집", "") == "시간강사"
    assert guess_employment("외부강사 위촉 공고", "") == "프리랜서"


# --- 2026-09-22 실수집에서 나온 오탐 회귀 테스트 ---

def test_non_instructor_job_titles_are_excluded():
    """제목에 강사 핵심어가 없고 비강사 직종이면, 본문에 '지도자'가 스쳐도 제외한다."""
    assert score_posting("2026년 창원시 청원경찰 채용시험 계획 공고", "체력검정은 지도자 입회하에 실시. 창원시", None).score < 30
    assert score_posting("초등학교 조리원 채용 공고", "지도자 협조. 김해시", None).score < 30


def test_non_instructor_penalty_not_applied_when_title_has_core_word():
    """제목에 강사 핵심어가 있으면 복합 모집일 수 있으므로 감점하지 않는다."""
    r = score_posting("하동국민체육센터 기간제근로자(헬스지도자, 청사관리원, 매표안내원) 채용", "하동군 체육센터", None)
    assert r.score >= 70
    assert not any("비강사" in x for x in r.reasons)


# --- 2026-09-29 실수집에서 나온 오탐 회귀 테스트 ---

def test_fixed_term_worker_without_teaching_word_is_excluded():
    """'기간제근로자'만 적힌 제목은 행정·관리 자리다. 본문에 '지도사'가 있어도 제외한다."""
    assert score_posting("2026년 진해국민체육센터 기간제근로자(초단시간) 채용공고", "생활체육 지도사 협조. 창원시", None).score < 30
    assert score_posting("하동군 청소년방과후아카데미 기간제근로자 채용 공고", "청소년지도사 배치. 하동군", None).score < 30


def test_lesson_word_counts_as_instructor_posting():
    """체육센터는 가르치는 자리를 '수영강습'처럼 강습으로만 적는다. 이때는 강사 공고로 본다."""
    r = score_posting("[마산회원체육센터]기간제근로자(수영강습) 및 대체인력풀 공개경쟁모집 공고", "창원시", None)
    assert r.score >= 70
    assert not any("비강사" in x for x in r.reasons), "제목에 핵심어가 있으므로 비강사 감점은 면제된다"


def test_title_veto_only_fires_without_core_word():
    from gia.classify.rules import title_veto

    assert title_veto("2026년 창원시 청원경찰 채용시험 계획 공고") == "비강사 직종(청원경찰)"
    assert title_veto("하동군 청소년방과후아카데미 기간제근로자 채용 공고") == "비강사 직종(기간제근로자)"
    # 가르치는 자리를 함께 뽑는 공고는 제목만으로 잘라내지 않는다
    assert title_veto("하동국민체육센터 기간제근로자(헬스지도자, 청사관리원) 채용") is None
    assert title_veto("[마산회원체육센터]기간제근로자(수영강습) 공개경쟁모집 공고") is None
    assert title_veto("2026. 금송중학교 시간강사(특수) 채용 공고") is None


def test_person_recruit_with_wichak_is_not_org_recruit():
    """학교의 '개인위탁 외부강사'는 사람을 뽑는 공고다 — '수탁'·'민간위탁' 거르기에 걸리면 안 된다."""
    r = score_posting("2026. 방과후학교 프로그램(뉴스포츠) 개인위탁 외부강사 모집", "", "경남")
    assert r.score >= 70


def test_title_veto_org_recruit_and_false_compound():
    from gia.classify.rules import title_veto
    assert title_veto("장애인거주시설(섬진강사랑의집) 수탁운영법인 모집 공고") == "기관 모집(수탁운영)"
    assert title_veto("섬진강사랑 축제 기간제근로자 채용") == "비강사 직종(기간제근로자)"
    assert title_veto("섬진강 사랑방 프로그램 강사 모집") is None


def test_appointee_list_is_not_a_recruitment():
    """'위촉대상자 공고'는 뽑힌 사람 명단(결과)이다. 강사 핵심어가 있어도 기준 아래로 떨어진다."""
    r = score_posting("2026년 함안군 민방위 교육 강사 위촉대상자 공고", "", "경상남도 함안군")
    assert r.score < 70
    assert score_posting("2026년 함안군 민방위 교육 강사 위촉 공고", "", "경상남도 함안군").score >= 70


def test_title_veto_result_notices_and_org_programs():
    """강사잇다 보류 줄에 남던 비구인 글 (2026-11-01): 결과·일정 안내, 행사, 기관·기업·심사위원 모집."""
    from gia.classify.rules import title_veto
    assert title_veto("진영한빛도서관 2027년 평생학습강좌 강사 채용 서류 전형 합격자 및 면접 심사 안내") == "구인 아님(합격자)"
    assert title_veto("장유도서관 2027년 평생학습강좌 교육강사 채용 서류전형 결과 및 면접시험 계획 공고") == "구인 아님(면접시험)"
    assert title_veto("2026년 경상남도 청소년활동 지도자대회 개최안내") == "구인 아님(개최안내)"
    assert title_veto("「식물생장조절실 제작 및 설치」 제안서 평가위원(후보자) 공개모집 공고") == "구인 아님(평가위원)"
    assert title_veto("2026년 의령군 청년 일경험(인턴) 지원사업 참여기업 모집") == "기관 모집(참여기업)"
    assert title_veto("2027년 장애인일자리사업(장애인편의시설 모니터링) 수행기관 모집 공고") == "기관 모집(수행기관)"
    # 실제 강사 구인은 그대로
    assert title_veto("2026. 영어A 방과후학교 프로그램 개인위탁 모집 공고") is None
    assert title_veto("2027년 칠산서부동 주민자치센터 교양강좌 강사 공개모집 공고") is None
    assert title_veto("초중등 수학 전담 강사") is None


def test_category_cell_counts_as_title_core():
    """경남교육청 구인포털 직종 칸이 강사 직종이면 제목에 '강사'가 없어도 강사 공고다 (2026-11-02)."""
    from gia.classify.rules import score_posting
    r = score_posting("2026.10.19.자 계약제교원(전일제) 채용 공고", "", "김해  ｜ 결원대체강사", "장유고")
    assert r.score >= 70 and "+50 제목 핵심어(결원대체강사)" in r.reasons
    assert score_posting("2026. 단성중학교 디지털튜터 채용 재공고", "", "산청  ｜ 기타각종강사").score >= 70
    # '강사 제외' 직종은 강사 공고가 아니다
    assert score_posting("문산중학교 기간제교사(체육) 채용 공고(2차)", "",
                         "진주  ｜ 기간제교원(강사 제외) 중등기간제교사").score < 30


def test_title_veto_instructor_excluded():
    """제목에 '(강사제외)'가 있으면 강사 공고가 아니다 (남지초 기간제 교원, 2026-11-02)."""
    from gia.classify.rules import title_veto
    assert title_veto("2026학년도 남지초등학교 기간제 교원(강사제외) 채용") == "비강사 직종(강사 제외)"
    assert title_veto("남지초등학교 기간제 교원(강사 제외) 채용(2차) 공고") == "비강사 직종(강사 제외)"
    assert title_veto("2026. 계약제 교원(시간 강사) 채용 공고") is None


def test_rules_2026_11_22_held_rows():
    """강사잇다 보류 14줄 정리 (2026-11-22)."""
    from gia.classify.rules import score_posting, title_veto
    # 고용24 구인 제목·방과후 개인위탁은 채용어로 친다
    assert score_posting("생태복원 훈련교사를 찾습니다.", "", "경남 김해시").score >= 70
    assert score_posting("2026학년도 겨울방학 방과후학교 개인위탁 외부강사 공고", "", "김해").score >= 70
    # 과목·장소 이름의 '공사'·'시설'은 조달어가 아니다 (강사 핵심어 + 채용어가 있을 때)
    r = score_posting("내선 전기공사 산업기사 강사진 모집", "", "경남 김해시")
    assert r.score >= 70 and not any("조달어" in x for x in r.reasons)
    assert any("조달어" in x for x in score_posting("체육관 시설 공사 입찰 공고", "", "경남").reasons)
    # 강사 구인이 아닌 글
    assert title_veto("김해시청소년상담복지센터 시간제 청소년동반자 채용 공고") == "비강사 직종(청소년동반자)"
    assert title_veto("거제시 대중교통정책위원회 위원 모집 공고") == "구인 아님(위원 모집)"
    assert title_veto("2026년 경상남도 청소년지도사 디지털.AI 역량현황 조사 참여 요청") == "구인 아님(조사 참여)"


def test_title_veto_school_support_staff():
    """돌봄전담사·실무원·실무사는 직종 칸이 '기타각종강사'여도 강사 자리가 아니다 (이방초, 2026-11-23)."""
    from gia.classify.rules import title_veto
    assert title_veto("2026. 이방초등학교 집중돌봄교실 겨울방학 중 돌봄전담사 기간제(대체인력) 모집 공고") == "비강사 직종(전담사)"
    assert title_veto("사송초등학교 방과후학교실무원 대체인력 채용 공고") == "비강사 직종(실무원)"
    assert title_veto("조리실무사 대체인력 채용공고") == "비강사 직종(실무사)"
    # 강사 자리는 그대로
    assert title_veto("2026학년도 가람초등학교 기초학력 전담강사 2차 채용 공고") is None
    assert title_veto("돌봄교실 특기 적성 개인 위탁 외부강사 모집 공고") is None


def test_rules_2026_12_13_held_rows():
    """강사잇다 보류 23줄 정리 (2026-12-13)."""
    from gia.classify.rules import score_posting, title_veto
    # 경남교육청 지역 칸의 맨 시군 이름도 경남 지역 점수, '위탁 공고'는 채용어
    r = score_posting("2027학년도 김해합성초병설유치원 방과후과정 특성화활동 위탁 공고", "", "김해  ｜ 방과후학교강사")
    assert r.score >= 70 and "+15 경남 지역" in r.reasons and any("위탁" in x for x in r.reasons)
    assert score_posting("서하초등학교 겨울방학 중 돌봄·방과후학교 프로그램 강사 공고", "방과후학교 프로그램 운영", "함양  ｜ 기타각종강사").score >= 70
    # 유치원 방과후교사
    assert score_posting("2027학년도 살레시오성미유치원 방과후교사 모집", "", "진주  ｜ 기타").score >= 70
    # 기관을 맡기는 위탁은 여전히 거른다
    assert title_veto("의령군 청소년수련관 위탁운영자 모집 공고") == "기관 모집(위탁운영자)"
    assert title_veto("장애인복지관 민간위탁 수탁자 모집") is not None


def test_vendor_contract_vs_individual_entrustment():
    """위탁업체(계약) 공고는 사용자에게만, 개인위탁 외부강사 모집은 강사잇다에 (2026-12-13 요청)."""
    from gia.classify.rules import vendor_contract
    assert vendor_contract("2027. 유치원 방과후 과정 특성화 영역별 활동 위탁 계약 공고")
    assert vendor_contract("2027학년도 김해합성초병설유치원 방과후과정 특성화활동 위탁 공고")
    assert vendor_contract("2027 방과후학교 위탁업체 선정 공고")
    assert not vendor_contract("2027학년도 방과후학교 개인위탁 외부강사 모집 공고")
    assert not vendor_contract("광려중 방과후학교 개인 위탁 외부 강사 모집 공고")
    assert not vendor_contract("하일초 겨울방학중 단체프로그램 외부 위탁 강사 채용 공고")
    assert not vendor_contract("2027학년도 방과후학교 프로그램 강사 모집")


def test_title_veto_funeral_vet_meal_vendor_learners():
    """강사 공고가 아닌데 보류 줄로 남던 글 (2026-12-28 주간 점검)."""
    from gia.classify.rules import title_veto
    assert title_veto("2027년 고전장례식장 단시간 근로자 채용재공고")
    assert title_veto("2027년 공수의사 위촉을 위한 지원 공고")
    assert title_veto("2027년 아주청소년문화의집 방과후아카데미 급식업체 공개모집")
    assert title_veto("함양국민체육센터 겨울방학 수영특강반 모집 공고")
    # 강사 핵심어가 있으면 수강생 문구가 있어도 남긴다. 체육센터 기간제 근로자는 수영강사 자리가 많다
    assert title_veto("2027년 수강생 모집 강사 채용") is None
    assert title_veto("2027년 진동종합복지관 수영장 기간제 근로자 모집 공고") is None
