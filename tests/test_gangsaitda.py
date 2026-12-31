"""강사잇다 양식 채우기와 그 재료(본문 발췌·백필·항목 추출)."""
from __future__ import annotations

from datetime import datetime, timedelta
from io import BytesIO

import httpx
import pytest
from openpyxl import load_workbook

from gia.extract.deadline import KST
from gia.extract.detail import (
    clean_detail, clean_title, expand_school_name, extract_documents,
    extract_headcount, extract_qualifications, extract_schedule,
)
from gia.models import OrgType, RawPosting, SourceRef, Status
from gia.report.gangsaitda import COLS, TEMPLATE, build_gangsaitda, region_label
from gia.store import Store
from tests.conftest import NOW, make_posting, make_source

# 2026-09-28 러너 덤프에서 옮긴 경남교육청 구인구직포털 본문 (div.bd-view__vcontent div.txt)
MUJIGAE = """2026학년도 무지개초등학교 돌봄교실  특기·적성 프로그램 개인위탁 외부강사 모집 공고
1. 모집강좌: 클레이(1명),영어(1명),책놀이(1명)
2.계약기간: 2026년 10월 16일 ~ 2027년 2월 26일
(학사일정에 따라 변동될 수 있음, 예산 소진 시 미 운영함)
3. 모집 세부 사항
가. 공고 기간：2026. 9. 28.(월) ∼ 2026. 10. 2.(금)
나. 서류 접수：2026. 9. 28.(월) ∼ 2026. 10. 2.(금) 12:00까지
다. 접수 장소：전자 메일 접수(taechan@korea.kr)
사. 문의: 무지개초 돌봄4교실 전화 070-5091-7588(10:30~18:30)
※세부사항은 첨부파일을 참고 바랍니다."""
GYEONGHAE = """2026학년도 경해여자고등학교에 근무할 결원대체강사(전일제 강사)를 다음과 같이 채용 공고합니다.
1. 채용과목 및 응모 자격
가. 채용과목 : 국어
나. 채용인원 : 1명
다. 응모자격 : 해당 교과목 교사 자격증 소지자(단, 남자는 병역을 필하였거나 면제자)
2. 임용 기간 : 2026. 10. 12. ~ 2026. 10. 22.(주 16차시)
3. 제출서류
◦ 응시원서 1부(붙임서식, 사진첨부, 연락 가능한 전화번호 반드시 기재)
◦ 자기소개서 1부(붙임서식)
4. 접수기간 및 접수처
가. 접수기간 : 2026. 09. 22.(화) ～ 2026. 09. 28.(월) 11:00까지
나. 접수방법 : 학교 이메일 접수(gyeonghae@hanmail.net)
5. 전형 방법 및 일시
마. 기타 자세한 사항은 경해여자고등학교(☎055-746-4183)로 문의하시기 바랍니다."""
DAEJIN = """2026. 대진초 집중돌봄교실 특기적성 프로그램 외부 강사 모집 재공고
-접수기간: 2026. 9. 21.(월) ~ 2026. 9. 28.(월)
-접수방법: 대진초 교무실 직접 접수 또는 전자메일 접수
*자세한 사항은 첨부물을 참조 하시기 바랍니다."""


# ---- 항목 추출 -------------------------------------------------------

def test_extract_from_real_school_postings():
    assert extract_schedule(MUJIGAE) == "2026년 10월 16일 ~ 2027년 2월 26일"
    assert extract_headcount(MUJIGAE) == 3  # 클레이·영어·책놀이 각 1명

    assert extract_schedule(GYEONGHAE) == "2026. 10. 12. ~ 2026. 10. 22.(주 16차시)"
    assert extract_headcount(GYEONGHAE) == 1
    assert extract_qualifications(GYEONGHAE) == ["해당 교과목 교사 자격증 소지자(단, 남자는 병역을 필하였거나 면제자)"]
    assert extract_documents(GYEONGHAE).startswith("응시원서 1부")
    assert "자기소개서 1부" in extract_documents(GYEONGHAE)


def test_extract_leaves_blank_when_body_points_to_attachment():
    """'첨부 참조'만 있는 공고에서 일정을 지어내지 않는다."""
    assert extract_schedule(DAEJIN) == ""
    assert extract_headcount(DAEJIN) is None


