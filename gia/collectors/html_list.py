"""범용 HTML 게시판 어댑터 (docs/DESIGN.md 5.2 html_list)."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from urllib.parse import quote, urljoin

import httpx
# lexbor 백엔드. selectolax 1.0 이 옛 Modest 백엔드를 지웠고(2026-10-04 수집·보고가
# 멈췄다), lexbor 가 HTML5 표준을 따르는 후속이다. 쓰는 API(css·css_first·text·
# attributes·decompose·body)가 같아 이름만 바꿔 받는다.
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from ..extract.deadline import KST
from ..models import RawListing, RawPosting
from .base import FetchError, SourceAdapter, matches_keywords, parse_date_loose

_META_CHARSET = re.compile(rb"charset=[\"']?([\w\-]+)", re.I)


def decode_html(r: httpx.Response, encoding: str | None = None) -> str:
    enc = encoding
    if not enc:
        m = _META_CHARSET.search(r.content[:4096])
        if m:
            enc = m.group(1).decode("ascii", "ignore")
    if not enc:
        enc = r.encoding or "utf-8"
    try:
        return r.content.decode(enc, errors="replace")
    except LookupError:
        return r.content.decode("utf-8", errors="replace")


def extract_body(r: httpx.Response, selector: str, encoding: str | None = None) -> str:
    return extract_body_html(decode_html(r, encoding), selector)


def resolve_link(node, page_url: str, a: dict) -> str | None:
    """href 또는 onclick에서 상세 URL을 만든다.

    - link_attr: 읽을 속성 (기본 href, 없으면 onclick)
    - link_regex: 속성값에서 식별자를 뽑는 정규식 (그룹 사용)
    - link_url_template: "{1}" 같은 그룹 자리표시자를 채울 URL 템플릿
    """
    if node is None:
        return None
    attrs = node.attributes
    value = attrs.get(a.get("link_attr") or "href") or attrs.get("onclick") or attrs.get("href") or ""
    regex = a.get("link_regex")
    if regex:
        m = re.search(regex, value)
        if not m:
            return None
        tpl = a.get("link_url_template")
        if tpl:
            return tpl.format(m.group(0), *m.groups())
        return urljoin(page_url, m.group(1) if m.groups() else m.group(0))
    if not value or value.startswith(("javascript:", "#")):
        return None
    return urljoin(page_url, value)


_MD_RE = re.compile(r"^(\d{1,2})[-./](\d{1,2})$")
_HM_RE = re.compile(r"^\d{1,2}:\d{2}$")


def _short_date(text: str | None, today: date) -> date | None:
    """그누보드 목록의 짧은 날짜: 'MM-DD'(올해, 앞날이면 작년), 'HH:MM'(오늘).

    통영시청소년문화의집·청소년수련원 게시판(2026-12-05). 다른 칸의 '10-01' 같은 글자를 날짜로
    오인하지 않게 date_year_optional 을 켠 소스에서 날짜 칸에만 쓴다.
    """
    t = (text or "").strip()
    if _HM_RE.match(t):
        return today
    m = _MD_RE.match(t)
    if not m:
        return None
    try:
        d = date(today.year, int(m.group(1)), int(m.group(2)))
    except ValueError:
        return None
    return d.replace(year=today.year - 1) if d > today else d


def _other_region_title(title: str) -> bool:
    from ..classify.rules import OTHER_REGIONS
    from ..normalize import mentions_gyeongnam
    return any(o in title for o in OTHER_REGIONS) and not mentions_gyeongnam(title)


def parse_list_html(html: str, page_url: str, a: dict, cfg, since: date) -> tuple[list[RawListing], date | None]:
    """목록 HTML에서 공고 후보를 뽑는다. 반환: (목록, 페이지 내 가장 오래된 게시일)."""
    tree = HTMLParser(html)
    rows = tree.css(a["row_selector"])
    out: list[RawListing] = []
    oldest_on_page: date | None = None
    for row in rows:
        t = row.css_first(a.get("title_selector") or "a")
        if t is None:
            continue
        title = (t.attributes.get(a["title_attr"]) if a.get("title_attr") else None) or t.text(strip=True)
        # link_selector: ":row" — 행 자체의 속성에 글 번호가 있는 게시판(김해문화관광재단 <tr data-idx="1737">)
        link = row if a.get("link_selector") == ":row" else row.css_first(a.get("link_selector") or a.get("title_selector") or "a")
        target = resolve_link(link, page_url, a)
        if not title or not target:
            continue
        posted = None
        if a.get("date_selector"):
            dn = row.css_first(a["date_selector"])
            dtext = dn.text(strip=True) if dn is not None else None
            posted = parse_date_loose(dtext, a.get("date_formats"))
            if posted is None and a.get("date_year_optional"):
                posted = _short_date(dtext, date.today())
            if posted and (oldest_on_page is None or posted < oldest_on_page):
                oldest_on_page = posted
        org = None
        if a.get("org_selector"):
            on = row.css_first(a["org_selector"])
            org = on.text(strip=True) if on is not None else None
        if org is None and cfg.org_type.value != "portal":
            org = a.get("org_name") or cfg.name  # adapter.org_name: 게시판 이름 대신 쓸 기관명
        region_text = None
        if a.get("region_selector"):
            # 목록에 지역 칸이 있는 게시판(경남교육청 구인포털 '통영 ｜ 기타'). 학교 이름만으로는 시군을 알 수 없다
            rn = row.css_first(a["region_selector"])
            region_text = rn.text(strip=True) if rn is not None else None
        deadline_text = None
        if a.get("deadline_selector"):
            # 목록에 접수기간이 있는 게시판(경남교육청 구인포털 '2026.10.24 ~ 2026.10.27'): 물결 뒤가 마감일.
            # 첨부(javascript 다운로드)를 못 읽는 곳은 본문에 마감일이 없어 강사잇다 양식에서 보류로 남았다
            dl = row.css_first(a["deadline_selector"])
            text = dl.text(strip=True) if dl is not None else ""
            # 경남도청 경남채용정보는 '2026-11-04부터 2026-11-11까지' 꼴
            tail = re.split(r"[~∼〜]|부터", text)[-1].strip()
            deadline_text = re.sub(r"\s*까지$", "", tail) or None
        # category_keywords: 목록의 직종 칸으로도 고른다. 경남교육청 구인포털은 직종이 '결원대체강사'인데
        # 제목은 '계약제교원(전일제) 채용 공고'뿐인 글이 있다(2026-11-02). 직종 칸은 region_selector 로 읽은 글에 함께 있다
        by_category = bool(region_text and a.get("category_keywords")
                           and any(k in region_text for k in a["category_keywords"]))
        if not by_category and not matches_keywords(title, a.get("keywords")):
            continue
        if posted and posted < since:
            continue
        if a.get("exclude_other_region_titles") and _other_region_title(title):
            # 전국 통합 게시판(LH·LX): '대구경북지역본부 …' 처럼 다른 지역 본부 공고는 상세를 열지 않고 거른다
            continue
        out.append(RawListing(source_id=cfg.id, title=title, url=target, org_name=org, posted_at=posted,
                              deadline_text=deadline_text, region_text=region_text))
    return out, oldest_on_page


def extract_body_html(html: str, selector: str, fallback_to_body: bool = True) -> str:
    tree = HTMLParser(html)
    for tag in ("script", "style", "noscript"):
        for n in tree.css(tag):
            n.decompose()
    # 본문을 편집기용 <textarea> 에 HTML 째로 넣어 두는 게시판이 있다(양산시시설관리공단).
    # textarea 안은 태그가 아니라 글자로 읽혀 '<p>' 가 그대로 남으므로 한 번 더 풀어 글만 남긴다
    for n in tree.css("textarea"):
        inner = HTMLParser(n.text(deep=True) or "")
        plain = inner.body.text(separator="\n", strip=True) if inner.body else ""
        n.replace_with(plain)
    node = tree.css_first(selector) or (tree.body if fallback_to_body else None)
    if node is None:
        return ""
    text = node.text(separator="\n", strip=True)
    return re.sub(r"\n{3,}", "\n\n", text)[:20000]


def extract_attachments_html(html: str, page_url: str, selector: str | None,
                             regex: str | None = None, template: str | None = None) -> list[str]:
    """첨부 링크 주소들.

    href 가 javascript 함수 호출이면 regex 로 인자를 뽑아 template 의 {1}, {2} … 에 채운다
    (새올: javascript:goDownLoad('공고.hwpx','저장명','/경로') → FileDown.jsp?user_file_nm=…).
    인자는 주소에 넣을 수 있게 퍼센트 인코딩한다.
    """
    if not selector:
        return []
    tree = HTMLParser(html)
    out: list[str] = []
    for n in tree.css(selector):
        href = n.attributes.get("href")
        if not href:
            continue
        if regex:
            m = re.search(regex, href)
            if not m:
                continue
            href = (template or "{1}").format(m.group(0), *(quote(g or "", safe="/") for g in m.groups()))
        out.append(urljoin(page_url, href))
    return out


def labeled_cell_text(html: str, label: str) -> str:
    """'제목' 같은 머리 칸 바로 다음 칸의 글. 표 형식 상세 페이지에서 목록에 잘려 나온 제목을 되찾는다."""
    tree = HTMLParser(html)
    for cell in tree.css("td, th"):
        if cell.text(strip=True).replace(" ", "") != label:
            continue
        nxt = cell.next
        while nxt is not None and nxt.tag not in ("td", "th"):
            nxt = nxt.next
        if nxt is not None:
            text = " ".join(nxt.text(strip=True).split())
            if text:
                return text
    return ''


class HtmlListAdapter(SourceAdapter):
    type_name = "html_list"

    def fetch_list(self) -> list[RawListing]:
        a = self.a
        list_url: str = a["list_url"]
        max_pages = int((a.get("paging") or {}).get("max_pages") or self.settings.default_pages)
        since = self.since or (date.today() - timedelta(days=self.settings.default_days))
        out: list[RawListing] = []
        for page in range(1, max_pages + 1):
            url = list_url.replace("{page}", str(page))
            r = self.http.get(url)
            listings, oldest = parse_list_html(decode_html(r, a.get("encoding")), url, a, self.cfg, since)
            if not listings and oldest is None:
                break
            out.extend(listings)
            if "{page}" not in list_url or (oldest and oldest < since):
                break
        return out

    def is_gone(self, url: str) -> bool | None:
        """상세 주소가 더는 공고를 보여 주지 않는가 (pipeline.check_removed).

        True  — 없는 글(HTTP 404·410, 또는 detail.gone_status 에 적은 코드), 또는 열리지만 본문 칸(detail.body_selector)이 없는 오류 화면
        False — 본문 칸이 있다 (공고가 그대로 있음)
        None  — 알 수 없다 (접속 실패·그 밖의 서버 오류·본문 칸 설정 없음). 이때는 아무것도 표시하지 않는다

        경남교육청 구인구직포털은 지워진 공고를 HTTP 500 'SERVER ERROR' 화면으로 돌려준다 (2026-11-02 러너 확인:
        동포초 regSn=1815262 → 500, 같은 때 단성중 1815259 → 200). 그래서 그 소스는 gone_status: [500] 으로 둔다.
        잠깐 난 서버 오류와 헷갈리지 않게 HttpClient 가 몇 번 다시 시도한 뒤에도 같을 때만이고,
        지금 목록의 공고 하나가 먼저 정상으로 열려야 한다 (check_removed 의 대조군).
        """
        d = self.a.get("detail") or {}
        selector = d.get("body_selector")
        if not selector:
            return None
        gone_codes = {404, 410, *(int(c) for c in d.get("gone_status") or [])}
        try:
            r = self.http.get(url)
        except FetchError as e:
            m = re.search(r"HTTP (\d{3})\b", str(e))
            return True if m and int(m.group(1)) in gone_codes else None
        html = decode_html(r, d.get("encoding") or self.a.get("encoding"))
        return HTMLParser(html).css_first(selector) is None

    def fetch_detail(self, listing: RawListing) -> RawPosting:
        d = self.a.get("detail") or {}
        if d.get("fetch") is False:
            return super().fetch_detail(listing)
        r = self.http.get(listing.url)
        html = decode_html(r, d.get("encoding") or self.a.get("encoding"))
        body = extract_body_html(html, d.get("body_selector") or "body")
        attachments = extract_attachments_html(html, listing.url, d.get("attachment_selector"),
                                               d.get("attachment_regex"), d.get("attachment_url_template"))
        raw = RawPosting(**listing.model_dump(), body_text=body, attachments=attachments, fetched_at=datetime.now(KST))
        if d.get("title_label"):
            # 목록이 긴 제목을 '...' 로 자르는 곳(새올 의령·함안 등): 상세의 전체 제목으로 바꾼다
            full = labeled_cell_text(html, d["title_label"])
            if full:
                raw.title = full
        if d.get("content_selector"):
            # 판별에는 머리 정보(지역·직종)까지 담긴 body 를 쓰고, 저장할 발췌는 본문 글만 담는다
            # 셀렉터가 안 맞으면 페이지 전체로 물러나지 않고 비워 둔다 — 그러면 body 발췌를 쓴다
            raw.extra["content_text"] = extract_body_html(html, d["content_selector"], fallback_to_body=False)
        return raw
