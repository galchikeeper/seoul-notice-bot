"""공고 읽기 공통 순서 — 모든 출처가 같은 길로 간다(2026-11-23).

  1) 공고 페이지 열기(브라우저처럼 — SH 는 UA 가 없거나 curl 이면 307 오류 페이지로 보냄)
  2) 첨부(PDF·HWP·HWPX·이미지·DOCX) 찾기 → 내려받기(간격 두고 3회)
  3) 글자 추출: PDF 글자 → 글자가 거의 없으면 쪽 그림 OCR / HWP 본문 / HWPX XML / 이미지 OCR
  4) 임대조건(표 → 안 되면 글자 줄)·자격·일정(마감)을 채운다 — fill()

출처별로 다른 건 '첨부를 어디서 찾나'(attachments) 하나뿐이다. 나머지는 전부 같다.
"""
from __future__ import annotations
import io, json, os, re, time, zipfile, zlib, struct
from urllib.parse import urljoin

import requests

BROWSER_UA = {"User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                             "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"),
              "Accept-Language": "ko-KR,ko;q=0.9"}
WAITS = [3, 10, 20]            # 재시도 간격(초). 시험에서는 READ_WAITS=0 으로 줄인다
EXTS = ("pdf", "hwp", "hwpx", "jpg", "jpeg", "png", "gif", "docx")
# 열린 페이지가 실제 공고가 아니라 오류·로그인 화면인지 판단하는 글자
BAD_PAGE = ("비정상적인 접근", "잘못된 접근", "존재하지 않는 게시물", "삭제된 게시물", "페이지를 찾을 수 없",
            "로그인이 필요", "로그인 후 이용", "error.html", "Access Denied", "403 Forbidden")


def _waits():
    import os
    v = os.environ.get("READ_WAITS")
    return [float(x) for x in v.split(",")] if v else WAITS


DEAD_HOSTS: set[str] = set()     # 이번 실행에서 접속 자체가 안 된 곳(해외 IP 차단 등) — 같은 곳은 다시 기다리지 않는다


def _host(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url or "")
    return m.group(1) if m else ""


def get(url: str, tries: int = 3, timeout: int = 60, referer: str = "", session=None) -> requests.Response:
    """간격을 두고 최대 tries 회. 마지막 오류를 그대로 올린다. 접속 오류(시간 초과·연결 끊김)로 끝나면 그 곳을 DEAD_HOSTS 에."""
    if _host(url) in DEAD_HOSTS:
        raise ConnectionError(f"이번 실행에서 {_host(url)} 접속 안 됨")
    s = session or requests
    h = {**BROWSER_UA, **({"Referer": referer} if referer else {})}
    last = None
    for i in range(tries):
        try:
            r = s.get(url, headers=h, timeout=timeout, allow_redirects=True)
            r.raise_for_status()
            return r
        except Exception as e:
            last = e
            if i < tries - 1:
                time.sleep(_waits()[min(i, len(_waits()) - 1)])
    if isinstance(last, (requests.ConnectionError, requests.Timeout)):
        DEAD_HOSTS.add(_host(url))
    raise last


def page_problem(r: requests.Response | None, title: str = "") -> str:
    """열린 페이지 점검: 문제 없으면 ''. 상태 코드·이동한 주소·오류/로그인 글자·제목 글자 포함 여부."""
    if r is None:
        return "열리지 않음"
    if r.status_code != 200:
        return f"HTTP {r.status_code}"
    if re.search(r"/error|login", r.url, re.I):
        return f"오류·로그인 화면으로 이동({r.url[:60]})"
    ctype = r.headers.get("content-type", "")
    if "html" not in ctype:
        return ""                                   # 파일 직접 링크(PDF 등)
    text = r.text
    for w in BAD_PAGE:
        if w in text and not _ns(title)[:6] in _ns(text):
            return f"오류 화면('{w}')"
    key = _title_key(title)
    if key and key not in _ns(text):
        return f"제목 글자({key})가 페이지에 없음"
    return ""


def _ns(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣]", "", s or "")


def _title_key(title: str) -> str:
    """제목에서 페이지에 꼭 있어야 할 글자 한 덩어리(대괄호·출처 접두어 뺀 가장 긴 낱말)."""
    t = re.sub(r"^.*?—\s*", "", title or "")
    t = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", t)
    words = [w for w in re.findall(r"[가-힣A-Za-z0-9]{2,}", t)
             if w not in ("입주자", "모집", "공고", "공고문", "모집공고", "입주자모집", "추가모집")]
    return max(words, key=len)[:8] if words else ""


# ─────────────────────────── 첨부 찾기 (출처마다 다른 유일한 곳) ───────────────────────────

def attachments(n: dict, html: str, page_url: str) -> list[dict]:
    """[{name, url}] — 공고문이 앞에 오도록 정렬. 신청서 양식(별지·서식)은 뒤로."""
    out: list[dict] = []
    src = n.get("source") or ("soco" if n.get("pdf") else "")
    if n.get("pdf"):
        out.append({"name": "공고문.pdf", "url": n["pdf"]})
    for u in n.get("images") or []:                             # 엘리스: 공고문이 이미지
        out.append({"name": u.rsplit("/", 1)[-1][:60] or "공고문.jpg", "url": u})
    if html:
        m = re.search(r"initParam\.downList\s*=\s*(\[.*?\]);", html, re.S)   # SH(이노릭스)
        if m:
            base = re.match(r"https?://[^/]+", page_url).group(0)
            try:
                for d in json.loads(m.group(1)):
                    out.append({"name": d.get("oriFileNm", "첨부"),
                                "url": f"{base}/main/com/file/innoFD.do?brdId={d['brdId']}&seq={d['seq']}"
                                       f"&fileTp={d['fileTp']}&fileSeq={d['fileSeq']}"})
            except (ValueError, KeyError):
                pass
        if src != "elyes":
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "html.parser")
            for a in soup.select("a[href]"):
                href, label = a["href"], a.get_text(" ", strip=True)
                low = (href + " " + label).lower()
                if _in_menu(a):
                    continue                     # 사이트 메뉴·머리·바닥 링크(예: 힐스테이트 '마감재목록표' PDF)는 공고 첨부가 아님
                m = re.match(r"javascript:\s*download\(\s*'(\w+)'\s*,\s*'(\d+)'\s*,\s*'(\d+)'", href)
                if m:                            # 그누보드식 게시판(힐스테이트): /module/board/download.php
                    out.append({"name": label[:80] or "첨부", "url": urljoin(
                        page_url, f"/module/board/download.php?boardid={m.group(1)}&b_idx={m.group(2)}&idx={m.group(3)}")})
                    continue
                if href.startswith(("#", "javascript")):
                    continue
                if re.search(r"\.(" + "|".join(EXTS) + r")(\?|$|\s)", low) or re.search(
                        r"filedown|download|atchfile|fileDown|getAtchmnfl", href, re.I):
                    out.append({"name": label[:80] or href.rsplit("/", 1)[-1][:60], "url": urljoin(page_url, href)})
    seen, uniq = set(), []
    for x in out:
        if x["url"] not in seen:
            seen.add(x["url"])
            uniq.append(x)
    form = lambda x: bool(re.search(r"별지|서식|양식|신청서|동의서", x["name"]))
    return sorted(uniq, key=lambda x: (form(x), not re.search(r"공고", x["name"])))


MENU_RE = re.compile(r"(^|[-_ ])(gnb|lnb|snb|nav|menu|submenu|header|footer|sitemap|quick)", re.I)


def _in_menu(a) -> bool:
    for p in a.parents:
        if p.name in ("nav", "header", "footer"):
            return True
        if MENU_RE.search(" ".join(p.get("class", []) + [p.get("id") or ""])):
            return True
    return False


def sniff(name: str, data: bytes) -> str:
    """내용 앞부분으로 형식 판별(SH 는 Content-Type 이 octet-stream 이라 이름·헤더를 본다)."""
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "hwp"                      # OLE 복합 문서 = HWP5(구 doc 은 공고에 안 씀)
    if data[:2] == b"PK":
        try:
            names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        except zipfile.BadZipFile:
            return "zip"
        if any(x.startswith("Contents/") for x in names):
            return "hwpx"
        if "word/document.xml" in names:
            return "docx"
        return "zip"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"GIF8":
        return "gif"
    if data[:200].lstrip().lower().startswith((b"<!doctype", b"<html")):
        return "html"
    return name.rsplit(".", 1)[-1].lower() if "." in name else "?"


# ─────────────────────────── 글자 추출 ───────────────────────────

def ocr_image(im) -> str:
    import elyes_ocr as OCR
    if not OCR.available():
        return ""
    from PIL import Image
    im = im.convert("L")
    if im.width < 1600:
        im = im.resize((im.width * 2, im.height * 2), Image.LANCZOS)
    return OCR._ocr(im, "kor+eng", 6)


def pdf_text(data: bytes, pages: int = 20) -> tuple[str, str]:
    """pdfplumber 글자 → (열기 실패면) pdfium 글자 → (글자가 거의 없으면) 쪽 그림 OCR."""
    from pdfparse import open_pdf
    import pypdfium2 as pdfium
    how = "PDF 글자"
    try:
        with open_pdf(data) as pdf:
            text = "\n".join((p.extract_text() or "") for p in pdf.pages[:pages])
    except Exception:
        doc = pdfium.PdfDocument(data)
        text = "\n".join(doc[i].get_textpage().get_text_range() for i in range(min(len(doc), pages)))
        how = "PDF 글자(pdfium — pdfplumber 열기 실패)"
    text = text.replace("\x00", " ")       # 일부 PDF(SH 314150 일정 줄)는 띄어쓰기를 NUL 글자로 내보낸다 → \s 가 안 먹음
    if len(_ns(text)) >= 300:
        return text, how
    # 글자가 거의 없음 = 스캔·그림 PDF → 쪽을 그림으로 바꿔 OCR
    doc = pdfium.PdfDocument(data)
    out = [ocr_image(doc[i].render(scale=2).to_pil()) for i in range(min(len(doc), 8))]
    return "\n".join(out), "PDF 그림 OCR"


def hwp_text(data: bytes) -> str:
    """HWP5: BodyText/Section* 의 문단 글자(HWPTAG_PARA_TEXT=67)만 꺼낸다. 표 칸 글자도 문단이라 함께 나온다."""
    import olefile
    ole = olefile.OleFileIO(io.BytesIO(data))
    hdr = ole.openstream("FileHeader").read()
    compressed = bool(hdr[36] & 1)
    secs = sorted((s for s in ole.listdir() if s[0] == "BodyText"), key=lambda s: int(re.sub(r"\D", "", s[1]) or 0))
    out = []
    for s in secs:
        raw = ole.openstream(s).read()
        if compressed:
            raw = zlib.decompress(raw, -15)
        i = 0
        while i + 4 <= len(raw):
            h = struct.unpack_from("<I", raw, i)[0]
            tag, size = h & 0x3FF, (h >> 20) & 0xFFF
            i += 4
            if size == 0xFFF:
                size = struct.unpack_from("<I", raw, i)[0]
                i += 4
            if tag == 67:
                t = raw[i:i + size].decode("utf-16le", "ignore")
                out.append(re.sub(r"[\x00-\x1f]", "", t))
            i += size
    return "\n".join(x for x in out if x.strip())


def xml_zip_text(data: bytes, prefix: str) -> str:
    z = zipfile.ZipFile(io.BytesIO(data))
    parts = []
    for nm in sorted(x for x in z.namelist() if x.startswith(prefix) and x.endswith(".xml")):
        x = z.read(nm).decode("utf-8", "ignore")
        x = re.sub(r"</(hp:p|w:p)>", "\n", x)
        parts.append(re.sub(r"<[^>]+>", "", x))
    return "\n".join(parts)