def test_clean_detail_drops_board_chrome():
    text = "강사 모집\n목록\n미리보기\n1. 모집분야: 요가\n[전화번호]\n무지개초 문의처:"
    assert clean_detail(text, title="강사 모집") == "1. 모집분야: 요가"


@pytest.mark.parametrize("raw,expected", [
    ("2026. 대진초 집중돌봄교실 특기적성 외부 강사 모집", "대진초 집중돌봄교실 특기적성 외부 강사 모집"),
    ("2026년 한일여고 방과후학교(금융) 외부강사 모집공고", "한일여고 방과후학교(금융) 외부강사 모집공고"),
    ("2026학년도 가람초 계약제교원 채용 공고", "가람초 계약제교원 채용 공고"),
    ("2026. 2학기 돌봄교실 특기적성(~10.2.) 강사 모집", "돌봄교실 특기적성 강사 모집"),
    ("경해여자고등학교 결원대체강사(국어) 채용 공고(4차)", "경해여자고등학교 결원대체강사(국어) 채용 공고(4차)"),
])
def test_clean_title_strips_dates_only(raw, expected):
    assert clean_title(raw) == expected


@pytest.mark.parametrize("org,expected", [
    ("경해여자고", "경해여자고등학교"), ("한일여고", "한일여자고등학교"), ("대진초", "대진초등학교"),
    ("거창중", "거창중학교"), ("양산교육지원청", "양산교육지원청"), ("금송중학교", "금송중학교"),
])
def test_expand_school_name(org, expected):
    assert expand_school_name(org) == expected


def test_region_label():
    assert region_label(["창원"]) == "경남 창원시"
    assert region_label(["하동"]) == "경남 하동군"
    assert region_label(["경남"]) == "경남"
    assert region_label([]) == "경남"


# ---- 양식 채우기 ------------------------------------------------------

def _store(tmp_path, *postings) -> Store:
    st = Store(tmp_path)
    for p in postings:
        st.upsert(p)
    return st


def test_build_fills_template_and_holds_incomplete_rows(tmp_path):
    later = NOW + timedelta(days=10)
    full = make_posting("2026. 무지개초 돌봄교실 외부강사 모집", org="무지개초", deadline=later,
                        org_type=OrgType.edu_office, region=["진주"], body_excerpt=MUJIGAE,
                        status=Status.active)
    no_body = make_posting("대진초 집중돌봄교실 외부 강사 모집", org="대진초", deadline=later - timedelta(days=5),
                           org_type=OrgType.edu_office, region=["김해"], body_excerpt=DAEJIN, status=Status.active)
    doubtful = make_posting("청소년방과후아카데미 운영 인력 채용", org="하동군", deadline=later,
                            region=["하동"], body_excerpt=GYEONGHAE, flags=["판별유보"], relevance_score=60,
                            status=Status.active)
    expired = make_posting("지난 공고", deadline=NOW - timedelta(days=1), body_excerpt=MUJIGAE, status=Status.expired)
    # 규칙이 생기기 전에 저장된 결과 안내 글은 보류로도 싣지 않는다 (title_veto)
    result = make_posting("장유도서관 평생학습강좌 강사 채용 서류전형 결과 및 면접시험 계획 공고", org="김해시",
                          region=["김해"], flags=["판별유보"], relevance_score=35, status=Status.active)

    blob, ready, held = build_gangsaitda(_store(tmp_path, full, no_body, doubtful, expired, result), NOW)
    assert (ready, held) == (2, 1)  # 수업 일정을 못 찾은 줄도 '원문 공고 참고'로 올린다

    wb = load_workbook(BytesIO(blob))
    assert wb.sheetnames == ["공고", "예시", "안내"]  # 예시·안내 시트는 그대로
    assert wb["예시"]["A2"].value == "방과후 로봇과학 강사 모집"
    ws = wb["공고"]
    assert [c.value for c in ws[1]][:13] == COLS
    assert ws["N1"].value == "처리" and ws["O1"].value == "메모"

    mujigae = next(r for r in range(2, ws.max_row + 1) if ws.cell(r, 1).value.startswith("무지개초"))
    row = {h: ws.cell(mujigae, i + 1).value for i, h in enumerate(COLS + ["처리", "메모"])}
    assert row["제목"] == "무지개초 돌봄교실 외부강사 모집"  # 연도 머리 뺌
    assert row["기관명"] == "무지개초등학교"
    assert row["지역"] == "경남 진주시"
    assert row["마감일"] == later.date().isoformat()  # 문자열, 양식 예시와 같은 꼴
    assert row["수업 일정"] == "2026년 10월 16일 ~ 2027년 2월 26일"
    assert "1. 모집강좌: 클레이(1명)" in row["상세 내용"]
    assert row["모집 인원"] == 3
    assert row["지원 이메일"] is None  # 가리지 않은 메일을 공개 저장소에 쌓지 않으려고 비워 둔다
    assert row["원문 링크"].startswith("https://")
    assert row["처리"] is None
    assert ws.cell(mujigae, 6).alignment.wrap_text  # 칸 안 줄바꿈이 보이게

    held_rows = {ws.cell(r, 1).value: (ws.cell(r, 14).value, ws.cell(r, 15).value) for r in (2, 3, 4)}
    assert held_rows["대진초 집중돌봄교실 외부 강사 모집"][0] is None
    daejin = next(r for r in (2, 3, 4) if ws.cell(r, 1).value.startswith("대진초"))
    assert ws.cell(daejin, 5).value == "원문 공고 참고"
    assert held_rows["청소년방과후아카데미 운영 인력 채용"][0] == "보류"
    assert "판별 유보" in held_rows["청소년방과후아카데미 운영 인력 채용"][1]
    assert ws.max_row == 4  # 마감 지난 공고는 싣지 않는다


