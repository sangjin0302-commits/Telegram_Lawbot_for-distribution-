import html
import os
import re
import difflib
from datetime import date
from urllib.parse import urljoin, urlparse, parse_qs

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

load_dotenv()
print(f"DEBUG_NOTION ENV raw={os.getenv('DEBUG_NOTION')!r}")
print(f"DEBUG_NOTION parsed={os.getenv('DEBUG_NOTION') == '1'}")

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
NOTION_TOKEN = os.getenv("NOTION_TOKEN")
NOTION_DATABASE_ID = os.getenv("NOTION_DATABASE_ID")
PRECEDENT_NOTION_DATABASE_ID = os.getenv("PRECEDENT_NOTION_DATABASE_ID")
LAW_OC = os.getenv("LAW_OC")
INTERPRET_NOTION_DATABASE_ID = os.getenv("INTERPRET_NOTION_DATABASE_ID")

recent_interpret_searches = {}
INTERPRET_TARGET_CANDIDATES = ["expc", "admrul"]

DRF_BASE_URL = "http://www.law.go.kr/DRF"
LAW_SITE_BASE_URL = "https://www.law.go.kr"
NOTION_VERSION = "2022-06-28"
DEBUG_NOTION = os.getenv("DEBUG_NOTION") == "1"

# 사용자별 최근 검색 결과 저장
recent_results = {}
# 사용자별 최근 판례 검색 결과 캐시 저장
recent_precedent_results = {}


class LawApiError(RuntimeError):
    pass


class NotionConfigError(RuntimeError):
    pass


def ensure_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def normalize_law_name(name: str) -> str:
    return re.sub(r"\s+", "", (name or "")).strip()


def to_absolute_url(url: str) -> str:
    if not url:
        return ""
    return urljoin(LAW_SITE_BASE_URL, url)


def today_iso() -> str:
    return date.today().isoformat()


def parse_law_query(text: str) -> tuple[str, str | None]:
    raw = (text or "").strip()
    if not raw:
        raise ValueError("사용법: /law 민법 제750조")

    normalized = re.sub(r"\s+", " ", raw)
    match = re.match(r"^(?P<law>.+?)\s+(?P<article>제\s*\d+조(?:의\s*\d+)?)$", normalized)
    if match:
        law_name = match.group("law").strip()
        article = re.sub(r"\s+", "", match.group("article"))
        return law_name, article

    return normalized, None


def normalize_date_for_notion(raw: str | None) -> str | None:
    if not raw:
        return None

    value = str(raw).strip()
    if re.fullmatch(r"\d{8}", value):
        return f"{value[0:4]}-{value[4:6]}-{value[6:8]}"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return value
    return None


def build_notion_date_property(raw: str | None) -> dict | None:
    normalized = normalize_date_for_notion(raw)
    if not normalized:
        return None
    return {"date": {"start": normalized}}


def log_notion_response(action: str, response: requests.Response) -> None:
    if not DEBUG_NOTION:
        return

    print(f"DEBUG notion {action} status={response.status_code}")
    if response.status_code >= 400:
        print(f"DEBUG notion {action} error={response.text[:300]}")


def drf_get_json(path: str, params: dict) -> dict:
    resp = requests.get(f"{DRF_BASE_URL}/{path}", params=params, timeout=20)
    resp.raise_for_status()
    data = resp.json()

    if isinstance(data, dict) and data.get("result") == "사용자 정보 검증에 실패하였습니다.":
        raise LawApiError("법제처 API 사용자 검증 실패: 등록된 IP/도메인을 확인하세요.")

    return data


def drf_get_text(path: str, params: dict) -> str:
    resp = requests.get(f"{DRF_BASE_URL}/{path}", params=params, timeout=20)
    resp.raise_for_status()
    text = resp.text

    if "사용자 정보 검증에 실패하였습니다." in text:
        raise LawApiError("법제처 API 사용자 검증 실패: 등록된 IP/도메인을 확인하세요.")

    return text


def search_law_real(law_name: str, display: int = 20) -> dict:
    params = {
        "OC": LAW_OC,
        "target": "law",
        "type": "JSON",
        "query": law_name,
        "display": display,
    }
    data = drf_get_json("lawSearch.do", params)
    payload = data.get("LawSearch", {})

    if payload.get("resultCode") != "00":
        raise LawApiError(payload.get("resultMsg") or "lawSearch 실패")

    all_laws = ensure_list(payload.get("law"))
    normalized_query = normalize_law_name(law_name)

    exact_matches = [
        law
        for law in all_laws
        if normalize_law_name(law.get("법령명한글", "")) == normalized_query
    ]

    return {
        "exact_matches": exact_matches,
        "laws": exact_matches if exact_matches else all_laws,
        "all_laws": all_laws,
        "total_cnt": int(payload.get("totalCnt", "0") or 0),
    }


def choose_best_law(laws: list, query_name: str) -> dict | None:
    normalized_query = normalize_law_name(query_name)

    for law in laws:
        if normalize_law_name(law.get("법령명한글", "")) == normalized_query:
            return law

    if len(laws) == 1:
        return laws[0]

    return None


def article_to_jo(article_text: str) -> str:
    raw = re.sub(r"\s+", "", article_text or "")
    match = re.search(r"제?(\d+)조(?:의(\d+))?$", raw)

    if not match:
        raise ValueError("조문 형식이 올바르지 않습니다. 예: 제750조 / 제10조의2")

    article_no = int(match.group(1))
    branch_no = int(match.group(2) or 0)
    return f"{article_no:04d}{branch_no:02d}"


def clean_mobile_html_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")

    for tag in soup(["script", "style"]):
        tag.decompose()

    text = soup.get_text("\n", strip=True)
    lines = [line.strip() for line in text.splitlines() if line.strip()]

    noisy_lines = {
        "국가법령정보센터",
        "화면내검색",
        "조문체계도버튼",
        "생활법령버튼",
        "조문체계도",
        "생활법령",
        "팝업닫기",
        "법령조문",
        "조문보기",
    }

    cleaned = []
    for line in lines:
        if line in noisy_lines:
            continue
        if re.fullmatch(r"[가-힣A-Za-z0-9_\- ]*버튼", line):
            continue
        if not cleaned or cleaned[-1] != line:
            cleaned.append(line)

    return "\n".join(cleaned)