def extract(name: str, data: bytes) -> tuple[str, str, str]:
    """(형식, 글자, 방법). 실패하면 글자 ''·방법에 이유."""
    kind = sniff(name, data)
    try:
        if kind == "pdf":
            t, how = pdf_text(data)
        elif kind == "hwp":
            t, how = hwp_text(data), "HWP 본문"
        elif kind == "hwpx":
            t, how = xml_zip_text(data, "Contents/section"), "HWPX 본문"
        elif kind == "docx":
            t, how = xml_zip_text(data, "word/document"), "DOCX 본문"
        elif kind in ("jpg", "png", "gif"):
            from PIL import Image
            t, how = ocr_image(Image.open(io.BytesIO(data))), "이미지 OCR"
        else:
            return kind, "", f"읽을 수 없는 형식({kind})"
    except Exception as e:
        return kind, "", f"추출 오류({type(e).__name__})"
    return kind, t, how if _ns(t) else how + " — 글자 0"


# ─────────────────────────── 전체 순서 ───────────────────────────

def read(n: dict, max_files: int = 4, tries: int = 1) -> dict:
    """공고 1건 읽기(재시도는 부르는 쪽 gate.prepare 가 간격 두고 3회). 돌려주는 값:
    {page_url, page_problem, files:[{name,url,kind,size,how,chars,data}], text, problems:[...]}
    출처가 이미 조건을 다 채운 공고(엘리스 OCR 등)는 그림 OCR 을 다시 하지 않는다(파일만 받는다)."""
    need = not (n.get("types") or n.get("ely_rows")) or not n.get("elig") or not n.get("deadline")
    url = n.get("url") or ""
    res = {"page_url": url, "page_problem": "", "files": [], "text": "", "problems": []}
    aside = n.get("source") == "myhome" and os.environ.get("MYHOME_ASIDE") == "1"
    if n.get("source") == "myhome" and not aside:
        # myhome.go.kr robots.txt 가 공고문 내려받기(/hws/com/fms/cvplFileDownload.do)를 금지한다(2026-11-24 확인)
        # → 이 프로그램은 직접 받지 않는다. 맥북(MYHOME_ASIDE=1)에서는 사용자 지시(2026-11-24)로 사용자 브라우저(Aside)가
        #   공고 페이지를 열어 공고문 링크와 같은 요청으로 받는다(공고 1건에 파일 최대 2개, 카드 보낼 때만).
        res["no_files_reason"] = "마이홈은 공고문 자동 내려받기 금지(robots) — '공고 보기'에서 확인"
    sess = requests.Session()
    html = ""
    if url:
        try:
            r = get(url, session=sess, tries=tries, timeout=30)
            res["page_problem"] = page_problem(r, n.get("raw_title") or n.get("title", ""))
            html = r.text if "html" in r.headers.get("content-type", "") else ""
        except Exception as e:
            blocked = _host(url) in DEAD_HOSTS
            where = "봇 실행 서버(GitHub·해외)" if os.environ.get("GITHUB_ACTIONS") else "봇 실행 컴퓨터"
            res["page_problem"] = (f"{where}에서 접속 안 됨({type(e).__name__}) — 휴대폰에서는 열릴 수 있음"
                                   if blocked else f"열리지 않음({type(e).__name__})")
    if n.get("source") == "applyhome" and html:      # 청약홈 상세 화면의 공급대상·공급금액 표(깨끗한 HTML) — PDF 표보다 먼저 쓴다
        try:
            import extra_sources as XS
            res["site_types"] = XS.parse_applyhome_view(html)
        except Exception as e:
            res["problems"].append(f"청약홈 공급금액 표 읽기 실패({type(e).__name__})")
    texts = []
    if aside:
        if url not in _ASIDE_DONE:                 # 관문 재시도에서도 다시 받지 않는다(공고 1건에 Aside 1회, 검수 1/2)
            _ASIDE_DONE[url] = aside_myhome_files(url)
        got, why = _ASIDE_DONE[url]
        if not got:
            res["files"].append({"name": "공고문", "url": url, "kind": "", "size": 0, "how": f"Aside 로 받기 실패({why})",
                                 "chars": 0, "data": b""})
        for g in got:
            f = {"name": g["name"], "url": url, "kind": "", "size": len(g["data"]), "how": "", "chars": 0, "data": g["data"]}
            f["kind"], t, f["how"] = extract(g["name"], g["data"])
            f["how"] = "Aside · " + f["how"]
            f["chars"] = len(_ns(t))
            res["files"].append(f)
            if t and not re.search(r"별지|서식|양식|동의서", g["name"]):
                texts.append(t)
    # 마이홈은 이 프로그램이 첨부를 직접 요청하지 않는다(robots 금지 주소) — 링크 형태와 관계없이 목록을 비운다
    for a in ([] if n.get("source") == "myhome" else attachments(n, html, url)[:max_files]):
        f = {"name": a["name"], "url": a["url"], "kind": "", "size": 0, "how": "", "chars": 0, "data": b""}
        try:
            data = get(a["url"], referer=url, session=sess, timeout=90, tries=tries).content
        except Exception as e:
            f["how"] = f"내려받기 실패({type(e).__name__})"
            res["files"].append(f)
            continue
        f["data"], f["size"] = data, len(data)
        if not need and sniff(a["name"], data) in ("jpg", "png", "gif"):
            f["kind"], t, f["how"] = sniff(a["name"], data), "", "받음(조건은 출처에서 이미 읽음)"
        else:
            f["kind"], t, f["how"] = extract(a["name"], data)
        f["chars"] = len(_ns(t))
        if f["kind"] == "html":
            f["how"] = "파일 대신 웹페이지가 옴(막힘·로그인)"
        res["files"].append(f)
        if t and not re.search(r"별지|서식|양식|동의서", a["name"]):
            texts.append(t)
    gh_apply = ""
    if n.get("source") == "gh" and not res["files"] and html:
        import extra_sources as XS
        gh_apply = XS.parse_gh_view(html, n.get("raw_title") or n.get("title", ""))["apply_url"]   # 본문(.b-content-box)에 청약센터 안내가 있을 때만(메뉴·푸터 링크는 모든 글에 있음)
    if gh_apply:
        res["site_only"] = True                      # 공고문이 GH주택청약센터에만 있고 이 글에는 첨부가 없음(65394) — 카드에 '공고문 확인' + 신청 링크
        res["no_files_reason"] = "공고문은 GH주택청약센터(apply.gh.or.kr)에만 있음"
    if not texts and html:                           # 첨부에서 못 읽으면 다른 방법: 페이지 본문 글자
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "html.parser")
        for x in soup(["script", "style", "nav", "header", "footer"]):
            x.decompose()
        body = soup.get_text("\n", strip=True)
        texts.append(body)
        res["problems"].append("첨부 글자 없음 → 페이지 본문으로 대체")
    res["text"] = "\n".join(texts)
    if n.get("source") == "myhome" and html:
        try:
            res["myhome_types"] = myhome_types(html, url, sess, kind=_first_kind(n))
        except Exception as e:                      # 못 읽으면 API 값(면적 없음)을 그대로 쓴다
            res["problems"].append(f"마이홈 공급 목록 읽기 실패({type(e).__name__})")
    return res


# ─────────────────────────── 마이홈 공급 목록 ───────────────────────────
# 마이홈 공고 페이지의 스크립트에 단지·타입별 공급 목록(suplyList: houseSn·styleNm·prvuseAr·rentGtn·mtRntchrg)과
# 그 페이지 단지의 이름(houseList: houseSn·hsmpNm)이 들어 있다. 공공데이터 API 에는 전용면적이 없어 이 값으로 채운다.
# 다른 단지 이름은 같은 공고의 &houseSn=번호 페이지에서 읽는다(robots 허용 경로, 2026-11-24 확인).

ASIDE_JS = r"""
const page = await openTab(%s);
const out = await page.evaluate(async () => {
  const res = [];
  const links = [...document.querySelectorAll('a[href^="javascript:fnDownFile"]')];
  for (const a of links.slice(0, 2)) {
    const m = a.getAttribute('href').match(/fnDownFile\('(\w+)',\s*'(\d+)'\)/);
    if (!m) continue;
    try {
      const r = await fetch('/hws/com/fms/cvplFileDownload.do', {method: 'POST', body: new URLSearchParams({atchFileId: m[1], fileSn: m[2]})});
      const buf = new Uint8Array(await r.arrayBuffer());
      let s = '';
      for (let i = 0; i < buf.length; i += 0x8000) s += String.fromCharCode(...buf.subarray(i, i + 0x8000));
      res.push({name: a.textContent.trim(), status: r.status, b64: btoa(s)});
    } catch (e) { res.push({name: a.textContent.trim(), error: String(e)}); }
  }
  return {links: links.length, files: res};
});
await page.close();
console.log('ASIDE_JSON ' + JSON.stringify(out));
"""


_ASIDE_DONE: dict[str, tuple[list[dict], str]] = {}


def aside_myhome_files(page_url: str, timeout: int = 150) -> tuple[list[dict], str]:
    """맥북 전용: 사용자 브라우저(Aside CLI)로 마이홈 공고 페이지를 열어 공고문(fnDownFile 링크) 최대 2개를 받는다.
    돌려주는 값: ([{name, data}], 실패 이유). 페이지 버튼과 같은 요청(POST)이라 사이트 동작 그대로다."""
    import base64, shutil, subprocess
    exe = shutil.which("aside") or os.path.expanduser("~/.local/bin/aside")
    if not os.path.exists(exe):
        return [], "aside 명령 없음"
    try:
        p = subprocess.run([exe, "repl", "--file", "-"], input=ASIDE_JS % json.dumps(page_url), capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return [], "시간 초과"
    line = next((ln for ln in p.stdout.splitlines() if ln.startswith("ASIDE_JSON ")), "")
    if not line:
        return [], f"응답 없음(종료 {p.returncode})"
    try:
        d = json.loads(line[len("ASIDE_JSON "):])
    except ValueError:
        return [], "응답 해석 실패"
    if not d.get("links"):
        return [], "공고 페이지에 공고문 링크 없음"
    got, bad = [], []
    for f in d.get("files", []):
        data = base64.b64decode(f.get("b64", "")) if f.get("b64") else b""
        if f.get("status") == 200 and data:
            got.append({"name": f["name"][:80] or "공고문", "data": data})
        else:
            bad.append(f.get("error") or f"HTTP {f.get('status')}")
    return got, "; ".join(bad)[:80]


def _js_objs(html: str, var: str) -> list[dict]:
    return [dict(re.findall(r"(\w+)\s*:\s*\"([^\"]*)\"", b))
            for b in re.findall(var + r"\.push\(\{(.*?)\}\)", html, re.S)]


def _first_kind(n: dict) -> str:
    return next((t.get("kind", "") for t in n.get("types") or [] if t.get("kind")), "")


def myhome_types(html: str, url: str, sess=None, kind: str = "", max_pages: int = 8) -> list[dict]:
    """[{kind, label('단지 타입'), area, prices:[{ratio, deposit(만원), rent(만원)}]}]. 목록이 없으면 []."""
    import myhome as MH
    sup = _js_objs(html, "suplyList")
    if not sup:
        return []
    names = {h.get("houseSn"): h.get("hsmpNm", "") for h in _js_objs(html, "houseList")}
    pid = sup[0].get("pblancId", "")
    for sn in dict.fromkeys(s.get("houseSn") for s in sup):
        if sn in names or not pid or max_pages <= 0:
            continue
        max_pages -= 1
        u = urljoin(url, f"/hws/portal/sch/selectRsdtRcritNtcDetailView.do?pblancId={pid}&houseSn={sn}")
        try:
            names.update({h.get("houseSn"): h.get("hsmpNm", "") for h in _js_objs(get(u, session=sess, tries=1, timeout=30).text, "houseList")})
        except Exception:
            pass
    out = []
    for s in sup:
        house = names.get(s.get("houseSn")) or ""
        t = {"kind": kind, "label": f"{house} {s.get('styleNm', '')}".strip()[:24] or "확인 실패",
             "area": s.get("prvuseAr", ""),
             "prices": [{"ratio": "기준", "deposit": MH.money(s.get("rentGtn"), "dep"),
                         "rent": MH.money(s.get("mtRntchrg"), "rent")}]}
        if t not in out:
            out.append(t)
    return out


# ─────────────────────────── 조건 채우기 ───────────────────────────

YMD = re.compile(r"(20\d{2})\s*[.\-년]\s*(\d{1,2})\s*[.\-월]\s*(\d{1,2})\s*[.일]?\s*(?:[（(]\s*([월화수목금토일])\s*[)）])?")


def _date_of(m) -> tuple:
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))), m.group(4) or ""