def test_build_refuses_changed_template(tmp_path):
    wb = load_workbook(TEMPLATE)
    wb["공고"]["D1"] = "접수마감"
    changed = tmp_path / "changed.xlsx"
    wb.save(changed)
    with pytest.raises(ValueError, match="칸 이름"):
        build_gangsaitda(_store(tmp_path), NOW, template=changed)


# ---- 본문 저장·백필 ---------------------------------------------------

def test_merge_carries_body_excerpt():
    from gia.dedupe import merge
    old = make_posting("요가 강사 모집")
    new = make_posting("요가 강사 모집", body_excerpt="1. 계약기간: 2026. 11. 1. ~ 12. 31.")
    merged, changed = merge(old, new, NOW)
    assert merged.body_excerpt.startswith("1. 계약기간")
    assert changed is False  # 본문을 채운 것만으로 '변경 공고' 알림을 내지 않는다


def test_content_selector_narrows_stored_excerpt(settings):
    from gia.collectors.base import HttpClient
    from gia.collectors.html_list import HtmlListAdapter
    from gia.models import RawListing
    from gia.pipeline import body_excerpt

    page = ("<html><body><div class='v'><dl><dt>전화번호</dt><dd>055-000-0000</dd></dl>"
            "<div class='txt'><p>1. 계약기간: 2026. 11. 1. ~ 12. 31.</p><p>접수: a@school.kr</p></div></div></body></html>")
    http = HttpClient(settings.collector, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, text=page, headers={"content-type": "text/html; charset=utf-8"})))
    cfg = make_source("gne", type="html_list", list_url="https://x.org/list", row_selector="tr",
                      detail={"fetch": True, "body_selector": "div.v", "content_selector": "div.v div.txt"})
    raw = HtmlListAdapter(cfg, http, settings.collector).fetch_detail(
        RawListing(source_id="gne", title="t", url="https://x.org/view/1"))
    assert "055-000-0000" in raw.body_text  # 판별용 본문은 머리 표까지
    excerpt = body_excerpt(raw)
    assert excerpt.startswith("1. 계약기간") and "055" not in excerpt
    assert "[이메일]" in excerpt and "a@school.kr" not in excerpt  # 공개 저장소에 들어가므로 가린다
    http.close()