def normalize_text_for_compare(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def shrink_text(text: str, limit: int = 220) -> str:
    value = normalize_text_for_compare(text)
    if len(value) <= limit:
        return value
    return value[:limit] + "..."


def extract_article_block_from_text(text: str, article_label: str | None) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return ""

    if not article_label:
        return "\n".join(lines)

    normalized_label = re.sub(r"\s+", "", article_label)
    start_idx = None
    for idx, line in enumerate(lines):
        compact = re.sub(r"\s+", "", line)
        if compact.startswith(normalized_label):
            start_idx = idx
            break

    if start_idx is None:
        return "\n".join(lines)

    block = []
    article_heading_pattern = re.compile(r"^제\s*\d+\s*조(?:의\s*\d+)?")
    for idx in range(start_idx, len(lines)):
        line = lines[idx]
        if idx > start_idx and article_heading_pattern.match(line):
            break
        block.append(line)

    return "\n".join(block).strip()


def extract_article_lines_from_json(data: dict) -> list[str]:
    lines = []

    for item in iter_dicts(data):
        for key in ("조문제목", "조제목", "조문내용", "조내용", "항내용", "호내용", "목내용"):
            value = item.get(key)
            if value:
                lines.append(str(value).strip())

    cleaned = []
    for line in lines:
        line = normalize_text_for_compare(line)
        if line and (not cleaned or cleaned[-1] != line):
            cleaned.append(line)

    return cleaned


def fetch_article_text_bundle(target: str, *, mst: str, jo: str, efyd: str | None = None, article_label: str | None = None) -> dict:
    params = {
        "OC": LAW_OC,
        "target": target,
        "type": "JSON",
        "MST": mst,
        "JO": jo,
    }
    if efyd:
        params["efYd"] = efyd

    try:
        data = drf_get_json("lawService.do", params)
        json_lines = extract_article_lines_from_json(data)
        json_text = extract_article_block_from_text("\n".join(json_lines), article_label)
        if json_text:
            return {"text": json_text, "source": f"{target}:JSON", "raw_length": len(json_text)}
    except Exception as exc:
        print(f"DEBUG {target} JSON failed: {exc}")

    html_params = {
        "OC": LAW_OC,
        "target": "eflaw" if target.startswith("eflaw") else "law",
        "type": "HTML",
        "MST": mst,
        "JO": jo,
    }
    if efyd:
        html_params["efYd"] = efyd
    else:
        html_params["mobileYn"] = "Y"

    try:
        html = drf_get_text("lawService.do", html_params)
        text = extract_article_block_from_text(clean_mobile_html_text(html), article_label)
        if text:
            return {"text": text, "source": f"{html_params['target']}:HTML", "raw_length": len(text)}
    except Exception as exc:
        print(f"DEBUG {target} HTML fallback failed: {exc}")

    return {"text": "", "source": f"{target}:empty", "raw_length": 0}


def get_law_article_text(mst: str, jo: str, article_label: str | None = None) -> str:
    bundle = fetch_article_text_bundle("lawjosub", mst=mst, jo=jo, article_label=article_label)
    if not bundle["text"]:
        raise LawApiError("조문 본문을 가져왔지만 텍스트 추출에 실패했습니다.")
    return bundle["text"]


def build_last_result(law: dict, article_label: str | None, article_text: str) -> dict:
    mst = law.get("법령일련번호") or law.get("MST")
    detail_url = to_absolute_url(law.get("법령상세링크", ""))
    basis_date = law.get("시행일자") or law.get("공포일자") or today_iso().replace("-", "")

    return {
        "result_type": "law",
        "source": "law.go.kr",
        "title": law.get("법령명한글") or "",
        "law_name": law.get("법령명한글") or "",
        "law_id": law.get("법령ID") or "",
        "mst": mst or "",
        "article": article_label or "",
        "article_number": article_label or "",
        "article_text": article_text or "",
        "summary": article_text or "",
        "law_type": law.get("법령구분명") or "",
        "ministry": law.get("소관부처명") or "",
        "promulgation_date": law.get("공포일자") or "",
        "effective_date": law.get("시행일자") or "",
        "original_url": detail_url,
        "source_url": detail_url,
        "date": normalize_date_for_notion(basis_date),
        "collected_date": today_iso(),
        "duplicate_key": f"law.go.kr::{law.get('법령ID', '')}::{article_label or ''}",
    }


def format_candidate_list(laws: list, limit: int = 5) -> str:
    lines = []
    for idx, law in enumerate(laws[:limit], start=1):
        lines.append(
            f"{idx}. {law.get('법령명한글')} ({law.get('법령구분명')}, {law.get('소관부처명')})"
        )
    return "\n".join(lines)


def format_law_result(result: dict) -> str:
    body = result.get("article_text") or result.get("summary") or "(본문 없음)"
    if len(body) > 3000:
        body = body[:3000] + "\n\n...(생략)"

    return (
        f"📘 {result['title']} {result['article']}\n"
        f"구분: {result['law_type']} / 소관부처: {result['ministry']}\n"
        f"공포일: {result['promulgation_date']} / 시행일: {result['effective_date']}\n\n"
        f"{body}\n\n"
        f"원문:\n{result['original_url']}"
    )



def iter_dicts(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from iter_dicts(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from iter_dicts(item)


def normalize_yyyymmdd(raw: str | None) -> str:
    if not raw:
        return ""
    digits = re.sub(r"\D", "", str(raw))
    return digits[:8] if len(digits) >= 8 else ""


def get_article_change_history(law_id: str, jo: str, display: int = 20) -> list[dict]:
    params = {
        "OC": LAW_OC,
        "target": "lsJoHstInf",
        "type": "JSON",
        "ID": law_id,
        "JO": jo,
        "display": display,
        "page": 1,
    }
    data = drf_get_json("lawService.do", params)

    seen = {}
    for item in iter_dicts(data):
        effective_date = normalize_yyyymmdd(item.get("시행일자"))
        change_date = normalize_yyyymmdd(item.get("조문변경일"))
        if not effective_date and not change_date:
            continue

        normalized = {
            "law_id": str(item.get("법령ID", "")).strip(),
            "law_name": str(item.get("법령명한글", "")).strip(),
            "mst": str(item.get("법령일련번호", "")).strip(),
            "promulgation_date": normalize_yyyymmdd(item.get("공포일자")),
            "effective_date": effective_date,
            "change_date": change_date,
            "revision_type": str(item.get("제개정구분명", "")).strip(),
            "reason": str(item.get("변경사유", "")).strip(),
            "article_link": to_absolute_url(str(item.get("조문링크", "")).strip()),
        }

        key = (
            normalized["effective_date"],
            normalized["change_date"],
            normalized["promulgation_date"],
            normalized["revision_type"],
            normalized["reason"],
        )
        seen[key] = normalized

    items = list(seen.values())
    items.sort(
        key=lambda x: (
            x.get("effective_date", ""),
            x.get("change_date", ""),
            x.get("promulgation_date", ""),
        ),
        reverse=True,
    )
    return items


def choose_previous_history(history_items: list[dict], current_effective_date: str) -> dict | None:
    current = normalize_yyyymmdd(current_effective_date)
    if not history_items:
        return None

    # 현재 시행일보다 이전인 첫 항목
    for item in history_items:
        eff = item.get("effective_date", "")
        if eff and current and eff < current:
            return item

    # 같은 시행일만 있는 경우, 다음 distinct 항목을 사용
    distinct = []
    seen_eff = set()
    for item in history_items:
        eff = item.get("effective_date") or item.get("change_date")
        if eff and eff not in seen_eff:
            distinct.append(item)
            seen_eff.add(eff)

    if len(distinct) >= 2:
        return distinct[1]

    return None


def get_law_article_text_by_effective_date_bundle(mst: str, jo: str, efyd: str, article_label: str | None = None) -> dict:
    return fetch_article_text_bundle(
        "eflawjosub",
        mst=mst,
        jo=jo,
        efyd=efyd,
        article_label=article_label,
    )


def split_compare_units(text: str) -> list[str]:
    raw_lines = [re.sub(r"\s+", " ", line).strip() for line in (text or "").splitlines()]
    lines = [line for line in raw_lines if line]

    if len(lines) <= 1 and text:
        sentence_lines = [s.strip() for s in re.split(r"(?<=[.!?다])\s+", re.sub(r"\s+", " ", text)) if s.strip()]
        if sentence_lines:
            lines = sentence_lines

    return lines


def build_compare_summary(current_text: str, previous_text: str) -> dict:
    current_lines = split_compare_units(current_text)
    previous_lines = split_compare_units(previous_text)

    added = [line for line in current_lines if line not in previous_lines]
    removed = [line for line in previous_lines if line not in current_lines]

    matcher = difflib.SequenceMatcher(a=previous_lines, b=current_lines)
    changed_blocks = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        prev_block = " / ".join(previous_lines[i1:i2]).strip()
        curr_block = " / ".join(current_lines[j1:j2]).strip()
        if prev_block or curr_block:
            changed_blocks.append({
                "tag": tag,
                "before": prev_block,
                "after": curr_block,
            })

    return {
        "added": added[:3],
        "removed": removed[:3],
        "changed_blocks": changed_blocks[:3],
        "is_identical": current_lines == previous_lines,
    }


def build_compare_diagnostics(current_bundle: dict, previous_bundle: dict, history_items: list[dict], previous_history: dict | None) -> list[str]:
    lines = []
    lines.append(f"현재 본문 추출: {current_bundle.get('source')} / 길이 {current_bundle.get('raw_length', 0)}")
    lines.append(f"이전 본문 추출: {previous_bundle.get('source')} / 길이 {previous_bundle.get('raw_length', 0)}")
    lines.append(f"변경 이력 건수: {len(history_items)}")

    if not previous_history:
        lines.append("직전 이력 선택 실패: 현재 시행일보다 이른 조문 이력을 찾지 못했습니다.")

    if not current_bundle.get('text'):
        lines.append("현재 조문 본문이 비어 있습니다.")
    if previous_history and not previous_bundle.get('text'):
        lines.append("이전 시행본 조문 본문이 비어 있습니다.")

    return lines


def format_compare_result(
    law: dict,
    article_label: str,
    current_bundle: dict,
    previous_bundle: dict,
    previous_history: dict,
    history_items: list[dict],
) -> str:
    current_text = current_bundle.get("text", "")
    previous_text = previous_bundle.get("text", "")
    summary = build_compare_summary(current_text, previous_text)

    lines = [
        f"⚖️ [개정 비교] {law.get('법령명한글')} {article_label}",
        f"현재 시행일: {normalize_date_for_notion(law.get('시행일자'))}",
        f"비교 시행일: {normalize_date_for_notion(previous_history.get('effective_date') or previous_history.get('change_date'))}",
    ]

    if previous_history.get("revision_type"):
        lines.append(f"제개정구분: {previous_history['revision_type']}")
    if previous_history.get("reason"):
        reason = previous_history["reason"]
        if len(reason) > 120:
            reason = reason[:120] + "..."
        lines.append(f"변경사유: {reason}")

    lines.append("")

    diagnostics = build_compare_diagnostics(current_bundle, previous_bundle, history_items, previous_history)
    lines.append("비교 진단:")
    lines.extend(f"- {line}" for line in diagnostics)
    lines.append("")

    if not current_text and not previous_text:
        lines.append("현재 본문과 이전 본문을 모두 추출하지 못했습니다.")
    elif current_text and not previous_text:
        lines.append("이전 시행본 본문을 찾지 못해 실제 문구 비교는 생략했습니다.")
        lines.append("")
        lines.append("현재 본문 미리보기:")
        lines.append(shrink_text(current_text, 500))
    elif previous_text and not current_text:
        lines.append("현재 본문을 찾지 못해 실제 문구 비교는 생략했습니다.")
        lines.append("")
        lines.append("이전 본문 미리보기:")
        lines.append(shrink_text(previous_text, 500))
    elif summary["is_identical"]:
        lines.append("문구 차이를 감지하지 못했습니다. 실제로 동일하거나 추출 결과가 동일할 수 있습니다.")
        lines.append("")
        lines.append("현재 본문 미리보기:")
        lines.append(shrink_text(current_text, 500))
        lines.append("")
        lines.append("이전 본문 미리보기:")
        lines.append(shrink_text(previous_text, 500))
    else:
        if summary["added"]:
            lines.append("추가된 문구:")
            lines.extend(f"+ {line}" for line in summary["added"])
            lines.append("")
        if summary["removed"]:
            lines.append("삭제되거나 이전 버전에만 있던 문구:")
            lines.extend(f"- {line}" for line in summary["removed"])
            lines.append("")
        if summary["changed_blocks"]:
            lines.append("변경 포인트:")
            for block in summary["changed_blocks"]:
                before = block["before"][:140] + ("..." if len(block["before"]) > 140 else "")
                after = block["after"][:140] + ("..." if len(block["after"]) > 140 else "")
                if before:
                    lines.append(f"이전: {before}")
                if after:
                    lines.append(f"현재: {after}")
                lines.append("")

    lines.append(f"현재 원문: {to_absolute_url(law.get('법령상세링크', ''))}")
    if previous_history.get("article_link"):
        lines.append(f"이전 이력 링크: {previous_history['article_link']}")
    return "\n".join(line for line in lines if line is not None).strip()


async def compare(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text("사용법: /compare 민법 제750조")
        return

    try:
        law_name, article_label = parse_law_query(query)
        if not article_label:
            await update.message.reply_text("비교하려면 조문번호가 필요합니다. 예: /compare 민법 제750조")
            return

        search_result = search_law_real(law_name)
        best_law = choose_best_law(search_result["laws"], law_name)

        if not best_law:
            candidates = format_candidate_list(search_result["laws"])
            await update.message.reply_text(
                "정확히 일치하는 법령을 찾지 못했습니다.\n후보를 확인해 주세요:\n\n"
                f"{candidates}"
            )
            return

        jo = article_to_jo(article_label)
        mst = best_law.get("법령일련번호") or best_law.get("MST")
        law_id = best_law.get("법령ID")
        current_effective_date = best_law.get("시행일자") or ""

        current_bundle = fetch_article_text_bundle("lawjosub", mst=mst, jo=jo, article_label=article_label)
        history_items = get_article_change_history(law_id, jo, display=20)
        previous_history = choose_previous_history(history_items, current_effective_date)

        print(f"DEBUG compare current source={current_bundle.get('source')} len={current_bundle.get('raw_length')}")
        print(f"DEBUG compare history_count={len(history_items)} current_effective_date={current_effective_date}")

        if not previous_history:
            await update.message.reply_text(
                "직전 개정 이력을 찾지 못했습니다.\n"
                "해당 조문이 아직 개정 이력 데이터에 없거나 현재 버전만 제공될 수 있습니다."
            )
            return

        previous_date = previous_history.get("effective_date") or previous_history.get("change_date")
        previous_bundle = get_law_article_text_by_effective_date_bundle(mst, jo, previous_date, article_label=article_label)
        print(f"DEBUG compare previous source={previous_bundle.get('source')} len={previous_bundle.get('raw_length')} previous_date={previous_date}")

        message = format_compare_result(
            best_law,
            article_label,
            current_bundle,
            previous_bundle,
            previous_history,
            history_items,
        )

        if len(message) > 3500:
            message = message[:3500] + "\n\n...(생략)"
        await update.message.reply_text(message)

    except ValueError as e:
        await update.message.reply_text(f"입력 오류: {e}")
    except LawApiError as e:
        await update.message.reply_text(f"법령 API 오류: {e}")
    except requests.RequestException as e:
        await update.message.reply_text(f"네트워크 오류: {e}")
    except Exception as e:
        await update.message.reply_text(f"예상치 못한 오류: {e}")


def search_precedents(query: str, *, law_name: str | None = None, display: int = 5, search: int = 2, jo_filter: str | None = None) -> dict:
    params = {
        "OC": LAW_OC,
        "target": "prec",
        "type": "JSON",
        "search": search,
        "query": query,
        "display": display,
        "page": 1,
        "sort": "ddes",
    }
    if jo_filter:
        params["JO"] = law_name or jo_filter

    data = drf_get_json("lawSearch.do", params)
    payload = data.get("PrecSearch") or data.get("precSearch") or data.get("LawSearch") or {}
    if payload.get("resultCode") and payload.get("resultCode") != "00":
        raise LawApiError(payload.get("resultMsg") or "prec search 실패")

    items = ensure_list(payload.get("prec"))
    return {
        "items": items,
        "total_cnt": int(payload.get("totalCnt", "0") or 0),
        "keyword": payload.get("키워드") or query,
        "section": payload.get("section") or ("bdyText" if search == 2 else "EvtNm"),
    }



def build_precedent_search_candidates(law_name: str, article_label: str | None) -> list[dict]:
    candidates = []
    normalized_article = re.sub(r"\s+", "", article_label or "")
    if article_label:
        candidates.append({
            "query": f'{law_name} {normalized_article}',
            "search": 2,
            "jo_filter": None,
            "label": "법령명+조문 본문검색",
        })
        candidates.append({
            "query": normalized_article,
            "search": 2,
            "jo_filter": law_name,
            "label": "조문 본문검색 + 참조법령 필터",
        })
        candidates.append({
            "query": law_name,
            "search": 2,
            "jo_filter": law_name,
            "label": "법령명 본문검색 + 참조법령 필터",
        })
    else:
        candidates.append({
            "query": law_name,
            "search": 2,
            "jo_filter": law_name,
            "label": "법령명 본문검색 + 참조법령 필터",
        })
        candidates.append({
            "query": law_name,
            "search": 1,
            "jo_filter": None,
            "label": "판례명 검색",
        })
    return candidates



def normalize_precedent_date(raw: str | None) -> str:
    return normalize_date_for_notion(raw)



def get_precedent_detail(precedent_id: str) -> dict:
    params = {
        "OC": LAW_OC,
        "target": "prec",
        "type": "JSON",
        "ID": str(precedent_id),
    }
    data = drf_get_json("lawService.do", params)

    for item in iter_dicts(data):
        if item.get("판례일련번호") or item.get("판례정보일련번호"):
            return item

    raise LawApiError("판례 본문 조회 응답에서 상세 데이터를 찾지 못했습니다.")

def clean_precedent_html_text(text: str) -> str:
    raw = html.unescape(str(text or ""))

    # <br>, <br/>, <br /> 를 줄바꿈으로 변환
    raw = re.sub(r"(?i)<br\s*/?>", "\n", raw)

    # 나머지 HTML 태그 제거
    raw = BeautifulSoup(raw, "html.parser").get_text("\n")

    # 줄 단위 정리
    lines = []
    for line in raw.splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            lines.append(line)

    return "\n".join(lines)

def shrink_precedent_detail(detail: dict) -> str:
    summary = clean_precedent_html_text(detail.get("판결요지") or "")
    issue = clean_precedent_html_text(detail.get("판시사항") or "")
    refs = clean_precedent_html_text(detail.get("참조조문") or "")

    lines = []
    if issue:
        lines.append(f"판시사항: {shrink_text(issue, 180)}")
    if summary:
        lines.append(f"판결요지: {shrink_text(summary, 220)}")
    if refs:
        lines.append(f"참조조문: {shrink_text(refs, 120)}")
    return "\n".join(lines)


def build_precedent_preview_entry(item: dict, detail: dict) -> dict:
    precedent_id = str(item.get("판례일련번호") or item.get("판례정보일련번호") or "")
    link = to_absolute_url(item.get("판례상세링크") or detail.get("판례상세링크") or "")

    return {
        "precedent_id": precedent_id,
        "case_name": clean_precedent_html_text(item.get("사건명") or detail.get("사건명") or "(사건명 없음)"),
        "case_number": clean_precedent_html_text(item.get("사건번호") or detail.get("사건번호") or "(사건번호 없음)"),
        "court_name": clean_precedent_html_text(item.get("법원명") or detail.get("법원명") or "(법원명 없음)"),
        "decision_date": normalize_precedent_date(item.get("선고일자") or detail.get("선고일자")),
        "decision_type": clean_precedent_html_text(item.get("판결유형") or detail.get("판결유형") or ""),
        "issue": clean_precedent_html_text(detail.get("판시사항") or ""),
        "summary": clean_precedent_html_text(detail.get("판결요지") or ""),
        "refs": clean_precedent_html_text(detail.get("참조조문") or ""),
        "content": clean_precedent_html_text(detail.get("판례내용") or ""),
        "link": link,
        "detail": detail,
        "item": item,
    }


def build_precedent_last_result(selected: dict, *, law_name: str | None = None, article_label: str | None = None) -> dict:
    precedent_id = selected.get("precedent_id") or ""
    decision_date = normalize_date_for_notion(selected.get("decision_date"))
    issue = selected.get("issue") or ""
    summary = selected.get("summary") or ""
    refs = selected.get("refs") or ""
    content_preview = selected.get("content") or ""

    note_parts = []
    if law_name:
        note_parts.append(f"조회 기준 법령: {law_name}")
    if article_label:
        note_parts.append(f"조회 기준 조문: {article_label}")

    return {
        "result_type": "precedent",
        "source": "law.go.kr",
        "title": selected.get("case_name") or "(사건명 없음)",
        "case_name": selected.get("case_name") or "(사건명 없음)",
        "case_number": selected.get("case_number") or "",
        "court_name": selected.get("court_name") or "",
        "decision_date": decision_date,
        "decision_type": selected.get("decision_type") or "",
        "issue": issue,
        "summary": summary,
        "refs": refs,
        "content": content_preview,
        "original_url": selected.get("link") or "",
        "source_url": selected.get("link") or "",
        "original_id": precedent_id,
        "date": decision_date or today_iso(),
        "collected_date": today_iso(),
        "reference_law": law_name or "",
        "reference_article": article_label or "",
        "note": " / ".join(note_parts),
        "duplicate_key": f"law.go.kr::precedent::{precedent_id}",
    }


def format_precedent_detail_result(selected: dict, index: int, total_count: int, *, law_name: str, article_label: str | None) -> str:
    header = f"⚖️ [판례 상세 {index}/{total_count}] {selected.get('case_name') or '(사건명 없음)'}"
    lines = [header]

    if law_name:
        query_label = law_name + (f" {article_label}" if article_label else "")
        lines.append(f"조회 기준: {query_label}")

    lines.append(f"사건번호: {selected.get('case_number') or '(사건번호 없음)'}")
    lines.append(f"선고일: {selected.get('decision_date') or '(날짜 없음)'} / 법원: {selected.get('court_name') or '(법원명 없음)'}")
    if selected.get("decision_type"):
        lines.append(f"판결유형: {selected['decision_type']}")

    if selected.get("issue"):
        lines.append("")
        lines.append("[판시사항]")
        lines.append(selected["issue"][:1200] + ("..." if len(selected["issue"]) > 1200 else ""))

    if selected.get("summary"):
        lines.append("")
        lines.append("[판결요지]")
        lines.append(selected["summary"][:1400] + ("..." if len(selected["summary"]) > 1400 else ""))

    if selected.get("refs"):
        lines.append("")
        lines.append("[참조조문]")
        lines.append(selected["refs"][:800] + ("..." if len(selected["refs"]) > 800 else ""))

    if selected.get("content"):
        lines.append("")
        lines.append("[판례내용 미리보기]")
        lines.append(selected["content"][:1000] + ("..." if len(selected["content"]) > 1000 else ""))

    if selected.get("link"):
        lines.append("")
        lines.append(f"원문: {selected['link']}")

    return "\n".join(lines).strip()


def format_precedent_result(items: list[dict], detail_map: dict[str, dict], *, law_name: str, article_label: str | None, search_label: str, total_cnt: int) -> str:
    header = f"⚖️ [판례] {law_name}"
    if article_label:
        header += f" {article_label}"

    lines = [header, f"검색전략: {search_label}", f"검색결과: {total_cnt}건 중 상위 {len(items)}건"]

    for idx, item in enumerate(items, start=1):
        precedent_id = str(item.get("판례일련번호") or item.get("판례정보일련번호") or "")
        detail = detail_map.get(precedent_id, {})
        case_name = clean_precedent_html_text(item.get("사건명") or detail.get("사건명") or "(사건명 없음)")
        case_number = clean_precedent_html_text(item.get("사건번호") or detail.get("사건번호") or "(사건번호 없음)")
        court_name = clean_precedent_html_text(item.get("법원명") or detail.get("법원명") or "(법원명 없음)")
        decision_date = normalize_precedent_date(item.get("선고일자") or detail.get("선고일자"))
        decision_type = clean_precedent_html_text(item.get("판결유형") or detail.get("판결유형") or "")
        link = to_absolute_url(item.get("판례상세링크") or "")

        lines.append("")
        lines.append(f"{idx}. {case_name}")
        lines.append(f"- 사건번호: {case_number}")
        lines.append(f"- 선고일: {decision_date} / 법원: {court_name}")
        if decision_type:
            lines.append(f"- 판결유형: {decision_type}")

        detail_text = shrink_precedent_detail(detail)
        if detail_text:
            lines.append(detail_text)
        if link:
            lines.append(f"원문: {link}")

    return "\n".join(lines).strip()


async def precedent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text("사용법: /prec 민법 제750조")
        return

    try:
        law_name, article_label = parse_law_query(query)
        strategy_results = None
        strategy_label = ""

        for candidate in build_precedent_search_candidates(law_name, article_label):
            result = search_precedents(
                candidate["query"],
                law_name=law_name,
                display=5,
                search=candidate["search"],
                jo_filter=candidate.get("jo_filter"),
            )
            if result["items"]:
                strategy_results = result
                strategy_label = candidate["label"]
                break

        if not strategy_results or not strategy_results["items"]:
            await update.message.reply_text(
                "관련 판례를 찾지 못했습니다.\n"
                "다른 조문으로 다시 시도하거나, /prec 민법 처럼 법령명만 넣어서 넓게 검색해 보세요."
            )
            return

        top_items = strategy_results["items"][:3]
        detail_map = {}
        for item in top_items:
            precedent_id = str(item.get("판례일련번호") or item.get("판례정보일련번호") or "")
            if not precedent_id:
                continue
            try:
                detail_map[precedent_id] = get_precedent_detail(precedent_id)
            except Exception as exc:
                print(f"DEBUG precedent detail failed id={precedent_id}: {exc}")

        preview_entries = [build_precedent_preview_entry(item, detail_map.get(str(item.get("판례일련번호") or item.get("판례정보일련번호") or ""), {})) for item in top_items]

        user_id = update.effective_user.id
        recent_precedent_results[user_id] = {
            "law_name": law_name,
            "article_label": article_label,
            "search_label": strategy_label,
            "total_cnt": strategy_results["total_cnt"],
            "items": preview_entries,
        }

        message = format_precedent_result(
            top_items,
            detail_map,
            law_name=law_name,
            article_label=article_label,
            search_label=strategy_label,
            total_cnt=strategy_results["total_cnt"],
        )
        message += "\n\n상세 보기: /precdetail 1 처럼 번호를 입력하세요."

        if len(message) > 3500:
            message = message[:3500] + "\n\n...(생략)"
        await update.message.reply_text(message)

    except ValueError as e:
        await update.message.reply_text(f"입력 오류: {e}")
    except LawApiError as e:
        await update.message.reply_text(f"판례 API 오류: {e}")
    except requests.RequestException as e:
        await update.message.reply_text(f"네트워크 오류: {e}")
    except Exception as e:
        await update.message.reply_text(f"예상치 못한 오류: {e}")



async def precedent_detail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text("사용법: /precdetail 1")
        return

    user_id = update.effective_user.id
    cached = recent_precedent_results.get(user_id)
    if not cached or not cached.get("items"):
        await update.message.reply_text("최근 판례 검색 결과가 없습니다. 먼저 /prec 민법 제750조 를 실행하세요.")
        return

    try:
        index = int(query)
    except ValueError:
        await update.message.reply_text("번호만 입력하세요. 예: /precdetail 1")
        return

    items = cached.get("items", [])
    if index < 1 or index > len(items):
        await update.message.reply_text(f"번호 범위가 잘못되었습니다. 1부터 {len(items)} 사이 숫자를 입력하세요.")
        return

    selected = items[index - 1]
    message = format_precedent_detail_result(
        selected,
        index,
        len(items),
        law_name=cached.get("law_name") or "",
        article_label=cached.get("article_label"),
    )

    user_id = update.effective_user.id
    recent_results[user_id] = build_precedent_last_result(
        selected,
        law_name=cached.get("law_name") or "",
        article_label=cached.get("article_label"),
    )

    if len(message) > 3500:
        message = message[:3500] + "\n\n...(생략)"
    await update.message.reply_text(message)

async def interpret(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text("사용법: /interp 행정사법 제2조")
        return

    try:
        result = search_interpretations(query, display=5)

        if not result["items"]:
            await update.message.reply_text(
                "관련 해석례를 찾지 못했습니다.\n"
                "예: /interp 행정사법 제2조 또는 /interp 행정사법"
            )
            return

        top_items = result["items"][:3]
        detail_map = {}

        for item in top_items:
            resolved_id, detail = resolve_interpret_detail_from_item(item, detail_map)
            if resolved_id:
                item["_detail_id"] = resolved_id
            if not detail:
                print(
                    "DEBUG interpretation detail unresolved "
                    f"target={item.get('_target')} candidates={get_interpret_detail_id_candidates(item)}"
                )

        user_id = update.effective_user.id
        recent_interpret_searches[user_id] = {
            "query": query,
            "items": top_items,
            "detail_map": detail_map,
        }

        message = format_interpret_result(
            top_items,
            detail_map,
            query=query,
            total_cnt=result["total_cnt"],
        )

        if len(message) > 3500:
            message = message[:3500] + "\n\n...(생략)"
        await update.message.reply_text(message)

    except ValueError as e:
        await update.message.reply_text(f"입력 오류: {e}")
    except LawApiError as e:
        await update.message.reply_text(f"해석례 API 오류: {e}")
    except requests.RequestException as e:
        await update.message.reply_text(f"네트워크 오류: {e}")
    except Exception as e:
        await update.message.reply_text(f"예상치 못한 오류: {e}")

def build_last_interpret_result(item: dict, detail: dict) -> dict:
    title = item.get("안건명") or item.get("사건명") or detail.get("안건명") or detail.get("사건명") or ""
    number = item.get("회신번호") or item.get("안건번호") or detail.get("회신번호") or detail.get("안건번호") or ""
    decision_date = normalize_date_for_notion(
        item.get("회신일자") or item.get("일자") or detail.get("회신일자") or detail.get("일자")
    )
    agency = item.get("소관부처명") or item.get("부처명") or detail.get("소관부처명") or detail.get("부처명") or ""
    link = get_interpret_source_link(item, detail)

    summary = clean_interpret_text(
        detail.get("핵심요지") or detail.get("요지") or detail.get("회답") or ""
    )
    reasoning = clean_interpret_text(
        detail.get("이유") or detail.get("의견") or detail.get("본문") or ""
    )
    applied_law = clean_interpret_text(
        detail.get("관련법령") or detail.get("적용법령") or detail.get("참조법령") or ""
    )

    return {
        "result_type": "interpretation",
        "case_name": title,
        "document_type": "법제처 해석례",
        "case_number": number,
        "decision_date": decision_date,
        "agency": agency,
        "case_result": "",
        "field": "",
        "issue_keywords": "",
        "applied_law": applied_law,
        "summary": summary,
        "key_legal_principle": "",
        "main_evidence": "",
        "practical_implication": reasoning[:1800],
        "original_url": link,
        "source_id": get_interpret_item_id(item) or get_interpret_item_id(detail) or number,
        "duplicate_key": f"law.go.kr::interpret::{get_interpret_item_id(item) or get_interpret_item_id(detail) or number}",
        "collected_date": today_iso(),
    }


def format_interpret_detail(item: dict, detail: dict) -> str:
    title = item.get("안건명") or item.get("사건명") or detail.get("안건명") or detail.get("사건명") or "(제목 없음)"
    number = item.get("회신번호") or item.get("안건번호") or detail.get("회신번호") or detail.get("안건번호") or "(번호 없음)"
    decision_date = normalize_date_for_notion(
        item.get("회신일자") or item.get("일자") or detail.get("회신일자") or detail.get("일자")
    )
    agency = item.get("소관부처명") or item.get("부처명") or detail.get("소관부처명") or detail.get("부처명") or "(기관 없음)"
    link = get_interpret_source_link(item, detail)

    summary = clean_interpret_text(detail.get("핵심요지") or detail.get("요지") or detail.get("회답") or "")
    reasoning = clean_interpret_text(detail.get("이유") or detail.get("의견") or detail.get("본문") or "")
    applied_law = clean_interpret_text(detail.get("관련법령") or detail.get("적용법령") or detail.get("참조법령") or "")

    parts = [
        f"🧭 [해석례 상세] {title}",
        f"번호: {number}",
        f"일자: {decision_date}",
        f"기관: {agency}",
        "",
    ]

    if summary:
        parts.append("핵심요지:")
        parts.append(summary[:1200])
        parts.append("")
    if reasoning:
        parts.append("이유/회답:")
        parts.append(reasoning[:1200])
        parts.append("")
    if applied_law:
        parts.append("적용법령:")
        parts.append(applied_law[:500])
        parts.append("")

    if link:
        parts.append(f"원문: {link}")

    return "\n".join(parts).strip()


async def interpret_detail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = " ".join(context.args).strip()
    if not arg.isdigit():
        await update.message.reply_text("사용법: /interpretdetail 1")
        return

    user_id = update.effective_user.id
    cached = recent_interpret_searches.get(user_id)
    if not cached or not cached.get("items"):
        await update.message.reply_text("먼저 /interp 로 해석례를 검색하세요.")
        return

    index = int(arg) - 1
    items = cached["items"]
    if index < 0 or index >= len(items):
        await update.message.reply_text(f"번호 범위가 올바르지 않습니다. 1~{len(items)} 중에서 입력하세요.")
        return

    item = items[index]
    raw_link = get_interpret_raw_source_link(item)
    law_interpret_id = str(item.get("법령해석례일련번호") or "").strip()
    generic_id = str(item.get("id") or "").strip()
    print("DEBUG interpret item keys:", list(item.keys()))
    print(f"DEBUG interpret raw link: {raw_link}")
    print(f"DEBUG interpret 법령해석례일련번호: {law_interpret_id}")
    print(f"DEBUG interpret generic id: {generic_id}")
    print("DEBUG interpret candidate_ids:", get_interpret_detail_id_candidates(item))
    print(f"DEBUG interpret target: {item.get('_target')}")

    resolved_id, detail = resolve_interpret_detail_from_item(item, cached["detail_map"])
    print(f"DEBUG interpret resolved_id: {resolved_id}")

    if not detail:
        for retry_query in build_interpret_retry_queries(item):
            try:
                retry_result = search_interpretations(retry_query, display=5)
            except Exception as exc:
                print(f"DEBUG interpret_detail retry search failed query={retry_query}: {exc}")
                continue

            retry_item = pick_best_interpret_retry_item(item, retry_result.get("items", []))
            if not retry_item:
                continue

            item.update(retry_item)
            resolved_id, detail = resolve_interpret_detail_from_item(item, cached["detail_map"])
            print(f"DEBUG interpret resolved_id: {resolved_id}")
            if detail:
                break

    if not detail:
        title = item.get("안건명") or item.get("사건명") or "(제목 없음)"
        number = item.get("회신번호") or item.get("안건번호") or "(번호 없음)"
        link = get_interpret_source_link(item)

        await update.message.reply_text(
            f"🧭 [해석례 상세]\n"
            f"제목: {title}\n"
            f"번호: {number}\n"
            f"상세 API용 내부 ID를 찾지 못했습니다.\n\n"
            f"{link or '(원문 링크 없음)'}"
        )
        return

    if resolved_id:
        item["_detail_id"] = resolved_id

    recent_results[user_id] = build_last_interpret_result(item, detail)

    message = format_interpret_detail(item, detail)
    if len(message) > 3500:
        message = message[:3500] + "\n\n...(생략)"

    await update.message.reply_text(message)

def clean_interpret_text(text: str) -> str:
    return clean_precedent_html_text(text or "")


def get_interpret_raw_source_link(item: dict, detail: dict | None = None) -> str:
    for source in (detail or {}, item or {}):
        if not isinstance(source, dict):
            continue
        for key in ("법령해석례상세링크", "상세링크", "해석례상세링크", "링크", "link", "Link"):
            raw_link = str(source.get(key) or "").strip()
            if raw_link:
                return raw_link
    return ""


def get_interpret_source_link(item: dict, detail: dict | None = None) -> str:
    for source in (detail or {}, item or {}):
        if not isinstance(source, dict):
            continue
        for key in ("법령해석례상세링크", "상세링크", "해석례상세링크", "링크", "link", "Link"):
            raw_link = str(source.get(key) or "").strip()
            if not raw_link:
                continue
            if raw_link.startswith("/"):
                return to_absolute_url(raw_link)
            if "law.go.kr" in raw_link:
                return to_absolute_url(raw_link)
            parsed = urlparse(raw_link)
            if parsed.scheme and parsed.netloc:
                return raw_link
            if parsed.path.startswith("/"):
                return to_absolute_url(raw_link)
    return ""


def extract_interpret_id_from_link(item: dict) -> str:
    raw_link = get_interpret_source_link(item)
    if not raw_link:
        return ""

    parsed = urlparse(raw_link)
    query = parse_qs(parsed.query)
    for query_key, values in query.items():
        if query_key not in {"ID", "id", "Id"}:
            continue
        for value in values:
            cleaned = str(value or "").strip()
            if cleaned:
                return cleaned
    return ""


def build_interpret_detail_cache_key(target: str, candidate_id: str) -> str:
    return f"{target}:{candidate_id}"


def get_cached_interpret_detail(item: dict, detail_map: dict[str, dict]) -> dict:
    target = str(item.get("_target") or "").strip()
    if not target:
        return {}

    for candidate_id in get_interpret_detail_id_candidates(item):
        detail = detail_map.get(build_interpret_detail_cache_key(target, candidate_id))
        if detail:
            return detail
    return {}


def get_interpret_detail_id_candidates(item: dict) -> list[str]:
    display_ids = {
        str(item.get("회신번호") or "").strip(),
        str(item.get("안건번호") or "").strip(),
    }
    display_ids.discard("")

    def should_skip_candidate(value: str, key_name: str) -> bool:
        if not value or value in display_ids:
            return True
        if key_name in {"회신번호", "안건번호"}:
            return True
        if key_name.lower() == "id" and value.isdigit() and len(value) <= 2:
            return True
        return False

    candidates = []
    priority_candidates = [
        ("_detail_id", item.get("_detail_id")),
        ("법령해석례일련번호", item.get("법령해석례일련번호")),
        ("해석례일련번호", item.get("해석례일련번호")),
        ("일련번호", item.get("일련번호")),
        ("관리번호", item.get("관리번호")),
        ("docId", item.get("docId")),
        ("ID", item.get("ID")),
        ("id", item.get("id")),
        ("link_id", extract_interpret_id_from_link(item)),
    ]

    for key, value in item.items():
        key_text = str(key or "")
        key_lower = key_text.lower()
        if "회신번호" in key_text or "안건번호" in key_text:
            continue
        if "id" in key_lower or "일련번호" in key_text or "관리번호" in key_text:
            priority_candidates.append((key_text, value))

    for key_name, value in priority_candidates:
        cleaned = str(value or "").strip()
        if should_skip_candidate(cleaned, str(key_name or "")) or cleaned in candidates:
            continue
        candidates.append(cleaned)

    return candidates


def get_interpret_item_id(item: dict) -> str:
    candidates = get_interpret_detail_id_candidates(item)
    return candidates[0] if candidates else ""

def get_payload_with_result(data: dict) -> dict:
    for value in data.values():
        if isinstance(value, dict) and ("resultCode" in value or "totalCnt" in value):
            return value
    return {}


def extract_interpret_items(data: dict) -> list[dict]:
    items = []

    for obj in iter_dicts(data):
        if not isinstance(obj, dict):
            continue

        # 리스트가 직접 들어있는 키 후보
        for key in ("expc", "admrul", "item", "items", "list"):
            value = obj.get(key)
            if isinstance(value, list):
                for row in value:
                    if isinstance(row, dict):
                        if any(k in row for k in ("안건명", "사건명", "회신번호", "안건번호", "해석례일련번호")):
                            items.append(row)
            elif isinstance(value, dict):
                if any(k in value for k in ("안건명", "사건명", "회신번호", "안건번호", "해석례일련번호")):
                    items.append(value)

        # dict 자체가 아이템인 경우
        if any(k in obj for k in ("안건명", "사건명", "회신번호", "안건번호", "해석례일련번호")):
            items.append(obj)

    unique = []
    seen = set()
    for item in items:
        uid = (
            str(item.get("_target") or ""),
            get_interpret_item_id(item),
            str(item.get("안건명") or item.get("사건명") or ""),
        )
        if uid not in seen:
            seen.add(uid)
            unique.append(item)

    return unique


def score_interpret_search_item(item: dict, law_name: str | None = None, article_label: str | None = None) -> int:
    if not law_name or not article_label:
        return 0

    normalized_law = normalize_law_name(law_name)
    normalized_article = re.sub(r"\s+", "", article_label or "")
    title_text = normalize_law_name(item.get("안건명") or item.get("사건명") or "")
    law_text = normalize_law_name(
        " ".join(
            str(item.get(key) or "")
            for key in ("관련법령", "적용법령", "참조법령", "관련조문", "적용조문", "참조조문")
        )
    )
    summary_text = normalize_law_name(
        " ".join(
            str(item.get(key) or "")
            for key in ("핵심요지", "요지", "회답", "이유", "본문", "의견")
        )
    )

    score = 0
    if normalized_law and normalized_law in title_text:
        score += 50
    if normalized_article and normalized_article in title_text:
        score += 60
    if normalized_law and normalized_law in law_text:
        score += 90
    if normalized_article and normalized_article in law_text:
        score += 120
    if normalized_law and normalized_law in summary_text:
        score += 20
    if normalized_article and normalized_article in summary_text:
        score += 30
    if normalized_law and normalized_article and normalized_law in law_text and normalized_article in law_text:
        score += 80
    if normalized_law and normalized_article and normalized_law in title_text and normalized_article in title_text:
        score += 40
    return score


def search_interpretations(query: str, display: int = 5) -> dict:
    last_error = None
    combined_items = []
    total_cnt = 0
    law_name = None
    article_label = None

    try:
        parsed_law_name, parsed_article_label = parse_law_query(query)
        if parsed_article_label:
            law_name = parsed_law_name
            article_label = parsed_article_label
    except ValueError:
        pass

    for target in INTERPRET_TARGET_CANDIDATES:
        try:
            params = {
                "OC": LAW_OC,
                "target": target,
                "type": "JSON",
                "query": query,
                "display": display,
                "page": 1,
                "search": 2,
                "sort": "ddes",
            }
            data = drf_get_json("lawSearch.do", params)
            payload = get_payload_with_result(data)

            if payload.get("resultCode") and payload.get("resultCode") != "00":
                last_error = payload.get("resultMsg") or f"{target} search 실패"
                continue

            items = extract_interpret_items(data)
            total_cnt += int(payload.get("totalCnt", "0") or 0)
            for item in items:
                item["_target"] = target
                item["_search_score"] = score_interpret_search_item(item, law_name, article_label)
                combined_items.append(item)
        except Exception as exc:
            last_error = str(exc)

    if not combined_items:
        raise LawApiError(last_error or "해석례 검색 실패")

    deduped_items = []
    seen = set()
    for item in combined_items:
        dedupe_key = (
            str(item.get("_target") or ""),
            get_interpret_item_id(item),
            str(item.get("안건명") or item.get("사건명") or ""),
            str(item.get("회신번호") or item.get("안건번호") or ""),
        )
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        deduped_items.append(item)

    deduped_items.sort(
        key=lambda row: (
            int(row.get("_search_score") or 0),
            normalize_date_for_notion(row.get("회신일자") or row.get("일자")) or "",
        ),
        reverse=True,
    )

    return {
        "target": deduped_items[0].get("_target") if deduped_items else "",
        "items": deduped_items[:display],
        "total_cnt": total_cnt,
        "keyword": query,
    }


def get_interpretation_detail(item_id: str, target: str) -> dict:
    params = {
        "OC": LAW_OC,
        "target": target,
        "type": "JSON",
        "ID": str(item_id),
    }
    data = drf_get_json("lawService.do", params)

    candidates = []
    for obj in iter_dicts(data):
        if not isinstance(obj, dict):
            continue

        score = 0
        for key in (
            "안건명", "사건명", "회신번호", "안건번호", "해석례일련번호",
            "핵심요지", "요지", "회답", "이유", "본문", "의견", "관련법령",
            "소관부처명", "부처명"
        ):
            if obj.get(key):
                score += 1

        if score >= 2:
            candidates.append((score, obj))

    if not candidates:
        raise LawApiError("해석례 상세 응답에서 유효한 데이터를 찾지 못했습니다.")

    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def shrink_interpret_detail(detail: dict) -> str:
    summary = clean_interpret_text(
        detail.get("핵심요지") or detail.get("요지") or detail.get("회답") or ""
    )
    reasoning = clean_interpret_text(
        detail.get("이유") or detail.get("의견") or detail.get("본문") or ""
    )
    applied_law = clean_interpret_text(
        detail.get("관련법령") or detail.get("적용법령") or detail.get("참조법령") or ""
    )

    lines = []
    if summary:
        lines.append(f"핵심요지: {shrink_text(summary, 220)}")
    if reasoning:
        lines.append(f"이유/회답: {shrink_text(reasoning, 220)}")
    if applied_law:
        lines.append(f"적용법령: {shrink_text(applied_law, 160)}")
    return "\n".join(lines)


def resolve_interpret_detail_from_item(item: dict, detail_map: dict[str, dict]) -> tuple[str | None, dict | None]:
    target = str(item.get("_target") or "").strip()
    if not target:
        return None, None

    raw_link = get_interpret_raw_source_link(item)
    law_interpret_id = str(item.get("법령해석례일련번호") or "").strip()
    generic_id = str(item.get("id") or "").strip()
    candidate_ids = get_interpret_detail_id_candidates(item)
    print(f"DEBUG interpret raw link: {raw_link}")
    print(f"DEBUG interpret 법령해석례일련번호: {law_interpret_id}")
    print(f"DEBUG interpret generic id: {generic_id}")
    print(f"DEBUG interpret candidate_ids: {candidate_ids}")
    print(f"DEBUG interpret target: {target}")

    for candidate_id in candidate_ids:
        cache_key = build_interpret_detail_cache_key(target, candidate_id)
        detail = detail_map.get(cache_key)
        if detail:
            item["_detail_id"] = candidate_id
            print(f"DEBUG interpret resolved_id: {candidate_id}")
            return candidate_id, detail

        try:
            detail = get_interpretation_detail(candidate_id, target)
        except Exception as exc:
            print(f"DEBUG interpretation detail failed target={target} id={candidate_id}: {exc}")
            continue

        detail_map[cache_key] = detail
        item["_detail_id"] = candidate_id
        print(f"DEBUG interpret resolved_id: {candidate_id}")
        return candidate_id, detail

    print("DEBUG interpret resolved_id: None")
    return None, None


def build_interpret_retry_queries(item: dict) -> list[str]:
    queries = []
    for value in (
        item.get("회신번호"),
        item.get("안건번호"),
        item.get("안건명"),
        item.get("사건명"),
    ):
        cleaned = str(value or "").strip()
        if cleaned and cleaned not in queries:
            queries.append(cleaned)
    return queries


def pick_best_interpret_retry_item(base_item: dict, retry_items: list[dict]) -> dict | None:
    base_title = normalize_text_for_compare(base_item.get("안건명") or base_item.get("사건명") or "")
    base_number = normalize_text_for_compare(base_item.get("회신번호") or base_item.get("안건번호") or "")
    base_agency = normalize_text_for_compare(base_item.get("소관부처명") or base_item.get("부처명") or "")

    best_item = None
    best_score = -1

    for retry_item in retry_items:
        retry_title = normalize_text_for_compare(retry_item.get("안건명") or retry_item.get("사건명") or "")
        retry_number = normalize_text_for_compare(retry_item.get("회신번호") or retry_item.get("안건번호") or "")
        retry_agency = normalize_text_for_compare(retry_item.get("소관부처명") or retry_item.get("부처명") or "")

        score = 0
        if base_number and retry_number == base_number:
            score += 100
        if base_title and retry_title == base_title:
            score += 80
        if base_title and retry_title and (base_title in retry_title or retry_title in base_title):
            score += 30
        if base_agency and retry_agency == base_agency:
            score += 20
        if retry_item.get("_target") == base_item.get("_target"):
            score += 10

        if score > best_score:
            best_score = score
            best_item = retry_item

    return best_item


def format_interpret_result(items: list[dict], detail_map: dict[str, dict], *, query: str, total_cnt: int) -> str:
    lines = [
        f"🧭 [해석례] {query}",
        f"검색결과: {total_cnt}건 중 상위 {len(items)}건",
    ]

    for idx, item in enumerate(items, start=1):
        detail = get_cached_interpret_detail(item, detail_map)

        title = item.get("안건명") or item.get("사건명") or detail.get("안건명") or detail.get("사건명") or "(제목 없음)"
        number = item.get("회신번호") or item.get("안건번호") or detail.get("회신번호") or detail.get("안건번호") or "(번호 없음)"
        decision_date = normalize_date_for_notion(
            item.get("회신일자") or item.get("일자") or detail.get("회신일자") or detail.get("일자")
        )
        agency = item.get("소관부처명") or item.get("부처명") or detail.get("소관부처명") or detail.get("부처명") or "(기관 없음)"
        link = get_interpret_source_link(item, detail)

        lines.append("")
        lines.append(f"{idx}. {title}")
        lines.append(f"- 번호: {number}")
        lines.append(f"- 일자: {decision_date} / 기관: {agency}")

        detail_text = shrink_interpret_detail(detail)
        if detail_text:
            lines.append(detail_text)
        if link:
            lines.append(f"원문: {link}")

    lines.append("")
    lines.append("상세 보기: /interpretdetail 1 처럼 번호를 입력하세요.")
    return "\n".join(lines).strip()

def get_notion_headers() -> dict:
    if not NOTION_TOKEN:
        raise NotionConfigError("NOTION_TOKEN이 비어 있습니다.")
    return {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


def get_notion_database_info() -> dict:
    if not NOTION_DATABASE_ID:
        raise NotionConfigError("NOTION_DATABASE_ID가 비어 있습니다.")

    url = f"https://api.notion.com/v1/databases/{NOTION_DATABASE_ID}"
    response = requests.get(url, headers=get_notion_headers(), timeout=20)
    log_notion_response("database_info", response)
    response.raise_for_status()
    data = response.json()

    title_parts = data.get("title", [])
    title = "".join(part.get("plain_text", "") for part in title_parts) or "(제목 없음)"

    return {
        "title": title,
        "raw": data,
    }


def build_law_notion_properties(result: dict, *, for_update: bool = False) -> dict:
    notion_date = normalize_date_for_notion(result.get("date"))
    dedupe_key = result.get("duplicate_key") or f"{result['title']}|{result['article']}|{notion_date or ''}|telegram-mvp"

    properties = {
        "법령명": {
            "title": [{"text": {"content": result.get("title", "")[:2000]}}]
        },
        "법령구분": {
            "select": {"name": result.get("law_type", "미분류") or "미분류"}
        },
        "법령MST": {
            "rich_text": [{"text": {"content": result.get("mst", "")[:2000]}}]
        },
        "법령ID": {
            "rich_text": [{"text": {"content": result.get("law_id", "")[:2000]}}]
        },
        "조문번호": {
            "rich_text": [{"text": {"content": result.get("article", "")[:2000]}}]
        },
        "조문": {
            "rich_text": [{"text": {"content": (result.get("article_text") or "")[:1900]}}]
        },
        "핵심 요지": {
            "rich_text": [{"text": {"content": (result.get("summary") or "")[:1900]}}]
        },
        "원문 링크": {"url": result.get("original_url", "")},
        "원문 ID": {
            "rich_text": [{"text": {"content": result.get("law_id") or f"{result.get('title', '')}-{result.get('article', '')}"}}]
        },
        "중복키": {
            "rich_text": [{"text": {"content": dedupe_key[:2000]}}]
        },
        "출처": {
            "select": {"name": "law.go.kr"}
        },
        "중요도": {"select": {"name": "시작 전"}},
        "비고": {
            "rich_text": [{"text": {"content": "텔레그램 MVP 저장"}}]
        },
    }

    for name, raw in (
        ("기준일", result.get("date")),
        ("공포일자", result.get("promulgation_date")),
        ("시행일자", result.get("effective_date")),
        ("수집일", result.get("collected_date")),
        ("최종동기화일", result.get("collected_date")),
    ):
        prop = build_notion_date_property(raw)
        if prop:
            properties[name] = prop

    if for_update:
        # 기존 페이지의 제목/핵심필드도 최신값으로 맞추되, 수집일은 덮어쓰지 않음
        properties.pop("수집일", None)

    return properties


def build_precedent_notion_properties(result: dict, *, for_update: bool = False) -> dict:
    dedupe_key = result.get("duplicate_key") or f"law.go.kr::precedent::{result.get('original_id', '')}"

    properties = {
        "사건명": {
            "title": [{"text": {"content": result.get("case_name", result.get("title", ""))[:2000]}}]
        },
        "사건번호": {
            "rich_text": [{"text": {"content": result.get("case_number", "")[:2000]}}]
        },
        "법원명": {
            "rich_text": [{"text": {"content": result.get("court_name", "")[:2000]}}]
        },
        "판결유형": {
            "rich_text": [{"text": {"content": result.get("decision_type", "")[:2000]}}]
        },
        "참조법령": {
            "rich_text": [{"text": {"content": result.get("reference_law", "")[:2000]}}]
        },
        "참조조문": {
            "rich_text": [{"text": {"content": (result.get("reference_article") or result.get("refs") or "")[:1900]}}]
        },
        "판시사항": {
            "rich_text": [{"text": {"content": (result.get("issue") or "")[:1900]}}]
        },
        "판결요지": {
            "rich_text": [{"text": {"content": (result.get("summary") or "")[:1900]}}]
        },
        "원문 링크": {"url": result.get("original_url", "")},
        "원문 ID": {
            "rich_text": [{"text": {"content": result.get("original_id", "")[:2000]}}]
        },
        "중복키": {
            "rich_text": [{"text": {"content": dedupe_key[:2000]}}]
        },
        "출처": {
            "rich_text": [{"text": {"content": "law.go.kr"}}]
        },
        "중요도": {"select": {"name": "시작 전"}},
        "비고": {
            "rich_text": [{"text": {"content": (result.get("note") or "텔레그램 MVP 판례 저장")[:1900]}}]
        },
    }

    for name, raw in (
        ("선고일자", result.get("date")),
        ("수집일", result.get("collected_date")),
        ("최종동기화일", result.get("collected_date")),
    ):
        prop = build_notion_date_property(raw)
        if prop:
            properties[name] = prop

    if for_update:
        properties.pop("수집일", None)

    return properties

def get_target_database_id(result_type: str) -> str:
    if result_type == "interpretation":
        return INTERPRET_NOTION_DATABASE_ID or NOTION_DATABASE_ID
    if result_type == "precedent":
        return PRECEDENT_NOTION_DATABASE_ID or NOTION_DATABASE_ID
    return NOTION_DATABASE_ID


def build_notion_properties(result: dict, *, for_update: bool = False) -> dict:
    if result.get("result_type") == "interpretation":
        return build_interpret_notion_properties(result, for_update=for_update)
    if result.get("result_type") == "precedent":
        return build_precedent_notion_properties(result, for_update=for_update)
    return build_law_notion_properties(result, for_update=for_update)
    
def build_interpret_notion_properties(result: dict, *, for_update: bool = False) -> dict:
    dedupe_key = result.get("duplicate_key", "")

    properties = {
        "사건명": {
            "title": [{"text": {"content": result.get("case_name", "")[:2000]}}]
        },
        "문서 유형": {
            "rich_text": [{"text": {"content": result.get("document_type", "")[:2000]}}]
        },
        "사건번호": {
            "rich_text": [{"text": {"content": result.get("case_number", "")[:2000]}}]
        },
        "재판 재결기관": {
            "rich_text": [{"text": {"content": result.get("agency", "")[:2000]}}]
        },
        "사건 결과": {
            "rich_text": [{"text": {"content": result.get("case_result", "")[:2000]}}]
        },
        "분야": {
            "rich_text": [{"text": {"content": result.get("field", "")[:2000]}}]
        },
        "쟁점 키워드": {
            "rich_text": [{"text": {"content": result.get("issue_keywords", "")[:2000]}}]
        },
        "적용 법령": {
            "rich_text": [{"text": {"content": result.get("applied_law", "")[:1900]}}]
        },
        "핵심 요지": {
            "rich_text": [{"text": {"content": result.get("summary", "")[:1900]}}]
        },
        "결정적 법리": {
            "rich_text": [{"text": {"content": result.get("key_legal_principle", "")[:1900]}}]
        },
        "주요 증거": {
            "rich_text": [{"text": {"content": result.get("main_evidence", "")[:1900]}}]
        },
        "실무 시사점": {
            "rich_text": [{"text": {"content": result.get("practical_implication", "")[:1900]}}]
        },
        "원문 링크": {"url": result.get("original_url") or None},
        "원문 ID": {
            "rich_text": [{"text": {"content": result.get("source_id", "")[:2000]}}]
        },
        "중복키": {
            "rich_text": [{"text": {"content": dedupe_key[:2000]}}]
        },
        "출처": {
            "rich_text": [{"text": {"content": "law.go.kr"}}]
        },
        "중요도": {"select": {"name": "시작 전"}},
        "비고": {
            "rich_text": [{"text": {"content": "텔레그램 MVP 해석례 저장"}}]
        },
    }

    for name, raw in (
        ("선고일,재결일", result.get("decision_date")),
        ("수집일", result.get("collected_date")),
        ("최종동기화일", result.get("collected_date")),
    ):
        prop = build_notion_date_property(raw)
        if prop:
            properties[name] = prop

    if for_update:
        properties.pop("수집일", None)

    return properties

def find_notion_page_by_duplicate_key(duplicate_key: str, *, database_id: str) -> dict | None:
    if not database_id:
        raise NotionConfigError("대상 Notion DB ID가 비어 있습니다.")
    if not duplicate_key:
        return None

    url = f"https://api.notion.com/v1/databases/{database_id}/query"
    payload = {
        "filter": {
            "property": "중복키",
            "rich_text": {
                "equals": duplicate_key,
            },
        },
        "page_size": 1,
    }

    response = requests.post(url, headers=get_notion_headers(), json=payload, timeout=20)
    log_notion_response("dedupe_query", response)
    response.raise_for_status()
    data = response.json()
    results = data.get("results", [])
    return results[0] if results else None


def update_existing_notion_page(page_id: str, result: dict) -> dict:
    url = f"https://api.notion.com/v1/pages/{page_id}"
    payload = {
        "properties": build_notion_properties(result, for_update=True)
    }

    response = requests.patch(url, headers=get_notion_headers(), json=payload, timeout=20)
    log_notion_response("update_page", response)
    response.raise_for_status()
    return response.json()


def create_notion_page(result: dict, *, database_id: str) -> dict:
    if not database_id:
        raise NotionConfigError("대상 Notion DB ID가 비어 있습니다.")

    url = "https://api.notion.com/v1/pages"
    payload = {
        "parent": {"database_id": database_id},
        "properties": build_notion_properties(result),
    }

    response = requests.post(url, headers=get_notion_headers(), json=payload, timeout=20)
    log_notion_response("create_page", response)
    response.raise_for_status()
    return response.json()


def save_result_to_notion(result: dict) -> dict:
    result_type = result.get("result_type", "law")
    database_id = get_target_database_id(result_type)
    duplicate_key = result.get("duplicate_key", "")
    existing_page = find_notion_page_by_duplicate_key(duplicate_key, database_id=database_id)

    if existing_page:
        updated = update_existing_notion_page(existing_page["id"], result)
        return {
            "status": "updated_existing",
            "page": updated,
            "duplicate_key": duplicate_key,
            "database_id": database_id,
            "result_type": result_type,
        }

    created = create_notion_page(result, database_id=database_id)
    return {
        "status": "created",
        "page": created,
        "duplicate_key": duplicate_key,
        "database_id": database_id,
        "result_type": result_type,
    }


ANALYSIS_CATEGORY_RULES = {
    "contract": {
        "keywords": ["계약", "해지", "해제", "위반", "불이행", "손해배상", "지연", "위약금"],
        "issues": [
            "계약 해제 또는 해지 가능성",
            "채무불이행 성립 여부",
            "손해배상 청구 가능성",
        ],
        "laws": ["민법 제390조", "민법 제543조", "민법 제544조", "민법 제750조"],
    },
    "lease": {
        "keywords": ["임대차", "임차인", "임대인", "보증금", "월세", "전대", "무단전대", "명도"],
        "issues": [
            "무단전대를 이유로 한 계약해지 가능성",
            "보증금 반환 또는 공제 가능성",
            "명도 청구 가능성",
        ],
        "laws": ["민법 제629조", "민법 제635조", "민법 제750조"],
    },
    "tort": {
        "keywords": ["불법행위", "과실", "손해", "위자료", "명예훼손"],
        "issues": [
            "불법행위 성립 여부",
            "손해 및 인과관계 입증 필요성",
        ],
        "laws": ["민법 제750조", "민법 제751조", "민법 제763조"],
    },
    "unjust_enrichment": {
        "keywords": ["부당이득", "반환", "착오송금", "잘못 입금"],
        "issues": [
            "법률상 원인 없는 이익인지",
            "반환 범위 및 항변 가능성",
        ],
        "laws": ["민법 제741조", "민법 제748조"],
    },
    "admin": {
        "keywords": ["행정처분", "인허가", "거부처분", "취소", "무효", "행정청"],
        "issues": [
            "처분성 인정 여부",
            "취소소송 대상 여부",
            "무효 주장 가능성",
        ],
        "laws": ["행정소송법 제19조", "행정소송법 제27조"],
    },
    "labor": {
        "keywords": ["근로자", "사용자", "해고", "징계", "임금", "퇴직금"],
        "issues": [
            "해고의 정당성",
            "임금 또는 퇴직금 청구 가능성",
        ],
        "laws": ["근로기준법 제23조", "근로기준법 제28조", "근로기준법 제36조"],
    },
    "fallback": {
        "keywords": [],
        "issues": [
            "일반 법률관계 확인 필요",
            "권리의무 관계 및 입증자료 검토 필요",
            "손해배상 또는 부당이득 가능성 보조 검토",
        ],
        "laws": ["민법 제390조", "민법 제741조", "민법 제750조"],
    },
}


def dedupe_preserve_order(values: list[str]) -> list[str]:
    unique = []
    seen = set()
    for value in values:
        cleaned = str(value or "").strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        unique.append(cleaned)
    return unique


def normalize_analysis_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def detect_issue_categories(text: str) -> list[str]:
    normalized = normalize_analysis_text(text)
    matched = []

    for category, rule in ANALYSIS_CATEGORY_RULES.items():
        if category == "fallback":
            continue
        if any(keyword in normalized for keyword in rule["keywords"]):
            matched.append(category)

    return matched or ["fallback"]


def build_issue_list(categories: list[str]) -> list[str]:
    issues = []
    for category in categories:
        issues.extend(ANALYSIS_CATEGORY_RULES.get(category, {}).get("issues", []))
    return dedupe_preserve_order(issues)[:6]


def build_followup_facts(categories: list[str], text: str) -> list[str]:
    facts = [
        "계약서 또는 관련 문서 존재 여부",
        "행위 시점과 통지 시점",
        "실제 손해 발생 및 입증자료",
        "관련 메시지·이메일·녹취 등 증거 존재 여부",
    ]

    category_specific = {
        "lease": "임대인의 사전 동의 여부 및 전대 범위",
        "contract": "상대방에게 최고 또는 시정 요구를 했는지 여부",
        "tort": "가해행위와 손해 사이 인과관계를 보여줄 자료",
        "unjust_enrichment": "금전 또는 이익 이전의 경위와 반환 요청 여부",
        "admin": "처분서, 거부통지서, 신청 내역 등 행정처분 문서 존재 여부",
        "labor": "근로계약서, 취업규칙, 급여명세서 또는 징계통지서 존재 여부",
    }

    for category in categories:
        extra = category_specific.get(category)
        if extra:
            facts.append(extra)

    if "동의" in text:
        facts.append("상대방 동의의 구체적 내용과 범위")

    return dedupe_preserve_order(facts)[:4]


def build_candidate_laws(categories: list[str]) -> list[str]:
    laws = []
    for category in categories:
        laws.extend(ANALYSIS_CATEGORY_RULES.get(category, {}).get("laws", []))
    return dedupe_preserve_order(laws)[:6]


LAW_SUMMARY_HINTS = {
    "민법 제390조": "채무불이행에 따른 손해배상 가능성과 손해 범위를 검토할 때 연결될 수 있음",
    "민법 제543조": "계약 해제의 의사표시와 효력 발생 구조를 검토할 때 참고할 수 있음",
    "민법 제544조": "상대방의 이행지체가 있을 때 해제 가능성 검토와 연결될 수 있음",
    "민법 제629조": "임차인의 무단전대 여부와 임대인의 해지 주장 구조를 검토할 때 중요할 수 있음",
    "민법 제635조": "임대차 종료나 해지 후 목적물 반환·명도 문제와 함께 볼 수 있음",
    "민법 제741조": "법률상 원인 없이 이익이 이전된 경우 반환 청구 구조 검토에 연결될 수 있음",
    "민법 제748조": "부당이득 반환 범위와 수익자 선의·악의에 따른 책임 차이를 검토할 때 참고 가능",
    "민법 제750조": "위법행위와 손해, 인과관계가 인정되는지 검토할 때 기본 조문이 될 수 있음",
    "민법 제751조": "정신적 손해나 위자료 청구 가능성을 함께 검토할 때 참고될 수 있음",
    "민법 제763조": "불법행위 손해배상에 채무불이행 관련 규정을 준용할 수 있는지 볼 때 참고 가능",
    "행정소송법 제19조": "취소소송의 대상이 되는 처분인지 여부를 검토할 때 핵심 기준이 될 수 있음",
    "행정소송법 제27조": "행정소송의 제소기간이나 취소 판단 구조를 검토할 때 함께 살펴볼 수 있음",
    "근로기준법 제23조": "해고나 징계의 정당한 이유 존재 여부를 검토할 때 핵심 조문이 될 수 있음",
    "근로기준법 제28조": "부당해고 구제신청 가능성 여부를 검토할 때 연결될 수 있음",
    "근로기준법 제36조": "임금·퇴직금 등 금품청산 의무와 지급 시기를 검토할 때 참고 가능",
}


PRECEDENT_RELATION_HINTS = {
    "lease": "임대차·전대·명도 쟁점과 연결될 가능성이 있음",
    "contract": "계약 해지나 손해배상 구조와 연결될 가능성이 있음",
    "tort": "손해와 인과관계 판단 기준을 확인하는 데 도움될 수 있음",
    "unjust_enrichment": "반환 의무와 반환 범위 판단에 참고될 수 있음",
    "admin": "처분성, 취소 또는 무효 판단 기준을 살피는 데 참고될 수 있음",
    "labor": "해고·징계 또는 임금 분쟁 판단 구조와 연결될 수 있음",
    "fallback": "사실관계와 맞는 청구 구조를 더 좁히는 데 참고될 수 있음",
}


INTERPRET_RELATION_HINTS = {
    "admin": "행정처분 관련 해석 기준을 확인하는 데 참고될 수 있음",
}


PROS_BY_CATEGORY = {
    "contract": [
        "계약 위반 사실과 해지 통보 경위가 명확하면 해지 또는 손해배상 주장 구조를 세우기 쉽습니다.",
        "상대방의 이행지체나 불이행 정황을 문서로 남겼다면 청구 논리를 보강할 수 있습니다.",
    ],
    "lease": [
        "무단전대 사실이 명확하면 임대인의 해지 주장 구조를 비교적 선명하게 세울 수 있습니다.",
        "보증금·차임·명도 관련 자료가 있으면 손해 범위나 공제 주장을 구체화하기 쉽습니다.",
    ],
    "tort": [
        "위법행위와 손해가 비교적 구체적으로 드러나면 불법행위 책임 주장을 전개하기 좋습니다.",
        "손해자료와 경위서가 정리되어 있으면 인과관계 주장 보강에 유리합니다.",
    ],
    "unjust_enrichment": [
        "이익 이전 경위가 단순할수록 법률상 원인 유무를 비교적 명확하게 따질 수 있습니다.",
        "반환 요청 내역이 있으면 상대방의 인식과 반환 범위를 다투는 데 도움이 됩니다.",
    ],
    "admin": [
        "처분서나 거부통지서가 있으면 처분성·취소 대상성 검토가 훨씬 명확해집니다.",
        "행정청의 통지 사유와 절차 위반 정황이 보이면 무효 또는 취소 주장 포인트를 잡기 쉽습니다.",
    ],
    "labor": [
        "해고·징계 사유와 절차 문서가 있으면 정당성 여부를 구체적으로 다툴 수 있습니다.",
        "임금·퇴직금 산정 자료가 정리되어 있으면 금전 청구 범위를 구조화하기 쉽습니다.",
    ],
    "fallback": [
        "기본 사실관계가 비교적 정리되어 있어 청구 구조를 나누어 검토하기 좋습니다.",
        "관련 문서와 증거를 확보하면 손해배상 또는 반환청구 논리를 보강할 수 있습니다.",
    ],
}


CONS_BY_CATEGORY = {
    "contract": [
        "상대방의 귀책사유나 최고 절차가 불명확하면 해지 또는 배상 주장이 약해질 수 있습니다.",
        "실제 손해 입증이 부족하면 손해배상 범위가 제한될 수 있습니다.",
    ],
    "lease": [
        "임대인의 사전 승낙이나 묵시적 동의가 인정되면 무단전대 주장이 약해질 수 있습니다.",
        "명도 필요성이나 손해 발생 자료가 부족하면 후속 청구 범위가 제한될 수 있습니다.",
    ],
    "tort": [
        "위법성이나 과실이 불명확하면 불법행위 성립 자체가 다투어질 수 있습니다.",
        "손해와 행위 사이 인과관계 입증이 약하면 청구가 축소될 수 있습니다.",
    ],
    "unjust_enrichment": [
        "상대방이 법률상 원인을 주장하면 반환청구 구조가 복잡해질 수 있습니다.",
        "반환 범위 산정에서 선의·악의나 지출 공제 문제가 쟁점이 될 수 있습니다.",
    ],
    "admin": [
        "처분성이 약하거나 단순 민원 회신 수준이면 취소소송 구조가 성립하지 않을 수 있습니다.",
        "제소기간이나 전심절차 문제를 놓치면 본안 판단 전에 각하될 위험이 있습니다.",
    ],
    "labor": [
        "취업규칙·징계규정·근로계약 내용이 불명확하면 해고 정당성 판단이 복잡해질 수 있습니다.",
        "임금·퇴직금 산정 근거가 부족하면 청구 금액이 줄어들 수 있습니다.",
    ],
    "fallback": [
        "사실관계가 추상적이면 적용 법률관계와 청구 구조를 더 좁혀야 합니다.",
        "핵심 문서나 증거가 부족하면 초기 주장 방향이 쉽게 흔들릴 수 있습니다.",
    ],
}


def summarize_input_for_analysis(text: str) -> str:
    return shrink_text(normalize_analysis_text(text), 180)


def select_top_candidate_laws(laws: list[str], limit: int = 3) -> list[str]:
    return dedupe_preserve_order(laws)[:limit]


def build_search_recommendations(categories: list[str], laws: list[str], *, precedent_candidates: list[dict] | None = None, interpret_candidates: list[dict] | None = None) -> list[str]:
    recommendations = []

    for law in laws[:3]:
        recommendations.append(f"/law {law}")

    for law in laws[:3]:
        recommendations.append(f"/prec {law}")

    if interpret_candidates:
        for candidate in interpret_candidates[:1]:
            target_law = candidate.get("recommended_law")
            if target_law:
                recommendations.append(f"/interp {target_law}")

    if "admin" in categories and not interpret_candidates:
        admin_laws = [law for law in laws if law.startswith("행정소송법")]
        if admin_laws:
            recommendations.append(f"/interp {admin_laws[0]}")
        else:
            recommendations.append("/interp 행정소송법 제19조")

    return dedupe_preserve_order(recommendations)[:7]


def summarize_law_for_analysis(law_label: str, article_text: str | None, categories: list[str]) -> str:
    hint = LAW_SUMMARY_HINTS.get(law_label)
    if hint:
        return hint

    if article_text:
        compact = normalize_text_for_compare(article_text)
        if compact:
            return shrink_text(compact, 90)

    if categories:
        primary_category = categories[0]
        if primary_category == "admin":
            return "행정처분의 적법성 또는 취소 가능성과 연결해 검토할 수 있음"
        if primary_category == "labor":
            return "근로관계 분쟁에서 권리의무 범위를 검토할 때 참고될 수 있음"

    return "입력 사실관계와의 관련성을 추가로 검토할 필요가 있음"


def fetch_analysis_law_summaries(analysis: dict) -> list[dict]:
    summaries = []
    categories = analysis.get("categories", [])

    for law_label in select_top_candidate_laws(analysis.get("candidate_laws", []), limit=3):
        law_summary = summarize_law_for_analysis(law_label, "", categories)

        try:
            law_name, article_label = parse_law_query(law_label)
            search_result = search_law_real(law_name)
            best_law = choose_best_law(search_result["laws"], law_name)
            article_text = ""

            if best_law and article_label:
                mst = best_law.get("법령일련번호") or best_law.get("MST")
                jo = article_to_jo(article_label)
                article_text = get_law_article_text(mst, jo, article_label=article_label)

            law_summary = summarize_law_for_analysis(law_label, article_text, categories)
        except Exception:
            pass

        summaries.append({
            "law": law_label,
            "summary": law_summary,
        })

    return summaries[:3]


def summarize_precedent_relation(categories: list[str], detail_text: str) -> str:
    if detail_text:
        first_line = detail_text.splitlines()[0].strip()
        if first_line:
            return shrink_text(first_line, 80)

    for category in categories:
        hint = PRECEDENT_RELATION_HINTS.get(category)
        if hint:
            return hint

    return PRECEDENT_RELATION_HINTS["fallback"]


def fetch_analysis_precedent_candidates(analysis: dict) -> list[dict]:
    categories = analysis.get("categories", [])
    candidate_laws = select_top_candidate_laws(analysis.get("candidate_laws", []), limit=2)
    results = []
    seen = set()

    for law_label in candidate_laws:
        try:
            law_name, article_label = parse_law_query(law_label)
        except ValueError:
            continue

        search_variants = [
            {"query": f"{law_name} {re.sub(r'\\s+', '', article_label or '')}".strip(), "search": 2, "jo_filter": None},
        ]
        if article_label:
            search_variants.append({
                "query": re.sub(r"\s+", "", article_label),
                "search": 2,
                "jo_filter": law_name,
            })

        for variant in search_variants:
            try:
                search_result = search_precedents(
                    variant["query"],
                    law_name=law_name,
                    display=3,
                    search=variant["search"],
                    jo_filter=variant["jo_filter"],
                )
            except Exception:
                continue

            for item in search_result.get("items", []):
                precedent_id = str(item.get("판례일련번호") or item.get("판례정보일련번호") or "").strip()
                if not precedent_id or precedent_id in seen:
                    continue
                seen.add(precedent_id)

                detail_text = ""
                try:
                    detail = get_precedent_detail(precedent_id)
                    detail_text = shrink_precedent_detail(detail)
                except Exception:
                    detail = {}

                results.append({
                    "case_name": clean_precedent_html_text(item.get("사건명") or detail.get("사건명") or "(사건명 없음)"),
                    "case_number": clean_precedent_html_text(item.get("사건번호") or detail.get("사건번호") or "(사건번호 없음)"),
                    "decision_date": normalize_precedent_date(item.get("선고일자") or detail.get("선고일자")),
                    "court_name": clean_precedent_html_text(item.get("법원명") or detail.get("법원명") or "(법원명 없음)"),
                    "reason": summarize_precedent_relation(categories, detail_text),
                    "law": law_label,
                })

                if len(results) >= 3:
                    return results

            if results:
                break

    return results[:3]


def should_fetch_interpret_for_analysis(analysis: dict) -> bool:
    categories = analysis.get("categories", [])
    if "admin" in categories:
        return True

    return any(str(law).startswith("행정소송법") for law in analysis.get("candidate_laws", []))


def summarize_interpret_relation(categories: list[str]) -> str:
    for category in categories:
        hint = INTERPRET_RELATION_HINTS.get(category)
        if hint:
            return hint
    return "행정 관련 해석 기준을 추가로 확인하는 데 참고될 수 있음"


def fetch_analysis_interpret_candidates(analysis: dict) -> list[dict]:
    if not should_fetch_interpret_for_analysis(analysis):
        return []

    categories = analysis.get("categories", [])
    candidate_laws = [law for law in analysis.get("candidate_laws", []) if str(law).startswith("행정소송법")]
    queries = candidate_laws[:1] or ["행정소송법 제19조"]
    results = []

    for law_label in queries:
        try:
            search_result = search_interpretations(law_label, display=2)
        except Exception:
            continue

        for item in search_result.get("items", [])[:2]:
            results.append({
                "title": item.get("안건명") or item.get("사건명") or "(제목 없음)",
                "number": item.get("회신번호") or item.get("안건번호") or "(번호 없음)",
                "decision_date": normalize_date_for_notion(item.get("회신일자") or item.get("일자")) or "(일자 없음)",
                "agency": item.get("회신기관명") or item.get("소관부처명") or item.get("부처명") or "(기관 없음)",
                "reason": summarize_interpret_relation(categories),
                "recommended_law": law_label,
            })
        if results:
            break

    return results[:2]


def build_pros_and_cons(analysis: dict, law_summaries: list[dict], precedent_candidates: list[dict], interpret_candidates: list[dict]) -> tuple[list[str], list[str]]:
    categories = analysis.get("categories", []) or ["fallback"]
    pros = []
    cons = []

    for category in categories:
        pros.extend(PROS_BY_CATEGORY.get(category, []))
        cons.extend(CONS_BY_CATEGORY.get(category, []))

    if law_summaries:
        pros.append("잠정 적용 법령 후보가 비교적 분명해 초기 검색 방향을 바로 좁힐 수 있습니다.")
    if precedent_candidates:
        pros.append("유사 쟁점으로 보이는 판례 후보가 있어 주장 구조를 보강할 실마리가 있습니다.")
    else:
        cons.append("직접적으로 맞는 판례 후보는 추가 검색어 조정이 필요할 수 있습니다.")

    if should_fetch_interpret_for_analysis(analysis):
        if interpret_candidates:
            pros.append("행정 관련 해석례 후보가 있어 처분성 또는 해석 기준을 보조적으로 확인할 수 있습니다.")
        else:
            cons.append("행정 해석례 후보는 추가 검색어 보정이 필요할 수 있습니다.")

    return dedupe_preserve_order(pros)[:4], dedupe_preserve_order(cons)[:4]


def format_analysis_v2_result(
    summary: str,
    issues: list[str],
    facts: list[str],
    law_summaries: list[dict],
    precedent_candidates: list[dict],
    interpret_candidates: list[dict],
    pros: list[str],
    cons: list[str],
    recommendations: list[str],
) -> str:
    lines = [f"[분석] 입력 요약: {summary}", ""]

    lines.append("[핵심 쟁점]")
    for idx, issue in enumerate(issues or ["일반 법률관계 확인 필요"], start=1):
        lines.append(f"{idx}. {issue}")

    lines.append("")
    lines.append("[추가 확인 필요 사실]")
    for fact in facts or ["계약서 또는 관련 문서 존재 여부", "관련 증거 존재 여부"]:
        lines.append(f"- {fact}")

    lines.append("")
    lines.append("[적용 가능 법령]")
    for item in law_summaries or [{"law": "민법 제390조", "summary": "기본 청구 구조를 검토할 때 참고될 수 있음"}]:
        lines.append(f"- {item['law']}: {item['summary']}")

    lines.append("")
    lines.append("[관련 판례 후보]")
    if precedent_candidates:
        for item in precedent_candidates:
            lines.append(
                f"- {item['case_name']} / {item['case_number']} / {item['decision_date']} / {item['court_name']} / {item['reason']}"
            )
    else:
        lines.append("- 직접적으로 좁혀진 판례 후보는 추가 검색이 필요합니다.")

    if interpret_candidates:
        lines.append("")
        lines.append("[관련 해석례 후보]")
        for item in interpret_candidates:
            lines.append(
                f"- {item['title']} / {item['number']} / {item['decision_date']} / {item['agency']} / {item['reason']}"
            )

    lines.append("")
    lines.append("[유리한 포인트]")
    for point in pros or ["기본 사실관계가 정리되면 적용 법리와 증거 구조를 빠르게 좁힐 수 있습니다."]:
        lines.append(f"- {point}")

    lines.append("")
    lines.append("[불리한 포인트]")
    for point in cons or ["핵심 문서나 증거가 부족하면 주장 구조가 쉽게 약해질 수 있습니다."]:
        lines.append(f"- {point}")

    lines.append("")
    lines.append("[다음 검색 추천]")
    for recommendation in recommendations:
        lines.append(f"- {recommendation}")

    return "\n".join(lines).strip()


async def analyze(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text(
            "사용법: /analyze 사실관계를 입력하세요. 예: /analyze 임차인이 무단전대를 했고 임대인은 계약해지와 손해배상을 원함"
        )
        return

    normalized = normalize_analysis_text(query)
    categories = detect_issue_categories(normalized)
    issues = build_issue_list(categories)
    facts = build_followup_facts(categories, normalized)
    candidate_laws = build_candidate_laws(categories)

    analysis = {
        "query": normalized,
        "categories": categories,
        "issues": issues,
        "facts": facts,
        "candidate_laws": candidate_laws,
    }

    law_summaries = []
    precedent_candidates = []
    interpret_candidates = []

    try:
        law_summaries = fetch_analysis_law_summaries(analysis)
    except Exception:
        law_summaries = []

    try:
        precedent_candidates = fetch_analysis_precedent_candidates(analysis)
    except Exception:
        precedent_candidates = []

    try:
        interpret_candidates = fetch_analysis_interpret_candidates(analysis)
    except Exception:
        interpret_candidates = []

    pros, cons = build_pros_and_cons(
        analysis,
        law_summaries,
        precedent_candidates,
        interpret_candidates,
    )
    recommendations = build_search_recommendations(
        categories,
        candidate_laws,
        precedent_candidates=precedent_candidates,
        interpret_candidates=interpret_candidates,
    )

    message = format_analysis_v2_result(
        summarize_input_for_analysis(normalized),
        issues,
        facts,
        law_summaries,
        precedent_candidates,
        interpret_candidates,
        pros,
        cons,
        recommendations,
    )

    if len(message) > 3500:
        message = message[:3500] + "\n\n...(생략)"

    await update.message.reply_text(message)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("연결 성공. 이제 /law 민법 제750조 를 입력해보세요.")


async def law(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text("사용법: /law 민법 제750조")
        return

    try:
        law_name, article_label = parse_law_query(query)
        search_result = search_law_real(law_name)
        best_law = choose_best_law(search_result["laws"], law_name)

        if not best_law:
            candidates = format_candidate_list(search_result["laws"])
            await update.message.reply_text(
                "정확히 일치하는 법령을 찾지 못했습니다.\n후보를 확인해 주세요:\n\n"
                f"{candidates}"
            )
            return

        mst = best_law.get("법령일련번호") or best_law.get("MST")

        if article_label:
            jo = article_to_jo(article_label)
            article_text = get_law_article_text(mst, jo, article_label=article_label)
        else:
            article_text = "조문 번호가 없어 법령만 찾았습니다. 예: /law 민법 제750조"

        result = build_last_result(best_law, article_label, article_text)
        user_id = update.effective_user.id
        recent_results[user_id] = result

        await update.message.reply_text(format_law_result(result))

    except ValueError as e:
        await update.message.reply_text(f"입력 오류: {e}")
    except LawApiError as e:
        await update.message.reply_text(f"법령 API 오류: {e}")
    except requests.RequestException as e:
        await update.message.reply_text(f"네트워크 오류: {e}")
    except Exception as e:
        await update.message.reply_text(f"예상치 못한 오류: {e}")


async def save(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    result = recent_results.get(user_id)

    if not result:
        await update.message.reply_text("저장할 최근 결과가 없습니다. 먼저 /law, /precdetail 또는 /interpretdetail 을 실행하세요.")
        return

    await update.message.reply_text("노션 저장 확인 중")

    try:
        save_result = save_result_to_notion(result)
        page = save_result.get("page", {})
        page_url = page.get("url", "(URL 없음)")
        result_type = result.get("result_type", "law")

        if result_type == "precedent":
            primary_label = f"사건명: {result.get('case_name', result.get('title', ''))}"
            secondary_label = f"사건번호: {result.get('case_number', '')}"
        elif result_type == "interpretation":
            primary_label = f"사건명: {result.get('case_name', result.get('title', ''))}"
            secondary_label = f"사건번호: {result.get('case_number', '')}"
        else:
            primary_label = f"법령명: {result.get('title', '')}"
            secondary_label = f"조문: {result.get('article', '')}"

        if save_result.get("status") == "updated_existing":
            await update.message.reply_text(
                f"[중복 항목 확인]\n"
                f"이미 저장된 항목이라 기존 페이지를 갱신했습니다.\n"
                f"{primary_label}\n"
                f"{secondary_label}\n"
                f"페이지: {page_url}"
            )
            return

        await update.message.reply_text(
            f"[노션 저장 성공]\n"
            f"{primary_label}\n"
            f"{secondary_label}\n"
            f"페이지: {page_url}"
        )
    except Exception as e:
        await update.message.reply_text(f"[노션 저장 실패]\n{str(e)}")


async def notiontest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("노션 테스트 시작")

    try:
        info = get_notion_database_info()
        await update.message.reply_text(f"[노션 연결 성공]\nDB 제목: {info['title']}")
    except Exception as e:
        await update.message.reply_text(f"[노션 연결 실패]\n{str(e)}")


def main():
    if not TOKEN:
        raise ValueError("TELEGRAM_BOT_TOKEN이 비어 있습니다.")
    if not LAW_OC:
        raise ValueError("LAW_OC가 비어 있습니다.")

    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("analyze", analyze))
    app.add_handler(CommandHandler("law", law))
    app.add_handler(CommandHandler("compare", compare))
    app.add_handler(CommandHandler("prec", precedent))
    app.add_handler(CommandHandler("precedent", precedent))
    app.add_handler(CommandHandler("precdetail", precedent_detail))
    app.add_handler(CommandHandler("pdetail", precedent_detail))
    app.add_handler(CommandHandler("save", save))
    app.add_handler(CommandHandler("notiontest", notiontest))
    app.add_handler(CommandHandler("interp", interpret))
    app.add_handler(CommandHandler("interpretdetail", interpret_detail))
    app.add_handler(CommandHandler("idetail", interpret_detail))
    app.run_polling()


if __name__ == "__main__":
    main()