def deadline_from_text(text: str) -> str:
    """'접수·신청 기간' 머리 줄부터 아래 3줄 중 날짜가 처음 나오는 줄에서 마감을 고른다 → 'M/D(요일)'.
    그 줄에 '~ 날짜'가 있으면 그 날짜(기간의 끝), 없으면 그 줄의 가장 늦은 날짜.
    머리 줄에 발표·추첨 열이 같이 있으면(표가 섞임) '~ 날짜'만 인정. 못 찾으면 ''(관문이 '마감' 실패로 표시)."""
    lines = (text or "").split("\n")
    d = _deadline_from_block(lines)                 # '▣ 접수일정' 블록이 있으면 그 안의 가장 늦은 날(방문·인터넷 접수가 섞인 표)
    if d:
        return d
    d = _deadline_from_detail(lines)                # SH 장기전세 '청약 신청 세부 일정 및 장소'(순위별 접수일이 표 칸에 흩어짐)
    if d:
        return d
    for i, ln in enumerate(lines):
        if not re.search(r"(접수|신청)(기간|일정|일시|기한|마감)|신청서접수|청약(기간|일정)", _sp(ln)):
            continue
        if re.search(r"등기|계약|입주(기간|예정|시기)|공고일|자격|서류제출|방법", ln):
            continue
        mixed = bool(re.search(r"발표|추첨|당첨", ln))
        for ln2 in lines[i:i + 4]:
            if re.search(r"공고일|계약", ln2):
                continue
            tilde = [_date_of(m) for m in re.finditer(r"~\s*" + YMD.pattern, ln2) if _ok(m)]
            if tilde:
                return _fmt(max(tilde))
            m2 = re.search(r"~\s*(?:20\d{2}\s*[.\-]\s*)?(\d{1,2})\s*[.\-]\s*(\d{1,2})\s*\.?\s*(?:[（(]\s*([월화수목금토일])\s*[)）])?", ln2)
            if m2 and 1 <= int(m2.group(1)) <= 12 and 1 <= int(m2.group(2)) <= 31:   # 끝 날짜의 연도 생략('… 10:00 ~ 12. 18.(금)')
                return f"{int(m2.group(1))}/{int(m2.group(2))}" + (f"({m2.group(3)})" if m2.group(3) else "")
            if mixed:
                continue
            ds = [_date_of(m) for m in YMD.finditer(ln2) if _ok(m)]
            if ds:
                return _fmt(max(ds))
    d = _deadline_from_rows(lines)
    return d or _deadline_from_label_line(lines) or _deadline_from_columns(lines)


def _deadline_from_block(lines: list[str]) -> str:
    """'▣ 접수일정' 블록(SH 신내의료안심주택 314144): 방문 청약(12/15~12/16)과 인터넷 청약(~12/17 17:00)이 한 표에 섞여 있어
    블록 안(다음 '▣' 머리 전까지)의 연도 있는 날짜 중 가장 늦은 날을 마감으로 쓴다. 블록이 없으면 ''."""
    for i, ln in enumerate(lines):
        if not re.match(r"\s*▣\s*접수\s*일정", ln):
            continue
        ds = []
        for ln2 in lines[i + 1:i + 25]:
            if re.match(r"\s*▣", ln2):
                break
            ds += [_date_of(m) for m in YMD.finditer(ln2) if _ok(m)]
        if ds:
            return _fmt(max(ds))
    return ""


DETAIL_HEAD = re.compile(r"청약\s*신청\s*세부\s*일정")
DETAIL_END = re.compile(r"^\s*(?:0\d\s*\||\d\s+[가-힣]{2,})")     # 다음 장 머리('02 | 신청관련 문의', '3 공급 현황'). 쪽 바닥글 '10 | 서울…'은 아님


def _deadline_from_detail(lines: list[str]) -> str:
    """'청약 신청 세부 일정 및 장소' 블록(SH 장기전세 제52차 315155·미리내집 제9차 315160): 1·2·3·4순위 접수일이 표 칸에
    흩어져 있어(1순위 1/14~1/15, 2순위 1/18, 3·4순위 1/19) 블록 안(다음 장 머리 전, 최대 160줄)의 연도 있는 날짜 중
    가장 늦은 날을 마감으로 쓴다. 접수 결과 게시·발표 줄은 뺀다. 블록이 없으면 ''."""
    for i, ln in enumerate(lines):
        if not DETAIL_HEAD.search(ln):
            continue
        ds = []
        for ln2 in lines[i + 1:i + 160]:
            if DETAIL_END.match(ln2):
                break
            if re.search(r"결과|게시|발표|가능\s*여부", ln2):
                continue
            if re.search(r"입주\s*(?:예정|기간|지정)|계약\s*체결", ln2):
                continue                            # 청년안심주택 315688: 세부일정 표 바로 아래 '■ 입주예정 : 2027.07.01 ~ 07.30' 은 접수가 아님
            ds += [_date_of(m) for m in YMD.finditer(ln2) if _ok(m)]
        if ds:
            return _fmt(max(ds))
    return ""


LABEL_RANGE = re.compile(
    r"(?:신청|청약)\s*접수\s*[:：]?[^~\n]*?(?:20\d{2}\s*[.\-]\s*)?(\d{1,2})\s*[.\-]\s*(\d{1,2})\s*\.?\s*(?:[（(]\s*([월화수목금토일])\s*[)）])?"
    r"\s*(?:\d{1,2}:\d{2})?\s*~\s*(?:20\d{2}\s*[.\-]\s*)?(\d{1,2})\s*[.\-]\s*(\d{1,2})\s*\.?\s*(?:[（(]\s*([월화수목금토일])\s*[)）])?")


def _deadline_from_label_line(lines: list[str]) -> str:
    """'* 인터넷 청약 신청접수: 2026. 12. 14.(월) 10:00 ~ 12. 18.(금) 17:00'(SH 우선공급 314150): 같은 줄에 '신청접수' 와
    'A ~ B' 가 있고 B 의 연도가 빠져도 B 를 마감으로 쓴다(서류제출·계약·등기 줄은 제외)."""
    for ln in lines:
        if re.search(r"서류|계약|등기|발표", ln):
            continue
        m = LABEL_RANGE.search(ln)
        if m and 1 <= int(m.group(4)) <= 12 and 1 <= int(m.group(5)) <= 31:
            return f"{int(m.group(4))}/{int(m.group(5))}" + (f"({m.group(6)})" if m.group(6) else "")
    return ""


ROW_RANGE = re.compile(r"^\s*(?:[•·∙○◦\-*]?\s*(?:입주자\s*)?모집\s*공고\s*및\s*)?(?:신청|청약|서류)\s*접수\b[^~\n]*?(?:20)?(\d{2})\s*[.\-]\s*(\d{1,2})\s*[.\-]\s*(\d{1,2})\s*\.?\s*(?:[（(]\s*([월화수목금토일])\s*[)）])?\s*~\s*(?:20)?(\d{2})\s*[.\-]\s*(\d{1,2})\s*[.\-]\s*(\d{1,2})\s*\.?\s*(?:[（(]\s*([월화수목금토일])\s*[)）])?")


def _deadline_from_rows(lines: list[str]) -> str:
    """일정 표의 세로 줄 '신청접수 2026.11.30 ~ 2026.12.07 …'(SH 특화형 매입임대 313943),
    '서류접수 26.11.30 ~26.12.01 …'(313947, 두 자리 연도), '• 모집공고 및 서류접수 : 2026. 12. 15.(화) ~ 2027. 1. 3.(일)'
    (SH 백암복지재단 314905, 머리표·'모집공고 및' 앞붙음): 줄 맨 앞이 접수 단계이고 같은 줄에 'A ~ B' 가 있을 때만 B 를 마감으로 쓴다."""
    for ln in lines:
        m = ROW_RANGE.match(ln)
        if m and 1 <= int(m.group(6)) <= 12 and 1 <= int(m.group(7)) <= 31:
            return f"{int(m.group(6))}/{int(m.group(7))}" + (f"({m.group(8)})" if m.group(8) else "")
    return ""


def apply_start_from_text(text: str) -> str:
    """접수·신청 기간 줄에서 'A ~ B' 의 A → 'M/D(요일) HH:MM'. 못 찾으면 ''(카드에는 마감만 나온다)."""
    lines = (text or "").split("\n")
    for i, ln in enumerate(lines):
        if not re.search(r"(접수|신청)(기간|일정|일시)|청약(기간|일정)", _sp(ln)):
            continue
        if re.search(r"등기|계약|입주(기간|예정|시기)|공고일|자격|서류제출|방법|발표|추첨|당첨", ln):
            continue
        for ln2 in lines[i:i + 3]:
            m = re.search(YMD.pattern + r"\s*(\d{1,2}:\d{2})?\s*~", ln2)
            if m and _ok(m):
                (y, mo, d), wd = _date_of(m)
                s = f"{mo}/{d}" + (f"({wd})" if wd else "")
                return s + (f" {m.group(5)}" if m.group(5) else "")
    for ln in lines:  # 세로 일정 표 '신청접수 A ~ B'
        m = ROW_RANGE.match(ln)
        if m and 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31:
            return f"{int(m.group(2))}/{int(m.group(3))}" + (f"({m.group(4)})" if m.group(4) else "")
    for ln in lines:  # '인터넷 청약 신청접수: A 10:00 ~ B'
        if re.search(r"서류|계약|등기|발표", ln):
            continue
        m = LABEL_RANGE.search(ln)
        if m and 1 <= int(m.group(1)) <= 12 and 1 <= int(m.group(2)) <= 31:
            t = re.search(r"(\d{1,2}:\d{2})\s*~", ln)
            return f"{int(m.group(1))}/{int(m.group(2))}" + (f"({m.group(3)})" if m.group(3) else "") + (f" {t.group(1)}" if t else "")
    return ""


YMD2 =re.compile(r"[‘'’`]\s*(\d{2})\s*\.\s*(\d{1,2})\s*\.\s*(\d{1,2})\s*\.?\s*(?:[（(]\s*([월화수목금토일])\s*[)）])?")
STEP = re.compile(r"모집공고|청약접수|신청접수|인터넷청약|청약신청|서류제출|서류접수|자산소명|당첨자발표|계약체결")