def test_backfill_fills_old_postings_by_url(tmp_path, settings):
    from gia.pipeline import SourceOutcome, backfill_bodies
    from gia.models import SourceRunResult

    old = make_posting("요가 강사 모집", status=Status.active,
                       sources=[SourceRef(source_id="gne", url="https://x.org/view/9", fetched_at=NOW)])
    other = make_posting("다른 소스 공고", status=Status.active)  # source_id='src' — 건드리지 않는다
    gone = make_posting("마감 공고", status=Status.expired,
                        sources=[SourceRef(source_id="gne", url="https://x.org/view/8", fetched_at=NOW)])
    store = _store(tmp_path, old, other, gone)

    class Stub:
        calls: list[str] = []

        def fetch_detail(self, listing):
            self.calls.append(listing.url)
            return RawPosting(**listing.model_dump(), body_text="2. 계약기간: 2026. 11. 1. ~ 12. 31.\n접수: a@b.kr",
                              fetched_at=NOW)

    stub = Stub()
    out = SourceOutcome(result=SourceRunResult(source_id="gne"))
    backfill_bodies(make_source("gne"), stub, store, out, None, settings.collector, t0=__import__("time").monotonic())
    assert stub.calls == ["https://x.org/view/9"]
    assert store.postings[old.canonical_key].body_excerpt.startswith("2. 계약기간")
    assert store.postings[other.canonical_key].body_excerpt == ""
    assert out.result.detail_fetched == 1

    # 한 번 채운 공고는 다시 열지 않는다
    stub.calls.clear()
    backfill_bodies(make_source("gne"), stub, store, out, None, settings.collector, t0=__import__("time").monotonic())
    assert stub.calls == []


def test_report_email_attaches_gangsaitda_file(tmp_path, monkeypatch):
    """--send 경로에서 요약 엑셀과 강사잇다 양식이 함께 붙고, 본문에 줄 수가 적힌다."""
    import gia.notify.email as email_mod
    from gia import __main__ as cli

    sent: dict = {}

    def fake_send(cfg, subject, html, text, smtp_factory=None, attachments=None):
        sent["names"] = [n for n, _ in attachments or []]
        sent["html"] = html
        return 1

    monkeypatch.setattr(email_mod, "send_email", fake_send)
    for k, v in {"SMTP_HOST": "smtp.example.org", "EMAIL_TO": "me@example.org"}.items():
        monkeypatch.setenv(k, v)
    import shutil
    from pathlib import Path
    repo = Path(cli.__file__).resolve().parents[1]
    work = tmp_path / "work"
    shutil.copytree(repo / "config", work / "config")
    (work / "data").mkdir()
    settings_file = work / "config" / "settings.yaml"
    text = settings_file.read_text(encoding="utf-8")
    import re as _re
    settings_file.write_text(_re.sub(r"channels:\s*\[[^\]]*\]", "channels: [email]", text), encoding="utf-8")
    monkeypatch.chdir(work)

    rc = cli.main(["report", "--send", "--no-mark"])
    assert rc == 0
    assert any(n.startswith("경남_강사구인공고_") for n in sent["names"])
    assert any(n.startswith("강사잇다_공고_") for n in sent["names"])
    assert "강사잇다 양식 첨부" in sent["html"]


def test_excerpt_keeps_attachment_text_when_content_selector_used():
    """본문 칸은 제목 한 줄이고 내용이 HWP 첨부에 있는 곳(창원시설공단): 발췌에 첨부 글을 붙인다."""
    from gia.pipeline import body_excerpt
    raw = RawPosting(source_id="cw_fmc", title="t", url="https://x.org/1", fetched_at=NOW,
                     body_text="작성자 홍길동\n요가 강사 모집\n\n[첨부: 공고.hwp]\n1. 계약기간: 2026. 11. 1. ~ 12. 31.",
                     extra={"content_text": "요가 강사 모집",
                            "attachment_text": "[첨부: 공고.hwp]\n1. 계약기간: 2026. 11. 1. ~ 12. 31."})
    ex = body_excerpt(raw)
    assert ex.startswith("요가 강사 모집")
    assert "1. 계약기간" in ex
    assert "홍길동" not in ex  # 작성자 실명은 본문 칸 밖이라 저장하지 않는다


def test_empty_content_does_not_fall_back_to_page_chrome():
    """본문 칸이 비어도 작성자 실명이 있는 전체 틀로 물러나지 않는다(늘푸른전당, 2026-09-28)."""
    from gia.pipeline import body_excerpt
    raw = RawPosting(source_id="cw_fmc", title="t", url="https://x.org/1", fetched_at=NOW,
                     body_text="작성자\n정민경\n본문\n이전글\n다른 공고", extra={"content_text": ""})
    assert body_excerpt(raw) == ""


def test_clean_detail_drops_attachment_markers():
    assert clean_detail("[첨부: %EC%9D%91.hwp]\n1. 모집분야: 요가") == "1. 모집분야: 요가"


