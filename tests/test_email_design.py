"""메일 템플릿이 사이트와 같은 디자인 토큰을 쓰는지 지킨다."""
from datetime import datetime, timedelta

from gia.extract.deadline import KST
from gia.models import Posting, SourceRef
from gia.report.build import ReportData, is_urgent, render_email

NOW = datetime(2026, 9, 26, 9, 0, tzinfo=KST)


def _posting(title: str, days: int | None) -> Posting:
    dl = (NOW + timedelta(days=days)).replace(hour=23, minute=59) if days is not None else None
    return Posting(
        id=title, canonical_key=title, title=title, org_name="어느대 평생교육원",
        org_type="university", field="어학", employment_type="시간강사", region=["부산"],
        deadline=dl, relevance_score=90,
        sources=[SourceRef(source_id="s", url="https://example.org/1", fetched_at=NOW)],
        first_seen_at=NOW, last_seen_at=NOW,
    )


def test_is_urgent_only_within_window():
    assert is_urgent(_posting("내일", 1), NOW)
    assert is_urgent(_posting("오늘", 0), NOW)
    assert not is_urgent(_posting("멀었다", 9), NOW)
    assert not is_urgent(_posting("마감없음", None), NOW)


def test_email_uses_gangsaitda_daily_report_design():
    """강사잇다 데일리 리포트 꼴(울산판과 같은 디자인, 2026-12-06)."""
    data = ReportData(date_str="2026-09-26 (토)", new=[_posting("신규 공고 하나", 9)], closing_days=3)
    html = render_email(data, NOW, "https://example.org/site/")
    assert "#173072" in html and "#e76310" in html  # 강사잇다 남색 / 주황
    assert "DAILY REPORT" in html and "경남 강사 공고 데일리 리포트" in html
    assert "2026년 9월 26일 (토)" in html
    assert "NanumSquare" in html
    # 지메일은 웹폰트를 막는다. 시스템 한글 폰트로 떨어질 자리가 있어야 한다
    assert "Apple SD Gothic Neo" in html and "Malgun Gothic" in html
    # 본문은 표로 짠다. flex·grid 는 아웃룩에서 깨진다
    assert "<table" in html and "display:flex" not in html and "display:grid" not in html
    assert "https://example.org/site/" in html  # 전체 목록 버튼
    assert "신규 공고 하나" in html and "원문 ↗" in html
    assert "오늘의 메모" in html and "gangsaitda.com" in html


def test_email_marks_closing_soon_with_orange_pill():
    """D-1 이내는 주황 바탕 흰 글씨, 그 밖의 줄에는 마감 임박 표가 없다."""
    urgent = ReportData(date_str="d", closing=[_posting("내일 마감", 1)], closing_days=3)
    calm = ReportData(date_str="d", new=[_posting("여유 있음", 30)], closing_days=3)
    pill = "background:#e76310;color:#ffffff"
    assert pill in render_email(urgent, NOW) and "3일 안에 마감 1건" in render_email(urgent, NOW)
    calm_html = render_email(calm, NOW)
    assert pill not in calm_html and "3일 안에 마감" not in calm_html  # 머리 상자는 '3일 안 마감'이라 겹치지 않는다


def test_email_distribution_merges_other():
    """분야 '기타'와 나머지 묶음이 막대 두 줄로 나오지 않는다."""
    from gia.report.build import _top
    rows = _top(["a"] * 5 + ["b"] * 4 + ["기타"] * 3 + ["c", "d", "e", "f", "g"])
    assert [k for k, _ in rows].count("기타") == 1 and rows[-1] == ("기타", 5)


def test_subject_marks_test_sends():
    """점검 발송은 제목만 보고 진짜 공고 알림과 구별돼야 한다."""
    from gia.report.build import email_subject

    data = ReportData(date_str="2026-09-26 (토)", new=[_posting("공고", 5)], closing_days=3)
    real = email_subject(data, NOW)
    test = email_subject(data, NOW, test=True)
    assert not real.startswith("[테스트]")
    assert test == "[테스트] " + real
    assert "9/26(토)" in real and "신규 1건" in real


def test_weekly_stats_reach_the_email_not_only_the_markdown():
    """월요일 주간 통계가 메일에서만 빠지면 안 된다.

    마크다운·깃허브 이슈에는 나오는데 메일 템플릿이 weekly_md 를 안 그려서
    월요일 메일만 통계가 통째로 빠져 있었다. 메일은 마크다운을 못 그리므로
    같은 값을 Stats 구조체로 받아 표로 그린다.
    """
    from datetime import timedelta

    from gia.stats import compute_stats

    p = _posting("어느 대학 강사 모집", 9)
    weekly = compute_stats([p], NOW, 7)
    data = ReportData(date_str="2026-09-28 (월)", new=[p], closing_days=3, weekly=weekly)
    html = render_email(data, NOW)
    assert "주간 통계" in html
    assert f"{weekly.total}건" in html
    # 통계가 없는 날에는 그 자리가 통째로 빠져야 한다
    assert "주간 통계" not in render_email(ReportData(date_str="d", new=[p], closing_days=3), NOW)


def test_vendor_postings_only_in_email_not_in_markdown_or_sheet(tmp_path):
    """위탁업체 공고는 메일의 '나만 보기' 칸에만. 마크다운(공개 이슈)·강사잇다 양식에는 없다."""
    from gia.models import Status
    from gia.report.build import render_markdown
    from gia.report.gangsaitda import select_postings as sheet_rows
    from gia.store import Store

    vendor = _posting("2027학년도 김해합성초병설유치원 방과후과정 특성화활동 위탁 공고", 9)
    person = _posting("2027학년도 방과후학교 개인위탁 외부강사 모집 공고", 9)
    data = ReportData(date_str="d", new=[person], vendor=[vendor], closing_days=3)
    html = render_email(data, NOW)
    assert "위탁업체 공고 1건" in html and "특성화활동 위탁 공고" in html
    md = render_markdown(data, NOW)
    assert "특성화활동 위탁 공고" not in md and "개인위탁 외부강사" in md
    st = Store(tmp_path)
    for p in (vendor, person):
        p.status = Status.active
        st.upsert(p)
    titles = [p.title for p in sheet_rows(st, NOW)]
    assert person.title in titles and vendor.title not in titles