def _deadline_from_columns(lines: list[str]) -> str:
    """'공급절차 및 일정' 가로 표(SH 보증금지원형 313843): 머리 줄 '입주자 모집공고 청약접수 서류제출' 아래 줄에
    "'26.11.25.(수) '26.12.14.(월) ~ '26.12.16.(수) …" 처럼 칸마다 날짜(두 자리 연도)가 이어진다.
    머리 칸 수와 날짜 칸 수가 같을 때만 '접수' 칸의 끝 날짜를 마감으로 고른다. 못 찾으면 ''."""
    for i, ln in enumerate(lines):
        heads = STEP.findall(_sp(ln))
        acc = [k for k, h in enumerate(heads) if h in ("청약접수", "신청접수", "인터넷청약", "청약신청")]
        if len(heads) < 2 or not acc:
            continue
        for ln2 in lines[i + 1:i + 3]:
            cells, end = [], 0
            for m in YMD2.finditer(ln2):
                if not (1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31):
                    continue
                d = ((2000 + int(m.group(1)), int(m.group(2)), int(m.group(3))), m.group(4) or "")
                if cells and "~" in ln2[end:m.start()]:
                    cells[-1] = d                         # 'A ~ B' 는 한 칸 — 끝 날짜로 바꾼다
                else:
                    cells.append(d)
                end = m.end()
            if cells:
                rest = re.sub(r"[~▶\s]", "", YMD2.sub("", ln2))
                merged = len(YMD2.findall(ln2)) - len(cells)
                # 날짜 아닌 칸('별도통보' 등)이 섞였거나, '~' 뒤 끝 날짜를 못 읽었으면 칸을 맞출 수 없어 포기(검수 1/2)
                if rest or ln2.count("~") != merged or len(cells) != len(heads):
                    return ""
                return _fmt(cells[acc[0]])
    return ""


CELL_HEAD = re.compile(r"^(?:입주|청약|인터넷)?(?:신청|접수|청약)(?:서)?(?:접수)?(?:기간|일정|일시)$")
CELL_DATE = re.compile(r"[‘'’`]?\s*(?:20)?(\d{2})\s*[.\-]\s*(\d{1,2})\s*[.\-]\s*(\d{1,2})\s*\.?\s*(?:[（(]\s*([월화수목금토일])\s*[)）])?")


def deadline_from_pdf_tables(data: bytes, pages: int = 20) -> str:
    """일정 표의 칸이 세로로 쪼개져 글자 줄로는 안 읽히는 공고(SH 사회주택 화곡 314746: '입주신청기간' 칸 아래
    '26.12.14.(월) / ~ / 26.12.21.(월)' 이 세 줄로 나뉘고 옆 칸 글자와 섞임): PDF 표에서 칸 전체가 접수·신청 기간
    머리인 칸(표의 첫 칸일 때만)을 찾아 바로 아래 칸의 '~' 뒤 날짜(연도 있는 것만)를 마감으로 쓴다. 못 찾으면 ''."""
    from pdfparse import open_pdf
    try:
        with open_pdf(data) as pdf:
            for page in pdf.pages[:pages]:
                if not re.search(r"(신청|접수|청약)(서)?(접수)?(기간|일정|일시)", _sp(page.extract_text() or "")):
                    continue                        # 그런 머리 글자가 없는 쪽은 표를 읽지 않는다(큰 PDF 는 표 읽기가 느림)
                for t in page.extract_tables():
                    for i, row in enumerate(t[:-1]):
                        for k, c in enumerate(row):
                            # 첫 칸이 머리인 '절차 흐름' 표만 — '구분 | 신청기간' 처럼 공급 유형별 행이 있는 표(힐스테이트 32)는
                            # 행마다 기간이 다를 수 있어 고르지 않는다(관문이 '마감' 실패로 표시)
                            if k != 0 or not CELL_HEAD.match(_sp(c or "")):
                                continue
                            below = t[i + 1][k] or ""
                            if "~" not in below:
                                continue
                            m = CELL_DATE.search(below.split("~", 1)[1])
                            if m and _ok(m):
                                return _fmt(((2000 + int(m.group(1)), int(m.group(2)), int(m.group(3))), m.group(4) or ""))
    except Exception:
        return ""
    return ""


COL_HEAD = re.compile(r"(?:인터넷)?(?:신청|청약)접수")
COL_DATE = re.compile(r"(?:(?:20)?(\d{2})\s*\.\s*)?(\d{1,2})\s*\.\s*(\d{1,2})\s*\.?\s*(?:[（(]\s*([월화수목금토일])\s*[)）])?")


def deadline_from_pdf_columns(data: bytes, pages: int = 20) -> str:
    """선 없는 가로 일정 표(SH 청년 매입임대 315686): 머리 칸 '인터넷 / 신청접수' 바로 아래에 같은 가로 위치로
    '27.1.18.(월) / ~ / 1.20.(수)' 가 세 줄로 쌓여 있어 글자 줄로는 칸이 섞이고 PDF 표로도 칸이 안 잡힌다.
    낱말 위치로 머리 낱말과 가로로 겹치는 바로 아래(90pt 안) 낱말만 모아 'A ~ B' 일 때 B 를 마감으로 쓴다.
    A 에는 연도가 있어야 한다(날짜 칸이 아닌 글을 잘못 읽지 않게). 접수 칸이 여럿(특별·일반 등)이고 마감이 서로 다르면
    어느 것이 마감인지 알 수 없어 ''(관문이 '마감' 실패로 표시, 검수 1/2). 못 찾으면 ''."""
    from pdfparse import open_pdf
    found = set()
    try:
        with open_pdf(data) as pdf:
            for page in pdf.pages[:pages]:
                if not COL_HEAD.search(_sp((page.extract_text() or "").replace("\x00", " "))):
                    continue
                words = page.extract_words()
                for h in words:
                    if not COL_HEAD.fullmatch(_sp(h["text"].replace("\x00", " "))):
                        continue
                    x0, x1 = h["x0"] - 8, h["x1"] + 8
                    below = sorted((w for w in words if h["bottom"] < w["top"] < h["bottom"] + 90
                                    and x0 <= (w["x0"] + w["x1"]) / 2 <= x1), key=lambda w: w["top"])
                    joined = " ".join(w["text"].replace("\x00", " ") for w in below)
                    if joined.count("~") != 1 or re.search(r"[가-힣]{2,}", re.sub(r"[（(][월화수목금토일][)）]", "", joined)):
                        continue                    # 날짜·물결표만 있는 칸만(다른 글이 섞이면 칸을 잘못 잡은 것)
                    a, b = joined.split("~")
                    ma, mb = COL_DATE.search(a), COL_DATE.search(b)
                    if not (ma and ma.group(1) and mb and _ok(ma) and _ok(mb)):
                        continue
                    found.add(f"{int(mb.group(2))}/{int(mb.group(3))}" + (f"({mb.group(4)})" if mb.group(4) else ""))
    except Exception:
        return ""
    return found.pop() if len(found) == 1 else ""


def _ok(m) -> bool:
    return 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31


def _fmt(d) -> str:
    (y, mo, dd), wd = d
    return f"{mo}/{dd}" + (f"({wd})" if wd else "")


def _sp(s):
    return re.sub(r"\s+", "", s)


WON = r"\d{1,3}(?:,\d{3}){2,}"          # 1,000,000 이상(원 단위)


def rent_rows_from_text(text: str) -> list[dict]:
    """표를 못 읽은 공고문(예: 옥류서원 — 머리글이 여러 줄로 쪼개짐)의 글자 줄에서 임대조건을 찾는다.
    한 줄에 원 단위 금액이 2개 이상(보증금 ≥ 100만, 월세 1만~300만)이면 한 타입으로 본다.
    전용면적은 그 줄 바로 윗줄이 소수만 있는 줄이면 그 첫 값, 아니면 줄 안의 소수 중 20 이상 첫 값."""
    out = []
    lines = (text or "").split("\n")
    for i, ln in enumerate(lines):
        nums = [int(x.replace(",", "")) for x in re.findall(WON + r"|\d{1,3}(?:,\d{3})", ln)]
        big = [x for x in nums if x >= 1_000_000]
        if not big:
            continue
        dep = big[0]
        rest = nums[nums.index(dep) + 1:]
        rent = next((x for x in rest if 10_000 <= x <= 3_000_000 and x < dep), None)
        if rent is None or not (5_000_000 <= dep <= 1_500_000_000):
            continue
        prev = lines[i - 1].strip() if i else ""
        area = ""
        if re.fullmatch(r"[\d.\s()]+", prev) and re.search(r"\d+\.\d+", prev):
            area = re.search(r"\d+\.\d+", prev).group(0)
        else:
            m = next((x for x in re.findall(r"\d+\.\d+", ln.split(f"{dep:,}")[0]) if 20 <= float(x) <= 200), "")
            area = m
        head = ln.split(f"{dep:,}")[0]
        label = re.sub(r"\b\d{2,3}\.\d{1,2}\b", "", head)          # 면적 값만 지운다('1.5룸'은 남김)
        label = re.sub(r"^\s*\d+\s+", "", label).strip()
        sup = re.search(r"(특별|일반|우선)\s*공급(\([^)]*\))?", label)      # '일반공급 102동 25세대, …' → '일반공급'
        label = sup.group(0).replace(" ", "") if sup else label[:16]
        out.append({"kind": "", "label": label, "area": area,
                    "prices": [{"ratio": "-", "deposit": round(dep / 10_000, 2), "rent": round(rent / 10_000, 2)}]})
    if not out:
        out = _list_rows(lines)
    if not out:
        out = _supply_rows(lines)
    if not out and JEONSE_HEAD.search(text or ""):
        out = _jeonse_rows(lines)
    if not out and re.search(r"\(\s*천\s*원\s*\)", text or ""):
        out = _kchun_rows(lines)
    if not out and re.search(r"단위\s*[:：]?\s*만\s*원", text or ""):
        out = _man_rows(lines)
    return out if 1 <= len(out) <= 40 else []


LIST_ROW = re.compile(r"^\s*\d+\s+(?:\S+\s+)?(\S+구)\s+\d{3,4}\s+.*?\s(\d{2,3}(?:\.\d{1,2})?)\s+\S+\s+(\d{2,3}[A-Z]?)\s+"
                      r"(?:전체동\s*설치|일부동\s*설치|미설치|설치|없음)\s+(\d{1,3}(?:,\d{3})+)\s+(\d[\d,\s]*)\s*$")


def _list_rows(lines: list[str]) -> list[dict]:
    """SH 주택목록 표('번호 구분 자치구 호 주택명 주소 전용면적 구조 주택형 승강기 임대보증금 월임대료', 314150): 한 줄 = 한 호.
    PDF 가 월 임대료의 천 단위 앞자리를 띄어 쓴다('1,000,000 3 73,600' = 373,600원) → 숫자 사이 공백을 붙여 읽는다.
    같은 자치구·주택형·면적·금액은 한 행으로 합친다."""
    out, seen = [], set()
    for ln in lines:
        m = LIST_ROW.match(ln)
        if not m:
            continue
        gu, area, typ, dep, rent = m.groups()
        dep = int(dep.replace(",", ""))
        rent = int(re.sub(r"[\s,]", "", rent))
        if not (100_000 <= dep <= 1_500_000_000 and 10_000 <= rent <= 3_000_000):
            continue
        key = (gu, typ, area, dep, rent)
        if key in seen:
            continue
        seen.add(key)
        out.append({"kind": "", "label": f"{gu} {typ}", "area": area,
                    "prices": [{"ratio": "-", "deposit": round(dep / 10_000, 2), "rent": round(rent / 10_000, 2)}]})
    return out


SUPPLY_ROW = re.compile(r"(\d{2,3}\.\d{1,2})\s+\d+\.\d+\s+\d+\.\d+\s+\d+\.\d+\s+\d+\.\d+\s+"
                        r"(\d{1,3}(?:,\d{3})+)\s+(\d{1,3}(?:,\d{3})+)\s+(\d{1,3}(?:,\d{3})+)\s+(\d{1,3}(?:,\d{3})+)\s*$")