def test_test_email_sends_mail_only(tmp_path, monkeypatch):
    """--channels email 이면 설정에 github 가 있어도 이슈를 열지 않고, --no-mark 는 제목에 [테스트]를 단다."""
    import re as _re
    import shutil
    from pathlib import Path

    import gia.notify.email as email_mod
    import gia.notify.github_issue as issue_mod
    from gia import __main__ as cli

    sent: dict = {}
    monkeypatch.setattr(email_mod, "send_email",
                        lambda cfg, subject, html, text, smtp_factory=None, attachments=None: sent.setdefault("subject", subject) and 1)
    monkeypatch.setattr(issue_mod, "send_issue", lambda *a, **k: pytest.fail("테스트 메일이 이슈를 열었다"))
    for k, v in {"SMTP_HOST": "smtp.example.org", "EMAIL_TO": "me@example.org",
                 "GITHUB_REPOSITORY": "o/r", "GITHUB_TOKEN": "t"}.items():
        monkeypatch.setenv(k, v)
    repo = Path(cli.__file__).resolve().parents[1]
    work = tmp_path / "work"
    shutil.copytree(repo / "config", work / "config")
    (work / "data").mkdir()
    f = work / "config" / "settings.yaml"
    f.write_text(_re.sub(r"channels:\s*\[[^\]]*\]", "channels: [github, email]", f.read_text(encoding="utf-8")), encoding="utf-8")
    monkeypatch.chdir(work)

    assert cli.main(["report", "--send", "--no-mark", "--notify-test", "--channels", "email"]) == 0
    assert sent["subject"].startswith("[테스트]")


# --- 2026-09-29: 첨부에서 수업 일정을 찾지 못하던 원인들 ---

def test_hwp_private_use_bullet_is_treated_as_bullet():
    """HWP 는 글머리 기호를 윙딩 글꼴의 사용자 지정 영역에 넣는다(U+F06D 등).

    김해시 진영한빛도서관 공고의 첨부가 그렇다. 이 글자를 글머리로 보지 않으면
    '계약 기간 : …' 줄이 항목으로 잡히지 않아 수업 일정이 빈칸으로 남았다.
    """
    body = " 계약 기간 : 2027. 01. ~ 12. (1년)\n 강의횟수 : 주 1~2회"
    assert extract_schedule(body) == "2027. 01. ~ 12. (1년)"


def test_filename_comes_from_query_when_path_has_none():
    """'download.asp?file=공고문.pdf' 꼴로 주는 곳이 있다.

    경로만 보면 확장자가 '.asp' 라 형식을 모르는 파일로 버려진다. (이 꼴을 쓰는
    통영국제음악재단은 정작 robots.txt 가 그 경로를 막아 첨부를 읽지 않는다 —
    docs/SOURCE_STATUS.md 참고. 이름 인식은 그와 별개로 맞아야 한다.)
    """
    from gia.extract.attachments import file_extension, filename_from_url

    url = "https://timf.org/site/download.asp?bid=1&file=2026+%EA%B3%B5%EA%B3%A0%2Epdf"
    assert file_extension(filename_from_url(url)) == ".pdf"
    # 경로에 이름이 있으면 그것을 그대로 쓴다
    assert filename_from_url("https://x/a/공고문.hwp") == "공고문.hwp"


def test_notice_attachment_is_read_before_blank_form():
    """첨부는 몇 개까지만 읽는다. 빈 응시원서가 그 칸을 다 쓰면 일정도 자격도 안 나온다."""
    from gia.pipeline import _attachment_rank

    names = [
        "[서식7] 방과후학교 프로그램 운영 제안서.hwp",
        "도급강사 지원서류응시원서 등 8종.hwp",
        "2026.방과후학교외부강사(금융)채용공고.hwp",
    ]
    assert sorted(names, key=_attachment_rank)[0] == "2026.방과후학교외부강사(금융)채용공고.hwp"
    # 이름에 '공고'가 함께 있으면 서식으로 밀어내지 않는다
    assert _attachment_rank("강사 모집 공고 및 서식.hwp") < _attachment_rank("응시원서.hwp")

