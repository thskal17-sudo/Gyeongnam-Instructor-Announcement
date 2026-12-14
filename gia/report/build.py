"""일일 리포트 생성 (docs/DESIGN.md 9절, docs/DAILY_REPORT_TEMPLATE.md)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from jinja2 import Environment, PackageLoader, select_autoescape

from ..config import ConfigBundle
from ..classify.rules import title_veto, vendor_contract
from ..extract.deadline import KST
from ..models import FIELD_NAMES, ORG_TYPE_ORDER, Posting, RunLog, Status
from ..stats import Stats, compute_stats
from ..store import Store

_WEEKDAYS = "월화수목금토일"


@dataclass
class ReportData:
    date_str: str
    closing: list[Posting] = field(default_factory=list)
    new: list[Posting] = field(default_factory=list)
    updated: list[Posting] = field(default_factory=list)
    # 위탁업체 공고: 메일에만 따로 싣는다. 마크다운(공개 깃허브 이슈·사이트)·텔레그램에는 넣지 않는다
    vendor: list[Posting] = field(default_factory=list)
    run: RunLog | None = None
    source_names: dict[str, str] = field(default_factory=dict)
    source_types: dict[str, str] = field(default_factory=dict)  # 수집 현황을 기관 유형별로 묶는다(메일)
    telegram_max_items: int = 15
    closing_days: int = 3
    repo_url: str = ""
    overview: str | None = None
    weekly_md: str | None = None
    weekly: "Stats | None" = None   # 메일은 마크다운을 못 그린다. 같은 값을 구조체로도 들고 간다

    def keys(self) -> list[str]:
        return [p.canonical_key for p in self.closing + self.new + self.updated + self.vendor]


def select_postings(bundle: ConfigBundle, store: Store, now: datetime) -> ReportData:
    rs = bundle.settings.report
    # '3일 이내'는 날짜로 센다. 지금 시각에 N일을 더하면 마감이 그날 23:59 인 공고가
    # 창 밖으로 밀려, D-3 짜리가 하루 늦은 D-2 에야 처음 뜬다. 한국 공고는 마감이
    # 23:59 인 경우가 대부분이라 사실상 경고가 하루씩 늦어진다. dday() 와 site.py 의
    # urgent 표시도 날짜 차이로 재므로, 여기만 시각 기준이면 표시와 선별이 어긋난다.
    horizon = (now.astimezone(KST) + timedelta(days=rs.closing_soon_days)).replace(
        hour=23, minute=59, second=59, microsecond=999999)
    closing: list[Posting] = []
    new: list[Posting] = []
    updated: list[Posting] = []
    vendor: list[Posting] = []
    for p in store.values():
        if (p.status == Status.expired or (p.deadline and p.deadline < now) or "피드백제외" in p.flags
                or title_veto(p.title)):  # 규칙이 생기기 전에 저장된 합격자 안내·기관 모집 글
            continue
        if p.removed_at is not None:  # 원문에서 내려간 공고 (pipeline.check_removed)
            continue
        if vendor_contract(p.title):
            if (p.deadline and p.deadline <= horizon) or p.status in (Status.new, Status.updated):
                vendor.append(p)
            continue
        if p.deadline and p.deadline <= horizon:
            closing.append(p)
            continue
        if p.status == Status.new:
            new.append(p)
        elif p.status == Status.updated:
            updated.append(p)
    closing.sort(key=lambda p: p.deadline)  # type: ignore[arg-type]
    new.sort(key=lambda p: _new_sort_key(p, bundle))
    updated.sort(key=lambda p: p.last_seen_at, reverse=True)
    names = {s.id: s.name for s in bundle.sources}
    d = now.astimezone(KST)
    weekly = compute_stats(store.values(), now, 7) if rs.weekly_stats_weekday == d.weekday() else None
    return ReportData(
        date_str=f"{d:%Y-%m-%d} ({_WEEKDAYS[d.weekday()]})",
        closing=closing, new=new, updated=updated, vendor=sorted(vendor, key=lambda p: (p.deadline is None, p.deadline or now)),
        run=store.last_run(), source_names=names,
        source_types={x.id: x.org_type.value for x in bundle.sources},
        telegram_max_items=rs.telegram_max_items, closing_days=rs.closing_soon_days,
        weekly_md=weekly.to_markdown() if weekly else None, weekly=weekly,
        repo_url=bundle.settings.collector.user_agent.split("+")[-1].rstrip(")") if "+" in bundle.settings.collector.user_agent else "",
    )


def _new_sort_key(p: Posting, bundle: ConfigBundle):
    w = bundle.settings.interests.weights.get(p.field, 1.0)
    kw_bonus = 10 if any(k in p.title for k in bundle.settings.interests.keywords) else 0
    dl = p.deadline.timestamp() if p.deadline else float("inf")
    return (-(w * p.relevance_score + kw_bonus), dl, ORG_TYPE_ORDER.index(p.org_type.value))


# ---- rendering ---------------------------------------------------------
def _env() -> Environment:
    env = Environment(loader=PackageLoader("gia.report", "templates"), autoescape=select_autoescape(["html"]), trim_blocks=True, lstrip_blocks=True)
    env.filters["field_name"] = lambda code: FIELD_NAMES.get(code, code)
    env.filters["deadline_str"] = deadline_str
    env.filters["dday"] = dday
    env.filters["region_str"] = lambda r: ", ".join(r) if r else "지역 미상"
    return env


def deadline_str(p: Posting) -> str:
    if p.deadline_type.value == "until_filled":
        return "채용 시까지"
    if not p.deadline:
        return "확인 필요"  # 템플릿이 앞에 "마감 "을 붙인다
    d = p.deadline.astimezone(KST)
    s = f"{d.month:02d}.{d.day:02d}({_WEEKDAYS[d.weekday()]})"
    if not (d.hour == 23 and d.minute == 59):
        s += f" {d:%H:%M}"
    return s


def dday(p: Posting, now: datetime | None = None) -> str:
    if not p.deadline:
        return ""
    now = now or datetime.now(KST)
    days = (p.deadline.astimezone(KST).date() - now.astimezone(KST).date()).days
    return "D-DAY" if days == 0 else f"D-{days}"


def render_markdown(data: ReportData, now: datetime) -> str:
    env = _env()
    env.filters["dday"] = lambda p: dday(p, now)
    return env.get_template("report.md.j2").render(r=data, now=now)


def render_telegram(data: ReportData, now: datetime) -> str:
    env = _env()
    env.filters["dday"] = lambda p: dday(p, now)
    return env.get_template("telegram.html.j2").render(r=data, now=now)


def is_urgent(p: Posting, now: datetime, days: int = 3) -> bool:
    """마감이 코앞이면 메일에서 빨갛게 세운다. site.py 의 .urgent 와 같은 기준."""
    if not p.deadline:
        return False
    left = (p.deadline.astimezone(KST).date() - now.astimezone(KST).date()).days
    return 0 <= left <= days


def _place(p: Posting) -> str:
    """메일 표의 지역 칸: 첫 시군('김해'), 시군이 없으면 '경남'."""
    from ..normalize import SIGUN_SUFFIX
    return next((r for r in p.region or [] if r in SIGUN_SUFFIX), "경남")


def _top(values: list[str], n: int = 6) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for v in values:
        counts[v] = counts.get(v, 0) + 1
    rest = counts.pop("기타", 0)  # 분야 '기타'와 나머지 묶음이 두 줄로 나오지 않게 한 줄로 모은다
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    if len(ranked) + (1 if rest else 0) > n:
        rest += sum(c for _, c in ranked[n - 1:])
        ranked = ranked[: n - 1]
    return ranked + ([("기타", rest)] if rest else [])


def _status_rows(data: ReportData) -> tuple[list[tuple[str, int, int, int]], tuple[int, int, int], list[str]]:
    """수집 현황을 기관 유형별로: (구분, 수집처, 정상, 신규). 미설정·꺼진 소스는 세지 않는다."""
    from ..stats import ORG_TYPE_NAMES
    if not data.run:
        return [], (0, 0, 0), []
    groups: dict[str, list] = {}
    failed: list[str] = []
    for s in data.run.sources:
        if s.status == "unconfigured":
            continue
        name = ORG_TYPE_NAMES.get(data.source_types.get(s.source_id, ""), "기타")
        groups.setdefault(name, []).append(s)
        if s.status == "fail":
            failed.append(data.source_names.get(s.source_id, s.source_id))
    rows = []
    for name, ss in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        ok = sum(1 for s in ss if s.status in ("ok", "empty", "skipped"))
        rows.append((name, len(ss), ok, sum(s.new for s in ss)))
    total = (sum(r[1] for r in rows), sum(r[2] for r in rows), sum(r[3] for r in rows))
    return rows, total, failed


def render_email(data: ReportData, now: datetime, site_url: str = "",
                 active_total: int | None = None, attached: bool = False,
                 gangsaitda: tuple[int, int] | None = None, active: list[Posting] | None = None,
                 limit: int = 30) -> str:
    """강사잇다 데일리 리포트 꼴의 메일 본문 (울산판과 같은 디자인, 2026-12-06).

    gangsaitda: 강사잇다 양식을 붙였으면 (바로 올릴 줄, 보류 줄).
    active: 모집 중 공고 목록(지역·분야 막대). 없으면 이 메일에 실린 공고로 센다.
    """
    env = _env()
    env.filters["dday"] = lambda p: dday(p, now)
    env.filters["urgent"] = lambda p: is_urgent(p, now, data.closing_days)
    env.filters["days_left"] = lambda p: ((p.deadline.astimezone(KST).date() - now.astimezone(KST).date()).days
                                          if p.deadline else 99)
    env.filters["md"] = lambda p: (f"{p.deadline.astimezone(KST).month}/{p.deadline.astimezone(KST).day}"
                                   if p.deadline else "")
    env.filters["place"] = _place
    if active is None:
        active = data.closing + data.new + data.updated
    if active_total is None:
        active_total = len(active)
    d = now.astimezone(KST)
    status_rows, status_total, failed = _status_rows(data)
    memo: list[str] = []
    if status_rows:
        memo.append(f"{status_total[0]}곳 모두 정상 수집" if status_total[1] == status_total[0]
                    else f"정상 수집 {status_total[1]}곳 / 전체 {status_total[0]}곳")
    memo.append("공고 제목을 누르면 원문 공고가 열려요")
    if data.vendor:
        memo.append(f"위탁업체 공고 {len(data.vendor)}건은 이 메일에만 따로 실었어요 (강사잇다 양식·공개 사이트에는 넣지 않아요)")
    if attached:
        memo.append("전체 목록은 첨부 엑셀을 확인하세요")
    if gangsaitda:
        line = f"강사잇다 양식 첨부: 바로 올릴 줄 {gangsaitda[0]} · 보류 {gangsaitda[1]}"
        if gangsaitda[1]:
            line += " (보류 줄은 메모 칸을 보고 원문에서 빈칸을 채운 뒤 '보류'를 지우세요)"
        memo.append(line)
    return env.get_template("email.html.j2").render(
        r=data, now=now, site_url=site_url, active_total=active_total, attached=attached,
        gangsaitda=gangsaitda, limit=limit, memo=memo, failed=failed,
        status_rows=status_rows, status_total=status_total,
        by_region=_top([_place(p) for p in active]) if active else [],
        by_field=_top([FIELD_NAMES.get(p.field, p.field) for p in active]) if active else [],
        day_label=f"{d.year}년 {d.month}월 {d.day}일 ({_WEEKDAYS[d.weekday()]})")


def email_subject(data: ReportData, now: datetime, test: bool = False) -> str:
    """채널 제목. 표시를 여기서 붙여야 채널이 늘어도 빠지지 않는다.

    점검 발송(--notify-test)은 공고가 없는 날에도 나가므로, 제목만 보고 진짜
    공고 알림과 구별되어야 한다.
    """
    d = now.astimezone(KST)
    head = "[테스트] " if test else ""
    return (f"{head}[경남 강사공고] {d.month}/{d.day}({_WEEKDAYS[d.weekday()]}) "
            f"신규 {len(data.new)}건 · 마감임박 {len(data.closing)}건")


def write_report(md: str, reports_dir: Path, now: datetime) -> Path:
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = reports_dir / f"{now.astimezone(KST):%Y-%m-%d}.md"
    path.write_text(md, encoding="utf-8")
    return path