def _supply_rows(lines: list[str]) -> list[dict]:
    """SH 공급대상 표(신내의료안심주택 314144): 한 줄에 '전용 주거공용 기타공용 지하 합계 | 임대보증금(천원) 계·계약금·잔금 | 월임대료(원)'.
    보증금 계 = 계약금 + 잔금 일 때만 한 행으로 본다(다른 표 줄을 잘못 읽지 않게). 타입 이름은 위 3줄 안의 '18㎡' 줄."""
    out = []
    for i, ln in enumerate(lines):
        m = SUPPLY_ROW.search(ln)
        if not m:
            continue
        area, dep, down, rest, rent = m.groups()
        d, a, b, w = (int(x.replace(",", "")) for x in (dep, down, rest, rent))
        if d != a + b or not (10_000 <= w <= 3_000_000):
            continue
        near = [x.strip() for x in lines[max(0, i - 3):i]]
        label = next((f"{mm.group(1)}㎡" for x in reversed(near) if (mm := re.fullmatch(r"(\d{2,3})\s*㎡", x))), "")
        out.append({"kind": "", "label": label, "area": area,
                    "prices": [{"ratio": "-", "deposit": round(d / 10, 2), "rent": round(w / 10_000, 2)}]})   # 천원→만원, 원→만원
    return out


KCHUN_ROW = re.compile(r"(?:^|\s)(\d{1,3})\s+(\d{1,3},\d{3})\s+(\d{1,3},\d{3})\s+"
                       r"(\d{2,3}\.\d{2})\s+(\d{1,3}\.\d{2})\s+(\d{1,3}\.\d{2})\s+(\d{2,3}\.\d{2})\s*$")


def _kchun_rows(lines: list[str]) -> list[dict]:
    """SH·자치구 공급현황 표(마곡 이음스테이 도전숙 314237): 한 줄에 '공급유형 주택유형 공급호수 | 보증금(천원) 월 임대료(원) |
    전용 공용 기타공용 합계'. 금액이 면적보다 앞이고 천원 단위라 다른 읽기 방식에 안 걸린다.
    전용+공용+기타공용 = 합계(±0.02) 일 때만 한 행으로 본다(다른 표 줄을 잘못 읽지 않게). 타입 이름은 그 줄(또는 위 2줄)의 '21㎡형'."""
    out = []
    for i, ln in enumerate(lines):
        m = KCHUN_ROW.search(ln)
        if not m:
            continue
        _, dep, rent, a, b, c, tot = m.groups()
        d, w = int(dep.replace(",", "")), int(rent.replace(",", ""))
        if abs(float(a) + float(b) + float(c) - float(tot)) > 0.02:
            continue
        if not (1_000 <= d <= 1_500_000 and 10_000 <= w <= 3_000_000):      # 보증금 100만~15억(천원), 월세 1만~300만(원)
            continue
        label = next((mm.group(0).replace(" ", "") for x in [ln] + lines[max(0, i - 2):i][::-1]
                      if (mm := re.search(r"\d{2,3}\s*㎡\s*형", x))), "")
        out.append({"kind": "", "label": label, "area": a,
                    "prices": [{"ratio": "-", "deposit": round(d / 10, 2), "rent": round(w / 10_000, 2)}]})   # 천원→만원, 원→만원
    return out


JEONSE_HEAD = re.compile(r"전세\s*금액\s*\(\s*천\s*원\s*\)")
JEONSE_ROW = re.compile(r"(\d{1,3}(?:,\d{3})+)\s+(\d{1,3}(?:,\d{3})+)\s+(\d{1,3}(?:,\d{3})+)\s+"
                        r"(\d{2,3}\.\d{2})\s+(\d{1,3}\.\d{2})\s+(\d{1,3}\.\d{2})\s+(\d{2,3}\.\d{1,2})")   # 합계는 끝 0 이 빠지기도 함(171.4)


def _jeonse_rows(lines: list[str]) -> list[dict]:
    """SH 장기전세 공급표(제52차 315155·미리내집 제9차 315160): 한 줄에 '전세금액(천원) 계·계약금(10%)·잔금(90%) |
    주거전용 주거공용 기타공용 합계'. 월세가 없고 단지·유형 행이 100개를 넘어 카드 한 장에 다 못 싣는다
    → 전용면적(정수 ㎡)별로 묶어 한 행: 면적은 그 묶음의 가장 작은 값(30㎡ 기준 판정용), 보증금은 최저~최고(만원), 월세 0.
    계 = 계약금 + 잔금, 전용+공용+기타 = 합계(±0.02) 일 때만 한 행으로 본다(다른 표 줄을 잘못 읽지 않게)."""
    groups: dict[int, dict] = {}
    for ln in lines:
        m = JEONSE_ROW.search(ln)
        if not m:
            continue
        tot, down, rest = (int(m.group(k).replace(",", "")) for k in (1, 2, 3))
        a, b, c, s = (float(m.group(k)) for k in (4, 5, 6, 7))
        if tot != down + rest or abs(a + b + c - s) > 0.02 or not (10_000 <= tot <= 2_000_000):   # 1천만~20억(천원)
            continue
        g = groups.setdefault(int(a), {"areas": set(), "deps": set()})
        g["areas"].add(a)
        g["deps"].add(tot)
    out = []
    for k in sorted(groups):
        g = groups[k]
        lo, hi = min(g["deps"]) / 10, max(g["deps"]) / 10          # 천원→만원
        dep = lo if lo == hi else f"{_man(lo)}~{_man(hi)}"
        out.append({"kind": "", "label": f"{k}㎡형", "area": f"{min(g['areas']):.2f}",
                    "prices": [{"ratio": "전세", "deposit": dep, "rent": 0}]})
    return out


def jeonse_rows_from_files(files: list[dict], pages: int = 80) -> list[dict]:
    """read() 는 PDF 앞 20쪽만 글자로 읽는다. 장기전세 공급표는 그 뒤까지 이어지기도 해서(제52차 315155: 15~21쪽 —
    20쪽까지만 읽으면 114㎡ 최저 금액이 빠짐) 전세금액(천원) 머리가 있는 PDF 는 전체 쪽으로 다시 읽어 묶는다. 없으면 []."""
    for f in files or []:
        if f.get("kind") != "pdf" or not f.get("data"):
            continue
        try:
            t, _ = pdf_text(f["data"], pages=pages)
        except Exception:
            continue
        if JEONSE_HEAD.search(t):
            rows = _jeonse_rows(t.split("\n"))
            if rows:
                return rows
    return []


BUY_HEAD = re.compile(r"주택형\s+전용면적\s+1\s*순위\s*\(\s*시세\s*(\d{1,2})\s*%\s*적용\s*\)\s+"
                      r"(\d)\s*[~∼～\-·]\s*(\d)\s*순위\s*\(\s*시세\s*(\d{1,2})\s*%\s*적용\s*\)")
BUY_ROW = re.compile(r"^\s*\d+\s+(?:신규|재)공급\s+\S+구\s+.*\s(\d{1,3}(?:\.\d{1,3})?)\s+"
                     + r"\s+".join([r"(\d{1,3}(?:,\d{3})+)"] * 8) + r"\s*$")


BUY_CAND = re.compile(r"^\s*\d+\s+(?:신규|재)공급\s", re.M)