def test_once_daily_skips_second_report_same_day(tmp_path, monkeypatch):
    """수집 직후 실행과 예비 예약 실행이 겹쳐도 메일은 하루 한 번만 나간다."""
    import re as _re
    import shutil
    from pathlib import Path

    import gia.notify.email as email_mod
    from gia import __main__ as cli

    sent: list[str] = []
    monkeypatch.setattr(email_mod, "send_email",
                        lambda cfg, subject, html, text, smtp_factory=None, attachments=None: sent.append(subject) or 1)
    for k, v in {"SMTP_HOST": "smtp.example.org", "EMAIL_TO": "me@example.org"}.items():
        monkeypatch.setenv(k, v)
    repo = Path(cli.__file__).resolve().parents[1]
    work = tmp_path / "work"
    shutil.copytree(repo / "config", work / "config")
    (work / "data").mkdir()
    f = work / "config" / "settings.yaml"
    f.write_text(_re.sub(r"channels:\s*\[[^\]]*\]", "channels: [email]", f.read_text(encoding="utf-8")), encoding="utf-8")
    monkeypatch.chdir(work)

    assert cli.main(["report", "--send", "--once-daily"]) == 0
    assert cli.main(["report", "--send", "--once-daily"]) == 0
    assert len(sent) == 1
    # 손으로 돌리면(--once-daily 없이) 다시 보낸다
    assert cli.main(["report", "--send"]) == 0
    assert len(sent) == 2


def test_reported_on_uses_kst_date(tmp_path):
    from datetime import date
    from gia.store import Store
    s = Store(tmp_path)
    assert not s.reported_on(date(2026, 9, 29))
    s.state["last_report_at"] = "2026-09-28T16:30:00+00:00"  # 09-29 01:30 KST
    assert s.reported_on(date(2026, 9, 29))
    assert not s.reported_on(date(2026, 9, 28))


def test_missing_schedule_and_detail_fall_back_but_deadline_holds(tmp_path):
    """수업 일정·상세 내용은 원문 안내로 채우고, 마감일이 없으면 보류로 남긴다 (2026-10-17)."""
    from gia.report.gangsaitda import hold_reason, to_row

    p = make_posting("2026 시민강좌 강사 모집", org="창원시", deadline=None, region=["창원"], body_excerpt="",
                     status=Status.active)
    row = to_row(p)
    assert row["수업 일정"] == "원문 공고 참고"
    assert row["상세 내용"].startswith("시민강좌 강사 모집") and "원문 공고:" in row["상세 내용"]
    why = hold_reason(p, row)
    assert "마감일" in why and "수업 일정" not in why and "상세 내용" not in why


def test_held_deadline_cell_says_check_notice(tmp_path):
    """마감일을 못 찾은 보류 줄: 마감일 칸에 노란 '공고문 확인', 메모에 할 일 (2026-10-24)."""
    p = make_posting("2026 통영시민오케스트라 교육강사(플루트) 모집 공고", org="통영국제음악재단", deadline=None,
                     region=["통영"], body_excerpt="통영시민오케스트라 교육강사를 모집합니다. 1. 모집분야: 플루트",
                     flags=["첨부추출실패"], status=Status.active)
    blob, ready, held = build_gangsaitda(_store(tmp_path, p), NOW)
    assert (ready, held) == (0, 1)
    ws = load_workbook(BytesIO(blob))["공고"]
    cell = ws.cell(2, COLS.index("마감일") + 1)
    assert cell.value == "공고문 확인" and cell.fill.fgColor.rgb.endswith("FFF2CC")
    assert ws.cell(2, 14).value == "보류"
    assert "첨부(공고문)를 자동으로 읽지 못했어요" in ws.cell(2, 15).value


def test_undated_rows_drop_after_two_weeks(tmp_path):
    """마감일 없는 공고는 게시 뒤 2주가 지나면 양식에서 뺀다 (2026-10-27)."""
    from datetime import date

    fresh = make_posting("A초 방과후 강사 모집", org="A초", deadline=None, posted_at=NOW.date() - timedelta(days=5),
                         body_excerpt="강사 모집", status=Status.active)
    old = make_posting("B초 방과후 강사 모집", org="B초", deadline=None, posted_at=NOW.date() - timedelta(days=20),
                       body_excerpt="강사 모집", status=Status.active)
    dated = make_posting("C초 방과후 강사 모집", org="C초", deadline=NOW + timedelta(days=3),
                         posted_at=NOW.date() - timedelta(days=30), body_excerpt="강사 모집", status=Status.active)
    from gia.report.gangsaitda import select_postings
    titles = {p.title for p in select_postings(_store(tmp_path, fresh, old, dated), NOW)}
    assert titles == {"A초 방과후 강사 모집", "C초 방과후 강사 모집"}


