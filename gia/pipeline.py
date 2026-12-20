"""수집·판별·저장 파이프라인 (docs/DESIGN.md 11.2)."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import httpx

from .classify.llm import Extraction, LlmClassifier
from .classify.rules import score_posting, title_veto
from .collectors.base import FetchError, HttpClient, UnconfiguredSource
from .collectors.registry import build_adapter
from .collectors.relay import RELAY_ENV, KoreaRelayMissing, load_relay
from .config import ConfigBundle, MissingSecret, SourceConfig
from .dedupe import canonical_key, find_duplicate, merge
from .feedback import apply_feedback, feedback_path, load_feedback
from .extract.attachments import extract_text, file_extension, filename_from_url
from .extract.deadline import KST, DeadlineType, parse_deadline, parse_known_format
from .models import Posting, RawListing, RawPosting, RunLog, SourceRef, SourceRunResult, Status
from .models import FIELD_NAMES
from .normalize import (SIGUN_SUFFIX, clean_url, nfkc, extract_regions, mask_pii, normalize_title, regions_from_field, standardize_org,
                        strip_surrogates, tidy_body)
from .school_region import SchoolRegions, fill_siguns
from .store import Store

log = logging.getLogger("gia")


@dataclass
class SourceOutcome:
    result: SourceRunResult
    postings: list[Posting] = field(default_factory=list)
    touched: list[str] = field(default_factory=list)  # 이미 알던 URL (last_seen 갱신)
    excluded: list[str] = field(default_factory=list)  # 규칙 점수 미달 URL
    result_titles: list[str] = field(default_factory=list)  # 이번에 본 합격자·전형 결과 공고 제목 (close_finished)
    bodies: dict[str, tuple[str, str | None]] = field(default_factory=dict)  # canonical_key → (본문, 근무지 필드) — LLM 입력용


EXCERPT_MAX = 4000


def body_excerpt(raw: RawPosting) -> str:
    """저장할 본문 발췌. 전화·메일은 가린다.

    content_selector 로 본문 글만 뽑았으면 그것에 첨부 글을 붙이고(창원시설공단처럼 본문은
    제목 한 줄, 내용은 HWP 첨부에 있는 곳), 아니면 첨부가 이미 붙은 body_text 를 쓴다.
    """
    if "content_text" in raw.extra:
        # 본문 칸이 비었어도 전체 틀(body_text)로 물러나지 않는다. 틀에는 작성자 실명·이전 글
        # 제목이 있고, 발췌는 공개 저장소에 들어간다. 비면 양식에서 보류로 남을 뿐이다
        content = (str(raw.extra["content_text"] or "") + "\n\n" + str(raw.extra.get("attachment_text") or "")).strip()
    else:
        content = raw.body_text or ""
    # tidy_body: HWP 에서 붙여넣은 공고문은 글자마다 span 이 쪼개져 있어 태그를 떼면
    # '2026 년 11 월', '( 예시 :' 처럼 띄어쓰기가 어긋난다. 그 공백을 되돌리고 항목 기호
    # 앞에서 줄을 나눈다 — 원문 그대로이고 글자는 지우지 않는다
    return tidy_body(mask_pii(content))[:EXCERPT_MAX]


def build_posting(raw: RawPosting, cfg: SourceConfig, bundle: ConfigBundle, now: datetime) -> Posting | None:
    """RawPosting → Posting. 관련성이 낮으면 None."""
    cs = bundle.settings.classifier
    title, flags = normalize_title(strip_surrogates(raw.title))
    org = standardize_org(raw.org_name or cfg.adapter.get("org_name") or cfg.name, bundle.aliases)  # adapter.org_name: 게시판 이름 대신 쓸 기관명
    if title_veto(title):
        return None  # 제목만으로 강사 구인이 아니라고 단정되는 글(기관 모집·합격자 안내 등)
    body = mask_pii(raw.body_text or "")
    rule = score_posting(title, body, raw.region_text, org)
    if rule.score < cs.review_threshold:
        return None
    if rule.score < cs.include_threshold:
        # 판단 유보 구간: LLM이 켜져 있으면 LLM 단계로 넘기고, 아니면 설정에 따라 플래그를 달아 포함하거나 제외
        if not cs.llm_enabled and not cs.include_review_without_llm:
            return None
        flags.append("판별유보")

    posted = raw.posted_at
    inferred = posted is None
    ref = posted or now.date()
    deadline_dt, dtype, dtext = None, DeadlineType.unknown, None
    if raw.deadline_text:
        deadline_dt = parse_known_format(raw.deadline_text)
        if deadline_dt:
            dtype, dtext = DeadlineType.fixed, raw.deadline_text
        else:
            res = parse_deadline(raw.deadline_text, ref)
            deadline_dt, dtype, dtext = res.deadline, res.deadline_type, res.text
    if deadline_dt is None and dtype != DeadlineType.until_filled:
        res = parse_deadline(body, ref)
        if res.deadline is None and res.deadline_type == DeadlineType.unknown:
            res = parse_deadline(title, ref)
        deadline_dt, dtype, dtext = res.deadline, res.deadline_type, res.text

    if raw.extra.get("attachment_errors"):
        flags.append("첨부추출실패")
    regions = extract_regions(" ".join([title, org, raw.region_text or "", body[:3000]]))
    # 지역 칸의 시군을 앞에 둔다 — 강사잇다 '지역'(region_label)은 첫 시군을 쓴다
    field = regions_from_field(raw.region_text)
    regions = field + [r for r in regions if r not in field]
    if not regions and cfg.region_hint and cfg.org_type.value != "portal":
        # 시군이 적혀 있으면(예: [경남, 김해]) 그 시군을 쓴다 — 강사잇다 지역이 '경남 김해시'가 된다
        sigun = [r for r in cfg.region_hint if r in SIGUN_SUFFIX]
        regions = sigun[:1] or [r if r != "경상남도" else "경남" for r in cfg.region_hint][:1]

    key = canonical_key(org, title)
    content_hash = hashlib.sha1(f"{title}|{deadline_dt.isoformat() if deadline_dt else ''}|{body[:5000]}".encode()).hexdigest()
    return Posting(
        body_excerpt=body_excerpt(raw),
        id=key[:12], canonical_key=key, title=title, org_name=org, org_type=cfg.org_type,
        field=rule.field, employment_type=rule.employment_type, region=regions,
        posted_at=posted, posted_at_inferred=inferred,
        deadline=deadline_dt, deadline_type=dtype, deadline_text=dtext,
        relevance_score=rule.score, score_reasons=rule.reasons, flags=flags,
        sources=[SourceRef(source_id=cfg.id, url=clean_url(raw.url), fetched_at=raw.fetched_at or now)],
        attachments=list(raw.attachments), content_hash=content_hash,
        first_seen_at=now, last_seen_at=now, status=Status.new,
    )


_FORM_NAME = re.compile(r"(서식|응시원서|지원서|이력서|자기소개서|동의서|신청서|양식|서약서|개인정보)")
_NOTICE_NAME = re.compile(r"(공고|모집|채용|안내|계획)")


def _attachment_rank(name: str) -> int:
    """읽을 차례. 공고문을 먼저, 빈 서식을 나중에.

    첨부는 attachment_max_files 개까지만 읽는다. 서식이 먼저 걸리면 그 칸을 다 쓰고도
    남는 것은 빈 응시원서뿐이라 수업 일정도 자격도 나오지 않는다 — 창원시설공단이
    그랬다.
    """
    if _FORM_NAME.search(name) and not _NOTICE_NAME.search(name):
        return 2
    return 0 if _NOTICE_NAME.search(name) else 1


def enrich_attachments(raw: RawPosting, http: HttpClient, cs) -> None:
    """첨부파일 텍스트를 본문 뒤에 붙인다. 실패는 extra['attachment_errors']에 기록."""
    if cs.attachment_max_files <= 0 or not raw.attachments or raw.extra.get("relay_enriched"):
        return  # 한국 PC 기록은 거기서 이미 첨부 글을 붙였다. 여기서 다시 열면 해외 IP 라 막힌다
    allowed = {e.lower() for e in cs.attachment_extensions}
    usable = [u for u in raw.attachments if file_extension(filename_from_url(u)) in allowed or file_extension(filename_from_url(u)) == ""]
    picked = sorted(usable, key=lambda u: _attachment_rank(filename_from_url(u)))[: cs.attachment_max_files]
    parts: list[str] = []
    errors: list[str] = []
    for u in picked:
        try:
            data, header_name = http.download(u, cs.attachment_max_mb * 1024 * 1024)
        except FetchError as e:
            errors.append(str(e)[:200])
            continue
        name = header_name or filename_from_url(u) or "attachment"
        if file_extension(name) not in allowed:
            errors.append(f"{name}: 지원하지 않는 형식")
            continue
        res = extract_text(data, name)
        if res.ok:
            parts.append(f"[첨부: {name}]\n{res.text[:8000]}")
        else:
            errors.append(f"{name}: {res.error}")
    if parts:
        raw.body_text = ((raw.body_text or "") + "\n\n" + "\n\n".join(parts)).strip()
        # content_selector 로 본문 글만 따로 뽑은 소스는 발췌에 첨부 글을 다시 붙여야 한다
        raw.extra["attachment_text"] = "\n\n".join(parts)
    if errors:
        raw.extra["attachment_errors"] = errors


def run_source(cfg: SourceConfig, bundle: ConfigBundle, store: Store, http: HttpClient, now: datetime, since: date | None,
               refetch: bool = False, relay: dict | None = None, use_relay: bool = False) -> SourceOutcome:
    """refetch=True면 이미 알던 URL도 상세를 다시 가져와 재파싱한다 (파서 수정 후 저장된 공고를 바로잡을 때)."""
    cs = bundle.settings.collector
    res = SourceRunResult(source_id=cfg.id)
    out = SourceOutcome(result=res)
    t0 = time.monotonic()
    try:
        adapter = build_adapter(cfg, http, cs, since=since, relay=relay, use_relay=use_relay, now=now)
    except UnconfiguredSource as e:
        res.status, res.errors = "unconfigured", [str(e)]
        return out
    try:
        listings = adapter.fetch_list()
    except MissingSecret as e:
        res.status, res.errors = "unconfigured", [str(e)]
        return out
    except KoreaRelayMissing as e:
        # 한국 PC 가 꺼진 날이다. 실패로 세면 --hold-if-degraded 가 그날 메일을 미룬다
        res.status, res.errors = "skipped", [str(e)]
        return out
    except (FetchError, Exception) as e:  # noqa: BLE001 - 소스 격리
        res.status, res.errors = "fail", [f"목록 실패: {type(e).__name__}: {e}"[:300]]
        log.warning("[%s] %s", cfg.id, res.errors[0])
        adapter.close()
        return out
    res.listed = len(listings)
    if not listings:
        res.status = "empty"
    recheck_before = now - timedelta(days=bundle.settings.report.recheck_active_days)
    for l in listings:
        if time.monotonic() - t0 > cs.source_time_budget_sec:
            res.errors.append("시간 예산 초과: 나머지 목록 건너뜀")
            break
        url = clean_url(l.url)
        if url in store.excluded_urls:
            continue
        existing = store.by_url(url)
        if existing and existing.removed_at is not None:
            existing.removed_at = None  # 내려갔다고 본 공고가 목록에 다시 나왔다 (다시 게시)
        if existing and not refetch and not (existing.status != Status.expired and existing.last_seen_at < recheck_before):
            out.touched.append(existing.canonical_key)
            # 지역 칸을 읽기 전에 저장된 공고('경남'뿐)도 목록을 다시 볼 때 시군을 채운다
            field = [r for r in regions_from_field(l.region_text) if r not in existing.region]
            if field:
                existing.region = field + list(existing.region)
            continue
        try:
            raw = adapter.fetch_detail(l)
        except (FetchError, Exception) as e:  # noqa: BLE001
            res.errors.append(f"상세 실패 {url}: {e}"[:300])
            if len(res.errors) >= cs.max_detail_errors_per_source:
                res.errors.append("상세 오류 누적으로 소스 중단")
                res.status = "fail"
                break
            continue
        res.detail_fetched += 1
        enrich_attachments(raw, http, cs)
        try:
            p = build_posting(raw, cfg, bundle, now)
        except Exception as e:  # noqa: BLE001 - 공고 하나의 오류가 실행 전체를 멈추지 않게
            res.errors.append(f"판별 실패 {url}: {type(e).__name__}: {e}"[:300])
            log.warning("[%s] 판별 실패 %s: %s", cfg.id, url, e)
            continue
        if p:
            out.postings.append(p)
            out.bodies[p.canonical_key] = (mask_pii(raw.body_text or ""), raw.region_text)
        else:
            out.excluded.append(url)
            if is_result_title(raw.title):
                out.result_titles.append(raw.title)
    if res.status != "fail" and getattr(adapter, "supports_backfill", True):
        backfill_bodies(cfg, adapter, store, out, http, cs, t0)
    if res.status == "ok":
        check_removed(cfg, adapter, store, out, listings, cs, t0, now)
    adapter.close()
    res.duration_ms = int((time.monotonic() - t0) * 1000)
    return out


# 한 번에 다시 열어 볼 공고 수와, '너무 많이 사라졌다'고 보는 기준
REMOVED_CHECK_MAX = 20
REMOVED_MIN_ALARM = 3


def check_removed(cfg: SourceConfig, adapter, store: Store, out: SourceOutcome, listings: list[RawListing],
                  cs, t0: float, now: datetime) -> None:
    """원문에서 내려간 공고를 찾아 removed_at 을 적는다 (adapter.detail.removed_check: true 인 소스만).

    학교가 공고를 지우면 목록에서 사라지고 상세 주소는 '사이트 오류'가 된다(2026-11-01 동포초 전일제 강사,
    10/30 아침 뒤로 목록에 없음). 그런데 저장소에는 진행 중으로 남아 강사잇다에 마감일까지 보였다.
    목록에서 안 보이는 것만으로는 판단하지 않는다 — 쪽 넘김 범위 밖으로 밀려났을 수도 있다. 상세를 직접 열어 확인한다.

    잘못 숨기지 않게:
      - 이번 수집이 정상(ok)인 소스만
      - 지금 목록에 있는 공고 하나를 먼저 열어 '있음'으로 나와야 진행 (상세 확인 방법이 지금도 맞는지)
      - 접속 실패·서버 오류는 '알 수 없음'으로 두고 다음 수집에서 다시 본다
      - 한 번에 많이 사라졌다고 나오면(사이트 구조가 바뀌었을 수 있음) 아무것도 표시하지 않고 오류로 남긴다
    """
    d = cfg.adapter.get("detail") or {}
    if not d.get("removed_check") or not hasattr(adapter, "is_gone"):
        return
    seen = {clean_url(l.url) for l in listings}
    todo = [p for p in list(store.values())
            if p.removed_at is None and p.status != Status.expired
            and not (p.deadline and p.deadline < now)
            and p.sources and p.sources[0].source_id == cfg.id
            and clean_url(p.primary_url) not in seen]
    if not todo or not listings:
        return
    if adapter.is_gone(listings[0].url) is not False:
        out.result.errors.append("내려간 공고 확인 건너뜀: 지금 목록에 있는 공고의 상세도 확인되지 않음")
        return
    todo.sort(key=lambda p: p.last_seen_at, reverse=True)  # 최근까지 보이다 사라진 것부터
    gone: list[Posting] = []
    checked = 0
    for p in todo[:REMOVED_CHECK_MAX]:
        if time.monotonic() - t0 > cs.source_time_budget_sec:
            out.result.errors.append("시간 예산 초과: 내려간 공고 확인 중단")
            break
        verdict = adapter.is_gone(p.primary_url)
        if verdict is None:
            continue
        checked += 1
        if verdict:
            gone.append(p)
    if len(gone) > max(REMOVED_MIN_ALARM, checked // 2):
        out.result.errors.append(f"내려간 공고로 보이는 것이 {len(gone)}/{checked}건으로 너무 많아 표시하지 않음 (사이트 구조 확인 필요)")
        return
    for p in gone:
        # 소스마다 다른 스레드에서 돌지만 자기 소스 공고만 건드리므로 서로 겹치지 않는다
        p.removed_at = now
        log.info("[%s] 원문에서 내려감: %s %s", cfg.id, p.title, p.primary_url)
    out.result.removed = len(gone)


# 모집이 끝났다는 뜻의 결과·일정 공고 제목 낱말 (NOT_HIRING_TITLE 가운데 행사·평가위원 모집은 뺀다)
RESULT_TITLE_WORDS = ["합격자", "면접시험", "면접 시험", "면접심사", "면접 심사", "면접대상자", "면접 대상자",
                      "서류전형 결과", "서류 전형 결과", "전형결과", "전형 결과", "위촉대상자", "위촉 대상자"]
# 모집 제목의 핵심이 이보다 짧으면('강사 채용') 다른 모집과 헷갈릴 수 있어 비교하지 않는다
SERIES_MIN_LEN = 10


def is_result_title(title: str) -> bool:
    t = nfkc(title or "")
    return any(w in t for w in RESULT_TITLE_WORDS)


def _series_core(title: str) -> str:
    """제목에서 연도·'공고'·괄호 표시·띄어쓰기·문장부호를 뺀 핵심 ('2027년도 진영한빛도서관 … 공고' → '진영한빛도서관…')."""
    t = nfkc(title or "")
    t = re.sub(r"\[[^\]]*\]|【[^】]*】", "", t)  # [재공고] 같은 머리표
    t = re.sub(r"(19|20)\d{2}\s*(학년도|년도|년)?", "", t)
    t = re.sub(r"\((재|추가|연장)?\s*공고\)|공고문?", "", t)
    return re.sub(r"[^0-9A-Za-z가-힣]", "", t)


def close_finished(store: Store, outcomes: list[SourceOutcome], now: datetime) -> int:
    """같은 게시판에 합격자·전형 결과 공고가 올라오면 그 앞의 모집 공고를 '내려감'으로 표시한다.

    김해시 '진영한빛도서관 평생학습강좌 강사 채용 공고'(접수 10.12까지)는 원문이 내려갔는데도 마감일이
    12.31 로 잘못 읽혀 강사잇다에 D-51 로 남았다. 같은 게시판에 '… 서류 전형 합격자 및 면접 심사 일정 공고'(10.20),
    '… 최종합격자 공고'(10.30)가 올라왔으니 모집은 끝난 것이다 (2026-11-10).
    removed_at 을 적으면 removed.json 에 실려 강사잇다에서도 숨겨지고 카톡으로 알려진다.

    잘못 닫지 않게: 같은 수집처(게시판)에서, 모집 제목의 핵심(연도·'공고'·띄어쓰기 뺌, 10자 이상)이
    결과 제목 안에 그대로 들어 있고, 모집이 결과보다 먼저 올라온 것만 닫는다.
    """
    results: dict[str, list[tuple[str, date | None]]] = {}
    for oc in outcomes:
        for t in oc.result_titles:
            results.setdefault(oc.result.source_id, []).append((_series_core(t), now.date()))
    for p in store.values():
        if is_result_title(p.title):
            for s in p.sources:
                results.setdefault(s.source_id, []).append((_series_core(p.title), p.posted_at))
    if not results:
        return 0
    closed = 0
    for p in list(store.values()):
        if p.removed_at is not None or p.status == Status.expired or (p.deadline and p.deadline < now):
            continue
        if is_result_title(p.title):
            continue
        core = _series_core(p.title)
        if len(core) < SERIES_MIN_LEN:
            continue
        for s in p.sources:
            hit = next((r for r, posted in results.get(s.source_id, [])
                        if core in r and r != core and (posted is None or p.posted_at is None or p.posted_at <= posted)),
                       None)
            if hit:
                p.removed_at = now
                closed += 1
                log.info("[%s] 결과 공고가 올라와 모집 닫음: %s", s.source_id, p.title)
                break
    return closed


def backfill_bodies(cfg: SourceConfig, adapter, store: Store, out: SourceOutcome, http: HttpClient | None,
                    cs, t0: float) -> None:
    """본문 발췌가 빈 진행 중 공고를 상세 주소로 다시 열어 채운다.

    본문 저장은 강사잇다 양식을 붙이면서 들어왔다. 그 전에 모은 공고는 발췌가 비어 있는데,
    게시판 1페이지에서 밀려난 글은 목록 단계에서 다시 만나지 못한다. 상세 주소는 그대로이니
    그 주소로 직접 연다. 한 번 채운 공고는 다시 열지 않는다.
    """
    fresh = {p.canonical_key for p in out.postings}
    todo = [p for p in list(store.values())
            if not p.body_excerpt and p.status != Status.expired
            and p.sources and p.sources[0].source_id == cfg.id
            and p.canonical_key not in fresh]
    for p in todo[: cs.body_backfill_per_source]:
        if time.monotonic() - t0 > cs.source_time_budget_sec:
            out.result.errors.append("시간 예산 초과: 본문 백필 중단")
            break
        listing = RawListing(source_id=cfg.id, title=p.title, url=p.primary_url,
                             org_name=p.org_name, posted_at=p.posted_at)
        try:
            raw = adapter.fetch_detail(listing)
        except Exception as e:  # noqa: BLE001 - 백필 실패는 다음 실행에서 다시 시도하면 된다
            out.result.errors.append(f"본문 백필 실패 {listing.url}: {e}"[:300])
            continue
        if http is not None:
            enrich_attachments(raw, http, cs)  # 목록 단계와 같은 발췌가 되도록 첨부 글도 읽는다
        # 소스마다 다른 스레드에서 돌지만 자기 소스 공고만 건드리므로 서로 겹치지 않는다
        p.body_excerpt = body_excerpt(raw)
        out.result.detail_fetched += 1


def apply_extraction(p: Posting, ext: Extraction) -> None:
    """LLM 추출 결과를 Posting에 반영한다 (규칙 결과를 보강, 마감일은 규칙이 못 찾았을 때만)."""
    if ext.field in FIELD_NAMES and ext.field != "other":
        p.field = ext.field
    if ext.employment_type in ("시간강사", "기간제", "프리랜서", "용역", "기타") and ext.employment_type != "기타":
        p.employment_type = ext.employment_type
    dl = ext.deadline_datetime()
    if p.deadline is None and dl is not None:
        p.deadline = dl
        p.deadline_type = DeadlineType.fixed
        p.deadline_text = p.deadline_text or ext.deadline
    elif p.deadline is None and ext.deadline_type == "until_filled":
        p.deadline_type = DeadlineType.until_filled
    if not p.region and ext.work_location:
        p.region = extract_regions(ext.work_location) or [ext.work_location[:10]]
    p.qualifications = [q[:40] for q in ext.qualifications[:3]]
    p.pay = (ext.pay or None) and ext.pay[:40]
    p.apply_method = ext.apply_method
    p.one_line_summary = ext.one_line_summary[:60]
    p.llm_confidence = ext.confidence
    if "판별유보" in p.flags and ext.confidence >= 0.7:
        p.flags.remove("판별유보")
        p.relevance_score = max(p.relevance_score, 70)
    p.score_reasons.append(f"LLM 확신도 {ext.confidence:.2f}")


def run_llm_stage(outcomes: list[SourceOutcome], llm: LlmClassifier, bundle: ConfigBundle, store: Store, now: datetime) -> None:
    """판단 유보 건을 우선, 그다음 확정 포함 건 순으로 LLM 호출 상한까지 판별·추출한다."""
    cfg_by_id = {s.id: s for s in bundle.sources}
    queue: list[tuple[int, SourceOutcome, Posting]] = []
    for oc in outcomes:
        for p in oc.postings:
            priority = 0 if "판별유보" in p.flags else 1
            queue.append((priority, oc, p))
    queue.sort(key=lambda t: (t[0], -t[2].relevance_score))
    for _, oc, p in queue:
        if llm.remaining <= 0:
            break
        body, region_text = oc.bodies.get(p.canonical_key, ("", None))
        cfg = cfg_by_id.get(p.sources[0].source_id) if p.sources else None
        ext = llm.classify(p.title, p.org_name, cfg.org_type.value if cfg else p.org_type.value, body, region_text)
        if ext is None:
            continue
        if not ext.is_instructor_job:
            oc.postings.remove(p)
            oc.result.llm_excluded += 1
            for s in p.sources:
                store.mark_excluded(s.url, now)
            log.info("[llm] 제외: %s · %s (%s)", p.org_name, p.title, ext.exclusion_reason)
            continue
        apply_extraction(p, ext)


def collect(bundle: ConfigBundle, store: Store, http: HttpClient, only: list[str] | None = None,
            dry_run: bool = False, backfill_days: int | None = None, now: datetime | None = None,
            light: bool = False, llm: LlmClassifier | None = None, refetch: bool = False) -> RunLog:
    now = now or datetime.now(KST)
    cs = bundle.settings.collector
    since = now.date() - timedelta(days=backfill_days if backfill_days else cs.default_days)
    # --sources 로 이름을 직접 댄 소스는 꺼져 있어도 돌린다. 러너 IP 가 막힌 곳을
    # 국내 IP 에서 손으로 돌려 보려면 이 문이 필요하다(docs/LOCAL_RUN.md).
    # robots 차단은 여기가 아니라 fetch 단계에서 걸리므로(collectors/base.py),
    # 이 문으로 정책이 뚫리지는 않는다.
    selected = [s for s in bundle.sources
                if (s.id in only if only is not None else s.enabled)
                and (not light or s.schedule == "daily_light")]
    run = RunLog(run_id=now.strftime("%Y-%m-%dT%H-%M"), started_at=now)
    if backfill_days:
        run.notes.append(f"백필 {backfill_days}일")
    if refetch:
        run.notes.append("재수집: 이미 알던 URL도 상세를 다시 파싱")

    fb_applied = apply_feedback(store, load_feedback(feedback_path(store.data_dir)), now)
    if fb_applied:
        run.notes.append(f"피드백 적용 {fb_applied}건")

    # GitHub 수집(collect.yml)은 GIA_KOREA_RELAY 로 한국 PC 기록 경로를 넘긴다. 이 변수가 있으면
    # korea_only 소스는 사이트 대신 그 기록을 읽는다. 없으면(국내 PC 에서 손으로 돌릴 때) 사이트를 직접 읽는다
    relay_path = os.environ.get(RELAY_ENV, "").strip()
    relay = load_relay(relay_path) if relay_path else None
    # 국내 중계(KR_PROXY_URL)가 있는데 한국 PC 기록이 없으면, 건너뛰지 말고 중계로 사이트를 바로 읽는다
    use_relay = bool(relay_path) and (relay is not None or not (os.environ.get("KR_PROXY_URL") or "").strip())
    with ThreadPoolExecutor(max_workers=max(1, cs.concurrency)) as ex:
        outcomes = list(ex.map(lambda c: run_source(c, bundle, store, http, now, since, refetch=refetch,
                                                    relay=relay, use_relay=use_relay), selected))

    llm = llm if llm is not None else LlmClassifier.from_settings(bundle.settings.classifier)
    if llm is not None:
        run_llm_stage(outcomes, llm, bundle, store, now)
        u = llm.usage
        run.llm_calls, run.llm_input_tokens, run.llm_output_tokens = u.calls, u.input_tokens, u.output_tokens
        run.llm_cache_read_tokens, run.llm_refusals, run.llm_errors = u.cache_read_tokens, u.refusals, u.errors
        run.llm_excluded = sum(oc.result.llm_excluded for oc in outcomes)
        if llm.remaining <= 0:
            run.notes.append(f"LLM 호출 상한({bundle.settings.classifier.llm_max_calls_per_run}) 도달: 이후 건은 규칙 판별만 적용")

    counts = {"new": 0, "updated": 0, "merged": 0}
    batch: list[Posting] = []
    for oc in outcomes:
        for u in oc.excluded:
            store.mark_excluded(u, now)
        for k in oc.touched:
            p = store.get(k)
            if p:
                p.last_seen_at = now
        for p in oc.postings:
            # 같은 URL 을 이미 알고 있으면 그 공고다 (기관명·제목 정규화가 바뀌어 canonical_key 가 달라져도 중복 생성 방지)
            dup = next((d for d in (store.by_url(s.url) for s in p.sources) if d is not None), None)
            if dup is None:
                dup = find_duplicate(p, list(store.values()) + batch)
            if dup is None:
                batch.append(p)
                store.upsert(p)
                counts["new"] += 1
                oc.result.new += 1
                continue
            same_url = {s.url for s in p.sources} & {s.url for s in dup.sources}
            if dup.status == Status.expired and "재공고" in p.flags and not same_url:
                # 같은 URL을 다시 파싱한 것(재수집)은 재공고가 아니라 같은 공고다
                p.reannouncement_of = dup.id
                batch.append(p)
                store.upsert(p)
                counts["new"] += 1
                oc.result.new += 1
                continue
            merged, changed = merge(dup, p, now, prefer_incoming=refetch)
            if changed and merged.last_reported_at is not None:
                merged.status = Status.updated
                counts["updated"] += 1
                oc.result.updated += 1
            elif changed and merged.status != Status.expired:
                merged.status = Status.new  # 아직 한 번도 보고되지 않은 건은 신규로 보고
            counts["merged"] += 1
            store.upsert(merged)
            if dup in batch:
                batch[batch.index(dup)] = merged
        run.sources.append(oc.result)

    # '경남'만 있는 진행 중 공고에 시군을 채운다 (수집처 이름·나이스 학교 주소, gia/school_region.py)
    with httpx.Client(timeout=20, transport=getattr(http, "_transport", None)) as neis:
        schools = SchoolRegions(store.index_dir / "school_regions.json", neis)
        counts["sigun_filled"] = fill_siguns([p for p in store.values() if p.status != Status.expired],
                                             {s.id: s.name for s in bundle.sources}, schools,
                                             {s.id: s.region_hint for s in bundle.sources})
    counts["finished"] = close_finished(store, outcomes, now)
    store.refresh_statuses(now, bundle.settings.report.closing_soon_days)
    counts["removed"] = sum(r.removed for r in run.sources) + counts["finished"]
    counts["closing_soon"] = sum(1 for p in store.values() if p.status == Status.closing_soon)
    counts["expired"] = sum(1 for p in store.values() if p.status == Status.expired)
    run.totals = counts
    run.finished_at = datetime.now(KST)
    store.state["last_run_at"] = now.isoformat()
    if not dry_run:
        store.save()
        store.save_run(run)
        schools.save()
    return run