def _buy_list_rows(text: str) -> tuple[list[dict], bool]:
    """SH 청년 매입임대 주택목록(2026-2차 315686): 한 줄 = 한 호(700호) '연번 구분 자치구 호 주택명 주소 주택형 구조 성별 전용면적 |
    1순위(시세 30%) 청년 보증금·임대료, 대학생·취업준비생 보증금·임대료 | 2~3순위(시세 50%) 같은 네 칸'(원).
    호마다 금액이 달라 카드 한 장에 다 못 싣는다 → 전용면적 10㎡ 단위(20㎡대·30㎡대…)로 묶어 한 행:
    면적은 그 묶음의 가장 작은 값(30㎡ 기준 판정용), 가격은 청년 칸만 순위별로 보증금·임대료 최저~최고(만원).
    2~3순위 보증금 ÷ 1순위 보증금 이 머리글의 시세 비율(50/30)과 2% 안에서 맞을 때만 한 호로 본다(다른 표 줄을 잘못 읽지 않게)."""
    h = BUY_HEAD.search(text or "")
    if not h:
        return [], False
    r1, a, b, r2 = int(h.group(1)), h.group(2), h.group(3), int(h.group(4))
    groups: dict[int, dict] = {}
    for ln in (text or "").split("\n"):
        m = BUY_ROW.match(ln)
        if not m:
            continue
        area = float(m.group(1))
        d1, w1, _, _, d2, w2, _, _ = (int(m.group(k).replace(",", "")) for k in range(2, 10))
        if not (1_000_000 <= d1 <= 1_500_000_000 and 10_000 <= w1 <= 3_000_000 and 10_000 <= w2 <= 3_000_000 and 10 <= area <= 200):
            continue
        if abs(d2 / d1 - r2 / r1) > 0.02 * r2 / r1:
            continue
        g = groups.setdefault(int(area // 10) * 10, {"areas": [], "d1": [], "w1": [], "d2": [], "w2": []})
        for k, v in (("areas", m.group(1)), ("d1", d1), ("w1", w1), ("d2", d2), ("w2", w2)):
            g[k].append(v)

    def rng(xs):
        lo, hi = round(min(xs) / 10_000, 1), round(max(xs) / 10_000, 1)   # 원→만원(소수 한 자리)
        return lo if lo == hi else f"{_man(lo)}~{_man(hi)}"
    out, got = [], 0
    for k in sorted(groups):
        g = groups[k]
        got += len(g["d1"])
        out.append({"kind": "", "label": f"{k}㎡대 {len(g['d1'])}호", "area": min(g["areas"], key=float),
                    "prices": [{"ratio": f"1순위 시세 {r1}%", "deposit": rng(g["d1"]), "rent": rng(g["w1"])},
                               {"ratio": f"{a}~{b}순위 시세 {r2}%", "deposit": rng(g["d2"]), "rent": rng(g["w2"])}]})
    return out, got == len(BUY_CAND.findall(text))      # 못 읽은 호 줄이 있으면 '일부 표를 읽지 못함'(범위가 좁게 나올 수 있음)


def buy_list_rows_from_files(files: list[dict], pages: int = 80) -> tuple[list[dict], bool]:
    """read() 는 PDF 앞 20쪽만 읽는다. 주택목록이 더 길 수 있어 머리글이 있는 PDF 는 전체 쪽으로 다시 읽는다.
    → (행, 모든 호 줄을 읽었는지). 없으면 ([], False)."""
    for f in files or []:
        if f.get("kind") != "pdf" or not f.get("data"):
            continue
        try:
            t, _ = pdf_text(f["data"], pages=pages)
        except Exception:
            continue
        rows, whole = _buy_list_rows(t)
        if rows:
            try:
                import pypdfium2 as pdfium
                whole = whole and len(pdfium.PdfDocument(f["data"])) <= pages    # 뒤쪽을 못 읽었으면 일부만
            except Exception:
                pass
            return rows, whole
    return [], False


def _hcol(head: list[str], pat: str, start: int = 0) -> int | None:
    return next((k for k in range(start, len(head)) if re.search(pat, head[k])), None)


def happy_rows_from_pdf(data: bytes, pages: int = 40) -> list[dict]:
    """SH 행복주택 공급표(2026년 3차 315316): '자치구 | 단지명 | 공급유형(㎡) | 공급구분(청년은 소득있음·소득없음 두 줄) | 호수 |
    임대보증금(천원) 계·계약금(20%)·잔금(80%) | 월임대료(원) | 세대별 계약면적 주거전용·주거공용·기타공용·합계'.
    보증금이 천원 단위이고 금액이 면적보다 앞이라 글자 줄 읽기에 안 걸리고, 머리글이 3줄이라 일반 표 읽기도 칸을 못 찾는다.
    pdfplumber 표에서 이 머리글(임대보증금(천원)·계약금·잔금·월임대료(원)·주거전용)이 다 있는 표만 읽는다.
    합쳐진 칸(단지명·유형·구분·면적이 위 행에만 있음)은 위 값을 이어 쓴다. 계 = 계약금 + 잔금 일 때만 한 행. 없으면 []."""
    from pdfparse import open_pdf, _clean
    out = []
    try:
        with open_pdf(data) as pdf:
            for page in pdf.pages[:pages]:
                txt = _sp(page.extract_text() or "")
                if not ("임대보증금(천원)" in txt and "월임대료" in txt):
                    continue                        # 머리 글자가 없는 쪽은 표를 읽지 않는다(큰 PDF 는 표 읽기가 느림)
                for t in page.extract_tables():
                    if len(t) < 4:
                        continue
                    head = [_sp(" ".join(_clean(r[k]) for r in t[:3] if k < len(r))) for k in range(len(t[0]))]
                    c_name, c_type = _hcol(head, r"단지명"), _hcol(head, r"공급유형")
                    c_kind, c_dep = _hcol(head, r"공급구분"), _hcol(head, r"임대보증금\(천원\)")
                    c_rent = _hcol(head, r"월임대료\(원\)")
                    c_area = _hcol(head, r"주거전용")
                    if None in (c_name, c_type, c_kind, c_dep, c_rent, c_area):
                        continue
                    if not (re.search(r"계약금", head[c_dep + 1] if c_dep + 1 < len(head) else "")
                            and re.search(r"잔금", head[c_dep + 2] if c_dep + 2 < len(head) else "")):
                        continue
                    name = typ = kind = area = ""
                    for r in t[3:]:
                        cell = lambda k: _clean(r[k]) if k < len(r) and r[k] is not None else None
                        if cell(c_name) is not None:                # 칸 안 줄바꿈은 낱말 중간에서도 끊긴다('북서울자이폴라\n리스') → 붙인다
                            name, typ, kind, area = " ".join(r[c_name].replace("\n", "").split()), "", "", ""
                        if cell(c_type) is not None:
                            typ, kind, area = cell(c_type), "", ""
                        if cell(c_kind) is not None:
                            kind = _sp(cell(c_kind))
                        if cell(c_area) is not None:
                            area = cell(c_area)
                        sub = cell(c_kind + 1) or ""            # 청년의 '소득있음·소득없음' 칸
                        try:
                            tot, down, rest = (int(_sp(cell(k) or "").replace(",", "")) for k in (c_dep, c_dep + 1, c_dep + 2))
                            rent = int(_sp(cell(c_rent) or "").replace(",", ""))
                        except ValueError:
                            continue
                        if tot != down + rest or not (1_000 <= tot <= 1_500_000 and 10_000 <= rent <= 3_000_000):
                            continue
                        if not re.fullmatch(r"\d{1,3}\.\d{1,2}", area or ""):
                            continue
                        nm = re.sub(r"_?\(?서울리츠\s*\d\s*호\)?", "", name).strip()   # 소유 표시('_서울리츠2호')는 단지 이름이 아님
                        label = f"{nm[:20]} {typ}형" + (f" {_sp(sub)}" if re.search(r"소득", sub) else "")
                        out.append({"kind": kind, "label": label.strip(), "area": area,
                                    "prices": [{"ratio": "-", "deposit": round(tot / 10, 2), "rent": round(rent / 10_000, 2)}]})
    except Exception:
        return []
    return out


SAFE_RATIO = re.compile(r"(?:^|\n)\s*([A-D])\s+시중\s*시세\s*(\d{2})\s*%")


def safe_rows_from_pdf(data: bytes, pages: int = 40) -> list[dict]:
    """SH 청년안심주택(공공임대) 공급표(2026년 3차 315688): '단지명(+주소) | 공급유형 | 평면유형(㎡) | 신청자격 | 공급호수 |
    임대료구분(A·B·C·D) | 임대보증금(천원) 계·계약금(20%)·잔금(80%) | 월임대료(원)'. 단지명 칸(여러 행 합침)과 월임대료 칸은
    표 칸 선이 없어 pdfplumber 표에 글자가 안 들어온다 → 그 두 칸만 낱말 위치로 읽는다(행의 세로 범위 안 낱말 = 그 행 값,
    단지 경계 = 단지명 칸을 가로지르는 가로선). 유형·면적·자격은 위 행 값을 이어 쓴다. 계 = 계약금 + 잔금 일 때만 한 가격.
    임대료구분은 공고문 앞 'A 시중시세 30%' 줄로 비율을 붙인다. 돌려주는 값 (행, 전부 읽었나). 없으면 ([], False)."""
    from pdfparse import open_pdf, _clean
    out, complete = [], True
    typ = area = who = prev_name = ""                # 쪽이 바뀌어도 이어 쓴다(한 단지·유형이 두 쪽에 걸칠 수 있음, 검수 1/2)
    last = None
    try:
        with open_pdf(data) as pdf:
            ratio = {}
            for page in pdf.pages[:pages]:
                raw = page.extract_text() or ""
                ratio.update({k: v + "%" for k, v in SAFE_RATIO.findall(raw)})
                txt = _sp(raw)
                if not ("임대보증금(천원)" in txt and "평면" in txt and "월임대료" in txt):
                    continue
                words = page.extract_words()
                for tb in page.find_tables():
                    t = tb.extract()
                    if len(t) < 4 or len(t[0]) < 10:
                        continue
                    head = [_sp(" ".join(_clean(r[k]) for r in t[:3] if k < len(r))) for k in range(len(t[0]))]
                    c_name, c_type, c_area = _hcol(head, r"단지명"), _hcol(head, r"공급유형"), _hcol(head, r"평면유형")
                    c_who, c_cls, c_dep = _hcol(head, r"신청자격"), _hcol(head, r"임대료구분"), _hcol(head, r"임대보증금\(천원\)")
                    c_rent = _hcol(head, r"월임대료\(원\)")
                    if None in (c_name, c_type, c_area, c_who, c_cls, c_dep, c_rent):
                        continue
                    if not (re.search(r"계약금", head[c_dep + 1]) and re.search(r"잔금", head[c_dep + 2])):
                        continue
                    xs = sorted({round(c[0], 1) for c in tb.cells} | {round(tb.bbox[2], 1)})
                    if len(xs) != len(t[0]) + 1:
                        continue                    # 칸 경계를 못 맞추면 낱말 위치로 읽을 수 없다
                    nx0, nx1, rx0, rx1 = xs[c_name], xs[c_name + 1], xs[c_rent], xs[c_rent + 1]
                    cuts = sorted({round(e["top"], 1) for e in page.horizontal_edges
                                   if e["x0"] <= nx0 + 3 and e["x1"] >= nx1 - 3 and tb.bbox[1] - 1 <= e["top"] <= tb.bbox[3] + 1})
                    seg = lambda y: sum(1 for c in cuts if c <= y)
                    names = {}
                    for w in words:
                        cx, cy = (w["x0"] + w["x1"]) / 2, (w["top"] + w["bottom"]) / 2
                        if nx0 <= cx <= nx1 and tb.bbox[1] < cy < tb.bbox[3]:
                            names.setdefault(seg(cy), []).append(w)
                    for ri, row in enumerate(tb.rows):
                        if ri < 3 or ri >= len(t):
                            continue
                        r = t[ri]
                        cell = lambda k: _clean(r[k]) if k < len(r) and r[k] is not None else ""
                        dc = row.cells[c_dep] if c_dep < len(row.cells) else None
                        if not dc:
                            continue
                        top, bot = dc[1], dc[3]             # 행 범위는 보증금 칸으로(합쳐진 유형 칸이 행 범위를 넓힌다)
                        if cell(c_type):
                            typ, area, who = cell(c_type), cell(c_area), _sp(cell(c_who))
                        try:
                            tot, down, rest = (int(_sp(cell(k)).replace(",", "")) for k in (c_dep, c_dep + 1, c_dep + 2))
                            rw = [w["text"] for w in words if rx0 <= (w["x0"] + w["x1"]) / 2 <= rx1
                                  and top <= (w["top"] + w["bottom"]) / 2 <= bot]
                            rent = int(_sp("".join(rw)).replace(",", ""))
                        except ValueError:
                            continue
                        # 계약금·잔금은 천원 아래를 버려 계와 1 차이 날 수 있다(서교동 효성해링턴 85,364 = 17,072 + 68,291 + 1).
                        # 잔금 칸 오기(휘경제이스카이시티 B 60,200 = 12,040 + 48,168?)는 계약금이 계의 20% 이면 계를 믿는다
                        if (abs(tot - down - rest) > 1 and abs(tot * 0.2 - down) > 1) or not (1_000 <= tot <= 1_500_000 and 10_000 <= rent <= 3_000_000):
                            continue
                        # 평면유형 칸: '36.49A' → 36.49, '16.25A\n16.25B'(같은 면적 두 평면) → 16.25.
                        # 면적이 아닌 평면 이름('33B'·'18AA'·'14A-1')은 지어내지 않고 비운다(카드에 면적 확인 필요)
                        vals = {float(x) for x in re.findall(r"(?<![\d.])(\d{1,3}\.\d{1,4})", area or "")}
                        ar = f"{vals.pop():.2f}" if len(vals) == 1 else ""
                        ws = sorted(names.get(seg((top + bot) / 2), []), key=lambda w: (round(w["top"]), w["x0"]))
                        lines = {}
                        for w in ws:
                            lines.setdefault(round(w["top"]), []).append(w["text"])
                        nm = " ".join(" ".join(v) for v in lines.values() if not re.match(r"\(?[가-힣]+구\s", " ".join(v)))
                        nm = re.sub(r"\s*\([^)]*구\s[^)]*\)?", "", nm).strip()     # 재공급 표는 주소가 이름 옆 괄호
                        if not nm and lines:                # 이름 자체가 주소인 단지('동대문구 장안동 418-1')
                            nm = re.sub(r"\s*\(.*", "", " ".join(next(iter(lines.values())))).strip()
                        if not lines:                       # 쪽이 바뀌어 단지명이 앞 쪽에만 있음
                            nm = prev_name
                        if not nm or not typ:
                            complete = False                # 이어 쓸 값이 없는 행 — 지어내지 않고 '일부 못 읽음'으로
                            continue
                        prev_name = nm
                        cls = cell(c_cls)
                        price = {"ratio": ratio.get(cls, cls or "-"), "deposit": round(tot / 10, 2), "rent": round(rent / 10_000, 2)}
                        label = f"{nm[:20]} {typ}".strip()
                        if last and last["label"] == label and last["area"] == ar and last["kind"] == who:
                            last["prices"].append(price)
                        else:
                            last = {"kind": who, "label": label, "area": ar, "prices": [price]}
                            out.append(last)
    except Exception:
        return [], False
    return out, complete


def _man(v: float) -> str:
    return f"{int(v):,}" if float(v).is_integer() else f"{v:,.1f}"


RULE = re.compile(r"시중\s*전세\s*가격?\s*의\s*(\d{1,2})\s*%\s*\(\s*(\d)\s*순위\s*(\d{1,2})\s*%\s*\)\s*내에서")


def rent_rule_rows_from_text(text: str) -> list[dict]:
    """집마다 금액이 달라 표가 없는 매입임대(GH 청년 매입임대 65397): '시중전세가격의 30%(3순위 50%) 내에서 임대보증금과 월 임대료로 나누어 책정'
    → 기준 한 행(금액은 '주택별 상이'). 이 문장이 없으면 [] — 금액을 지어내지 않는다."""
    m = RULE.search(re.sub(r"[ \t]+", " ", text or ""))
    if not m:
        return []
    return [{"kind": "", "label": "매입임대", "area": "주택별 상이",
             "prices": [{"ratio": f"시세 {m.group(1)}%({m.group(2)}순위 {m.group(3)}%) 이내", "deposit": "주택별 상이", "rent": "주택별 상이"}]}]


# LH 매입임대 예비입주자 공고(마이홈 21637 등): 집별 면적·금액은 공고문이 아닌 별도 첨부 '주택내역'에만 있고
# (마이홈 페이지에는 그 첨부가 없음, 2026-12-14 확인) 공고문에는 '시중 시세 40∼50% 수준의 임대료' 기준만 있다.
LH_RULE = re.compile(r"시중\s*시세\s*의?\s*(\d{1,2})\s*%?(?:\s*[∼~～\-]\s*(\d{1,2})\s*%)?\s*수준")
LH_RANKS = re.compile(r"(\d순위)\s+([\d·,]+순위)\s*\n\s*시중\s*시세\s*의?\s*(\d{1,2})\s*%\s+시중\s*시세\s*의?\s*(\d{1,2})\s*%"
                      r"[\s임대조건]*\(\s*임대보증금\s*([\d,]+)\s*만\s*원\s*\)\s*\(\s*임대보증금\s*([\d,]+)\s*만\s*원\s*\)")
LH_DEP = re.compile(r"[^\n(]{0,15}임대보증금\s*\(\s*([\d,]+)\s*만\s*원\s*\)")
HOUSE_LIST = re.compile(r"면적[^\n]{0,30}세부\s*내역은?\s*첨부\s*[“\"'‘]?\s*주택\s*내역")


def lh_rule_rows_from_text(text: str) -> tuple[list[dict], str]:
    """LH 매입임대 공고 → (기준 한 행(금액·면적은 '주택별 상이'), 면적 안내 한 줄).
    '세부내역은 첨부 주택내역 참조'와 '시중 시세 N% 수준' 두 문장이 모두 있을 때만 — 없으면 ([], '')(지어내지 않는다)."""
    t = re.sub(r"[ \t]+", " ", text or "")
    m, h = LH_RULE.search(t), HOUSE_LIST.search(t)
    if not (m and h):
        return [], ""
    rule = "주택별 상이(공고문 첨부 '주택내역'에서 확인)"
    # 순위별 표(21637): '1순위 2·3순위 / 시중 시세의 40% 시중 시세의 50% / (임대보증금 100만원) (임대보증금 200만원)'
    r = LH_RANKS.search(t)
    if r:
        return ([{"kind": "", "label": f"매입임대 {r.group(i)}", "area": "주택별 상이",
                  "prices": [{"ratio": f"시세 {r.group(i + 2)}%", "deposit": float(r.group(i + 4).replace(",", "")),
                              "rent": "주택별 상이"}]} for i in (1, 2)], rule)
    ratio = f"시세 {m.group(1)}~{m.group(2)}% 수준" if m.group(2) else f"시세 {m.group(1)}% 수준"
    d = next((x for x in (LH_DEP.match(t, y.end()) for y in LH_RULE.finditer(t)) if x), None)   # '…40%수준의 임대료 및 임대보증금(60만원)'(21636)
    dep = float(d.group(1).replace(",", "")) if d else "주택별 상이"
    return ([{"kind": "", "label": "매입임대", "area": "주택별 상이",
              "prices": [{"ratio": ratio, "deposit": dep, "rent": "주택별 상이"}]}], rule)


def _man_rows(lines: list[str]) -> list[dict]:
    """'단위 : 만 원' 표가 칸마다 줄로 풀린 경우(청년안심주택 6806): '9,700 53' 처럼 숫자 2개만 있는 줄 = 보증금·월세.
    전용면적·타입은 위로 6줄 안의 '36.12㎡'·'(40A)'."""
    out, seen = [], set()
    for i, ln in enumerate(lines):
        m = re.fullmatch(r"\s*(\d{1,3}(?:,\d{3})|\d{3,6})\s+(\d{1,3}(?:\.\d+)?)\s*", ln)
        lab = None
        if not m:
            # 화곡역 포르투나블루(soco 6955): '청년 일반 (일반B타입) 1 9,830 38.5' — 공급유형·타입 글자 + 호수 + 보증금 + 임대료 한 줄.
            # 전세형 특별공급은 임대료가 0 으로 적혀 있다(공고문 그대로 0). 글자 칸에는 숫자가 없을 때만(다른 표 줄 오인 방지).
            m = re.fullmatch(r"\s*([^\d\n]*[가-힣][^\d\n]*?)\s+\d{1,3}\s+(\d{1,3}(?:,\d{3})|\d{3,6})\s+(\d{1,3}(?:\.\d+)?)\s*", ln)
            if not m:
                continue
            lab = re.sub(r"\s*\(\s*", "(", re.sub(r"\s+", " ", m.group(1).strip()))
            dep, rent = float(m.group(2).replace(",", "")), float(m.group(3))
            if not (100 <= dep <= 100_000 and 0 <= rent <= 500 and rent < dep):
                continue
        else:
            dep, rent = float(m.group(1).replace(",", "")), float(m.group(2))
            if not (100 <= dep <= 100_000 and 1 <= rent <= 500 and rent < dep):
                continue
        near = "\n".join(lines[max(0, i - 6):i])
        area = re.findall(r"(\d{2,3}\.\d{1,2})\s*(?:㎡|m2|m²)", near)
        label = re.findall(r"\(([0-9]{2,3}[A-Z]{0,2})\)", near)
        if lab is not None:
            label = [lab]
        row = {"kind": "", "label": label[-1] if label else "", "area": area[-1] if area else "",
               "prices": [{"ratio": "-", "deposit": dep, "rent": rent}]}
        key = (row["label"], row["area"], dep, rent)
        if lab is not None and key in seen:       # 같은 타입·금액의 호실(305·507·805호)은 한 행
            continue
        seen.add(key)
        out.append(row)
    return out


AREA_RULE = re.compile(r"((?:\d+인?\s*[～~\-]\s*)?\d+인\s*(?:이상\s*)?가구(?:\s*이상)?)\s*(?:\(\d형\))?\s*[:：]\s*전용면적\s*"
                       r"([0-9.]+㎡\s*(?:이하|초과|미만)?(?:\s*[～~\-]?\s*[0-9.]+㎡\s*(?:이하|초과|미만)?)?)")


SUPPORT = re.compile(r"보증금\s*([0-9,억천백만\s]+원)\s*(초과|이하)인?\s*주택\s*[:：]\s*보증금의\s*(\d{1,3})\s*%\s*,?\s*"
                     r"최대\s*([0-9,억천백만\s]+원)")


def support_rows_from_text(text: str) -> tuple[list[dict], str, bool]:
    """보증금지원형 장기안심주택(SH 313843): 실주택 없이 세입자가 고른 집의 보증금 일부를 지원 → 금액 표가 원래 없다.
    '보증금 1억5천만원 초과인 주택 : 보증금의 40%, 최대 7천만원 무이자 지원' 줄을 지원 기준 행으로 만든다.
    면적은 '전용85㎡ 이하'(예외 가구가 있으면 면적 칸에 '(예외)', 기준 줄에 예외 문장).
    돌려주는 값: (행, 면적 기준 한 줄, 다 읽었나). 보증금지원 공고가 아니면 ([], '', True)."""
    t = text or ""
    if not re.search(r"실주택을\s*공급하지\s*않|보증금지원형", t):
        return [], "", True
    am = re.search(r"전용\s*(\d{2,3}(?:\.\d+)?)\s*㎡\s*이하", t)
    area = f"{am.group(1)}㎡ 이하" if am else ""
    rule = f"가구원수 무관 {area}" if area else ""
    if am and re.search(r"전용\s*" + re.escape(am.group(1)) + r"\s*㎡\s*초과\s*가능", t):
        # 원문 4쪽: '① 5인 이상 가구 또는 ② 한부모 미성년 3자녀 이상 가구는 전용85㎡ 초과가능'(검수 1/2)
        ex = re.search(r"(\d인\s*이상\s*가구[^\n]*?가구)는", t)
        who = re.sub(r"[①②③④⑤]\s*", "", ex.group(1)) if ex else "일부 가구"
        area += "(예외)"
        rule += f" · {' '.join(who.split())}는 {am.group(1)}㎡ 초과 가능"
    out = []
    for m in SUPPORT.finditer(t):
        amt, cond, pct, top = (" ".join(g.split()).replace(" ", "") for g in m.groups())
        row = {"kind": "", "label": f"보증금 {amt} {cond}", "area": area,
               "prices": [{"ratio": "지원", "deposit": f"{pct}% 지원(최대 {top})", "rent": "주택별 상이"}]}
        if row not in out:
            out.append(row)
    # '…인 주택 : 보증금의 N%' 기준 줄(같은 줄 반복은 하나로)이 행보다 많으면 일부를 못 읽은 것
    want = len({" ".join(x.split()) for x in re.findall(r"[^\n]*(?:초과|이하)인?\s*주택\s*[:：]\s*보증금의\s*\d{1,3}\s*%[^\n]*", t)})
    return out[:4], (rule if out else ""), len(out) >= want


def area_rules_from_text(text: str) -> list[tuple[str, str]]:
    """매입임대 공고의 '1인 가구(1형) : 전용면적 40㎡ 이하' 같은 줄 → [('1인 가구', '40㎡ 이하'), …](최대 4개)."""
    out = []
    for m in AREA_RULE.finditer(text or ""):
        x = (" ".join(m.group(1).split()), " ".join(m.group(2).split()))
        if x not in out:
            out.append(x)
    return out[:4]


def area_rule_from_text(text: str) -> str:
    """area_rules_from_text 를 한 줄로: '1인 가구 40㎡ 이하 · …'. 없으면 ''."""
    return " · ".join(f"{a} {b}" for a, b in area_rules_from_text(text))



def lh_jeonse_rows_from_text(text: str) -> tuple[list[dict], str]:
    """LH 기존주택 전세임대(마이홈 19834 다자녀 전세임대, 2026-12-28): 집이 정해지지 않고 입주자가 고른 전셋집을
    LH 가 빌려 주는 방식이라 금액 표가 원래 없다. '전세금 지원한도액' 표의 수도권(서울) 값 + 기본임대조건
    ('임대보증금 : … 전세보증금의 2%', '월 임대료 … 연 1.2~2.2% 이자') + '국민주택 규모(전용면적 85㎡) 이하'를 한 행으로.
    돌려주는 값: (행, 면적 기준 한 줄). 전세임대 공고가 아니거나 한도·보증금 비율을 못 찾으면 ([], '')."""
    t = text or ""
    head = re.search(r"전세금\s*지원\s*한도액", t)
    if not head:
        return [], ""
    lim = re.compile(r"기본\s+(\d억[\d천백십]*(?:만)?원?)").search(t, head.start())   # 한도 표 '기본 1억5천5백만원 …' 첫 값 = 수도권
    dep = re.search(r"임대보증금\s*[:：][^\n]*?전세보증금의\s*(\d{1,2}(?:\.\d)?)\s*%", t)
    if not (lim and dep and re.search(r"수도권", t[head.start():lim.start()])):
        return [], ""
    rate = re.search(r"연\s*(\d(?:\.\d)?\s*[~～∼]\s*\d(?:\.\d)?)\s*%\s*이자", t)
    am = re.search(r"전용면적\s*(\d{2,3})\s*㎡\s*\)?\s*이하", t)
    area = f"{am.group(1)}㎡ 이하" if am else ""
    rule = ""
    if am:
        rule = f"가구원수 무관 {area}"
        if re.search(r"전용면적\s*" + am.group(1) + r"\s*㎡\s*초과\s*주택\s*지원\s*가능", t):
            rule += f" · 미성년 자녀 3명 이상 또는 5인 이상 가구는 {am.group(1)}㎡ 초과 가능"
            area += "(예외)"
    row = {"kind": "", "label": f"수도권 지원한도 {lim.group(1)}", "area": area,
           "prices": [{"ratio": "지원", "deposit": f"전세금의 {dep.group(1)}%",
                       "rent": f"지원금 이자 연 {re.sub(r'\s|[～∼]', lambda x: '~' if x.group().strip() else '', rate.group(1))}%" if rate else "주택별 상이"}]}
    return [row], rule


TABLE_PAGE = re.compile(r"모집\s*세대|공급\s*세대|공급\s*내역|임대\s*조건|모집\s*호")


def image_rent_rows_from_pdf(data: bytes, pages: int = 20, max_pages: int = 3) -> list[dict]:
    """임대표가 글자가 아니라 그림으로 박힌 PDF(SH 315392 창동 — 글자는 3,844자라 쪽 OCR 도 안 탐, 2026-12-28).
    표 제목(모집세대·공급세대·임대조건 등)이 있고 쪽 폭 60% 넘는 그림이 있는 쪽만(최대 3쪽) 그림으로 바꿔
    엘리스와 같은 표 칸 OCR 로 읽는다. 금액이 하나라도 말이 안 되면(plausible) 버린다 — 지어내지 않는다."""
    import elyes_ocr as OCR
    if not OCR.available():
        return []
    from pdfparse import open_pdf
    import pypdfium2 as pdfium
    fields = [("type", r"주택유형|타입|^타|입$")] + [f for f in OCR.RENT_FIELDS if f[0] != "type"]
    doc = None
    try:                                        # 깨진·암호 PDF 등 어떤 오류든 이 단계만 건너뛴다(마감·자격 채우기는 계속)
        cand = []
        with open_pdf(data) as pdf:
            for i, p in enumerate(pdf.pages[:pages]):
                if TABLE_PAGE.search(p.extract_text() or "") and any(im["width"] >= 0.6 * p.width for im in p.images):
                    cand.append(i)
        if not cand:
            return []
        doc = pdfium.PdfDocument(data)
        for i in cand[:max_pages]:
            buf = io.BytesIO()
            doc[i].render(scale=2).to_pil().save(buf, "PNG")
            rows = OCR.read_images([buf.getvalue()], rent_fields=fields)["rows"]
            if rows and all(OCR.plausible(x) for x in rows):
                return [{"kind": x.get("kind") or "", "label": x.get("type") or "", "area": x.get("area") or "",
                         "prices": [{"ratio": "-", "deposit": round(x["deposit"] / 10_000, 2),
                                     "rent": round(x["rent"] / 10_000, 2)}]} for x in rows]
    except Exception:
        return []
    finally:
        if doc is not None:
            doc.close()
    return []


HOUSE_TYPE = re.compile(r"(\d)\s*형\s*\(\s*전용\s*면적\s*(\d{2,3})\s*㎡\s*(이하|초과|미만)\s*\)")


def _owner_rows(m: dict, res: dict, ts: list, how: list) -> None:
    """마이홈 집주인 임대주택(21714·21715): API 행은 금액 없는 자리표시(다가구주택, 보증금·월세 None)이고
    공고문에 가구원수 기준·시세 비율 문장이 없다. ① 공고문 PDF 임대조건 표(호마다 전용·보증금·월임대료)가 있으면 그 표,
    ② 표 없이 '세부 임대조건은 첨부 주택내역 참조'면(마이홈에는 그 첨부가 없음) 주택유형별 면적 기준 행('주택별 상이')."""
    from pdfparse import parse_pdf_bytes
    kind = next((t.get("kind") for t in ts if t.get("kind")), "")
    for f in res["files"]:
        if f.get("kind") == "pdf" and f.get("data"):
            try:
                rows, why = parse_pdf_bytes(f["data"])
            except Exception:
                rows, why = [], "오류"
            if rows and all(isinstance(p.get("deposit"), (int, float)) for r in rows for p in r.get("prices") or []):
                m["types"], m["types_complete"] = rows, not why
                how.append("임대조건: PDF 표(마이홈 API 금액 없음)")
                return
    text = res.get("text") or ""
    if not re.search(r"주택\s*내역", text):
        return
    seen, rows = set(), []
    for typ, area, op in HOUSE_TYPE.findall(text):
        if typ in seen:
            continue
        seen.add(typ)
        rows.append({"kind": kind, "label": f"{typ}형", "area": f"{area}㎡ {op}",
                     "prices": [{"ratio": "기준", "deposit": "주택별 상이", "rent": "주택별 상이"}]})
    if rows:
        m["types"], m["types_complete"] = rows, True
        m["area_rule"] = " · ".join(f"{r['label']} {r['area']}" for r in rows)
        how.append("임대조건: 주택유형별 면적 기준(집별 금액은 첨부 주택내역)")


def fill(n: dict, res: dict) -> dict:
    """읽은 결과로 빈 칸만 채운 사본. 이미 값이 있는 칸(출처가 준 값)은 건드리지 않는다."""
    import eligibility as ELIG
    from pdfparse import parse_pdf_bytes
    m = dict(n)
    how = []
    if res.get("myhome_types"):                     # 마이홈: API(단지별, 면적 없음)보다 페이지 공급 목록(타입별 면적)이 자세함
        m["types"], m["types_complete"] = res["myhome_types"], True
        how.append("임대조건: 마이홈 페이지 공급 목록")
    if res.get("site_types") and not m.get("types"):
        m["types"], m["types_complete"] = res["site_types"], True
        how.append("임대조건: 청약홈 상세 화면 공급금액 표")
    if not m.get("types"):
        for f in res["files"]:
            if f["kind"] == "pdf" and f["data"]:
                try:
                    rows, why = parse_pdf_bytes(f["data"])
                except Exception as e:
                    rows, why = [], type(e).__name__
                if rows:
                    m["types"], m["types_complete"] = rows, not why
                    how.append("임대조건: PDF 표")
                    break
        if not m.get("types"):
            rows = rent_rows_from_text(res["text"])
            if rows and rows == _jeonse_rows((res["text"] or "").split("\n")):
                rows = jeonse_rows_from_files(res["files"]) or rows    # 장기전세 공급표는 20쪽을 넘기도 함(제52차 15~21쪽)
            if rows:
                m["types"], m["types_complete"] = rows, True
                how.append("임대조건: 공고문 글자 줄")
        if not m.get("types") and BUY_HEAD.search(res["text"] or ""):
            rows, whole = buy_list_rows_from_files(res["files"])   # SH 청년 매입임대 주택목록(호마다 금액) — 면적 10㎡ 단위로 묶음
            if rows:
                m["types"], m["types_complete"] = rows, whole
                how.append("임대조건: 주택목록(면적대별 최저~최고)")
        if not m.get("types") and re.search(r"임대보증금\s*\(\s*천\s*원\s*\)", res["text"] or ""):
            for f in res["files"]:                  # SH 행복주택 공급표(보증금 천원·머리글 3줄) — PDF 표 칸으로 읽는다
                if f.get("kind") == "pdf" and f.get("data"):
                    rows = happy_rows_from_pdf(f["data"])
                    if rows:
                        m["types"], m["types_complete"] = rows, True
                        how.append("임대조건: PDF 공급표(천원)")
                        break
        if not m.get("types") and re.search(r"임대료\s*구분", res["text"] or ""):
            for f in res["files"]:                  # SH 청년안심주택(공공임대) 공급표(단지명·월임대료 칸에 선 없음) — 낱말 위치로 읽는다
                if f.get("kind") == "pdf" and f.get("data"):
                    rows, whole = safe_rows_from_pdf(f["data"])
                    if rows:
                        m["types"], m["types_complete"] = rows, whole
                        how.append("임대조건: PDF 공급표(청년안심주택)")
                        break
        if not m.get("types"):
            rows = rent_rule_rows_from_text(res["text"])
            if rows:
                m["types"], m["types_complete"] = rows, True
                how.append("임대조건: 시세 비율 기준(집마다 금액이 달라 표 없음)")
        if not m.get("types"):
            rows, rule, whole = support_rows_from_text(res["text"])
            if rows:
                m["types"], m["types_complete"] = rows, whole
                if rule:
                    m["area_rule"] = rule
                how.append("임대조건: 보증금 지원 기준(실주택 없음)")
        if not m.get("types"):                      # 마지막 수단: PDF 속 그림 표(창동 315392)
            for f in res["files"]:
                if f.get("kind") == "pdf" and f.get("data"):
                    rows = image_rent_rows_from_pdf(f["data"])
                    if rows:
                        m["types"], m["types_complete"] = rows, True
                        how.append("임대조건: PDF 속 그림 표 OCR")
                        break
    if m.get("source") == "myhome" and not any((t.get("area") or "") for t in m.get("types") or []):
        rules = area_rules_from_text(res["text"])
        if rules:
            m["area_rule"] = area_rule_from_text(res["text"])
            how.append("면적: 공고문 가구원수별 기준")
            ts = m.get("types") or []
            if all(p.get("deposit") is None and p.get("rent") is None for t in ts for p in t.get("prices") or []):
                # 매입임대(예비입주자): 집이 정해지지 않아 금액은 주택별로 다르다 → 표를 가구원수별 면적 기준 행으로
                kind = next((t.get("kind") for t in ts if t.get("kind")), "")
                m["types"] = [{"kind": kind, "label": who, "area": area,
                               "prices": [{"ratio": "기준", "deposit": "주택별 상이", "rent": "주택별 상이"}]}
                              for who, area in rules]
                m["types_complete"] = True
        else:
            ts = m.get("types") or []
            rows, rule = lh_rule_rows_from_text(res["text"])
            if rows and all(p.get("deposit") is None and p.get("rent") is None for t in ts for p in t.get("prices") or []):
                # LH 매입임대(예비입주자): 집별 면적·금액은 별도 첨부 '주택내역'에만 있음 → 시세 비율 기준 한 행 + 면적 안내
                kind = next((t.get("kind") for t in ts if t.get("kind")), "")
                m["types"] = [{**r, "kind": kind} for r in rows]
                m["types_complete"] = True
                m["area_rule"] = rule
                how.append("임대조건: 공고문 시세 비율 기준(집별 금액·면적은 첨부 주택내역)")
            elif all(p.get("deposit") is None and p.get("rent") is None for t in ts for p in t.get("prices") or []):
                rows, rule = lh_jeonse_rows_from_text(res["text"])
                if rows:                            # LH 전세임대: 집이 정해지지 않아 금액 표 없음 → 지원 기준 한 행
                    kind = next((t.get("kind") for t in ts if t.get("kind")), "")
                    m["types"] = [{**r, "kind": kind} for r in rows]
                    m["types_complete"] = True
                    if rule:
                        m["area_rule"] = rule
                    how.append("임대조건: 전세임대 지원 기준(집이 정해지지 않아 금액 표 없음)")
                else:
                    _owner_rows(m, res, ts, how)
    if not m.get("elig"):
        try:
            m["elig"] = ELIG.summarize(res["text"]) if res["text"] else []
        except Exception:
            m["elig"] = []
    if not m.get("deadline") or m.get("deadline") == "공고문 확인":
        d = deadline_from_text(res["text"])
        if not d:                                   # 글자 줄로 못 고르면 PDF 표의 '신청기간' 칸(세로로 쪼개진 일정 표)
            for f in res["files"]:
                if f.get("kind") == "pdf" and f.get("data"):
                    d = deadline_from_pdf_tables(f["data"]) or deadline_from_pdf_columns(f["data"])
                    if d:
                        break
        if d:
            m["deadline"] = d
            how.append("마감: 공고문 일정")
    if not m.get("apply_start"):
        st = apply_start_from_text(res["text"])
        if st:
            m["apply_start"] = st
    m["_read_how"] = how
    return m