def test_http_source_link_is_kept():
    """시군 새올은 http:// 주소만 있다. 원문 링크를 빼면 사이트에 '원문 공고 보기'가 없다 (2026-11-04 창녕군)."""
    from gia.report.gangsaitda import to_row
    p = make_posting("장애인생활체육지도자 채용", org="창녕군", deadline=NOW + timedelta(days=5), now=NOW,
                     sources=[SourceRef(source_id="changnyeong",
                                        url="http://eminwon.cng.go.kr/emwp/gov/mogaha/ntis/web/ofr/action/OfrAction.do?x=1",
                                        fetched_at=NOW)])
    assert to_row(p)["원문 링크"].startswith("http://eminwon.cng.go.kr/")


def test_until_filled_gets_listing_end_date_and_note(tmp_path):
    """'채용 시까지' 공고는 마감일 칸에 싣는 기간의 끝날(게시 뒤 2주)을 적고 바로 올린다 (2026-11-22)."""
    from datetime import date

    from gia.models import DeadlineType
    from gia.report.gangsaitda import UNTIL_FILLED_NOTE, hold_reason, to_row
    p = make_posting("영어강사 모집", org="파인슐레", deadline_type=DeadlineType.until_filled, deadline_text="상시채용",
                     posted_at=date(2026, 11, 17), region=["사천"], body_excerpt="담당업무 영유아 영어교육",
                     status=Status.active)
    row = to_row(p)
    assert row["마감일"] == "2026-12-01"
    assert row["상세 내용"].endswith(UNTIL_FILLED_NOTE)
    assert hold_reason(p, row) == ""


def test_held_by_old_rules_is_released_when_rules_now_agree():
    """수집 때 판별유보였어도 지금 규칙으로 확실하면 보류를 푼다. 여전히 애매하면 보류로 둔다."""
    from gia.report.gangsaitda import hold_reason, to_row
    later = NOW + timedelta(days=5)
    lifted = make_posting("2026학년도 겨울방학 방과후학교 개인위탁 외부강사 공고", org="율하중", deadline=later,
                          region=["김해"], flags=["판별유보"], relevance_score=60, status=Status.active,
                          body_excerpt="율하중학교에서는 방과후학교 프로그램 위탁강사를 모집하오니")
    assert hold_reason(lifted, to_row(lifted)) == ""
    still = make_posting("2026년 시민생활체육관 기간제(초단시간)근로자 채용공고", org="창원시설공단", deadline=later,
                         region=["창원"], flags=["판별유보"], relevance_score=60, status=Status.active,
                         body_excerpt="1. 모집인원: 2명")
    assert "판별 유보" in hold_reason(still, to_row(still))


def test_qualifications_stop_at_bare_number_heading():
    """hwp 공고문의 '3 선정 방법'·'3'·'선정 방법' 줄이 지원 자격에 섞이지 않는다 (김해 북부동, 2026-12-31)."""
    from gia.extract.detail import extract_documents, extract_qualifications
    body = ("2 응모 자격\n2\n응모 자격\n\uf06d 해당 분야 자격증 소지자\n\uf06d 해당 분야 교육 및 지도 실무경력이 있는 자\n"
            "3 선정 방법\n3\n선정 방법\n\uf06d 선정기준: 자체 선정기준에 의함\n"
            "5 제출 서류\n5\n제출 서류\n- 강사지원서 1부\n- 강의계획서 1부\n6 기타사항\n6\n기타사항\n- 제출된 서류는 반환하지 않음\n")
    assert extract_qualifications(body) == ["해당 분야 자격증 소지자", "해당 분야 교육 및 지도 실무경력이 있는 자"]
    assert extract_documents(body) == "강사지원서 1부, 강의계획서 1부"
    # 표 칸의 숫자('1')·'1명'은 절 머리가 아니다
    table = "자격\n수영\n1\n1명\n생활스포츠지도사 2급 이상\n"
    assert extract_qualifications(table)[-1] == "생활스포츠지도사 2급 이상"
