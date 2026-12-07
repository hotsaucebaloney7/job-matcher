"""Direct ATS Poller for Greenhouse and Lever public JSON job boards."""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import xml.etree.ElementTree as ET

import requests
import yaml
from rich.console import Console
from rich.table import Table

from src.scoring.filters import (
    classify_location,
    evaluate_posting,
    is_excluded_title,
    is_target_title,
    strip_html,
)

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "companies.yaml"
REQUEST_TIMEOUT_SECONDS = 15
USER_AGENT = "JobMatcher/1.0 (+local-personal-job-search)"
WORKDAY_SEARCH_TERMS = ("Data Scientist", "Data Engineer", "Machine Learning")


def load_companies_config(config_path: Path = DEFAULT_CONFIG_PATH) -> Dict[str, List[Dict[str, str]]]:
    """Load Greenhouse, Lever, Ashby, Workday CXS, and XML feed definitions from YAML."""
    if not config_path.exists():
        raise FileNotFoundError(f"Companies configuration file not found: {config_path}")
    with config_path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return {
        "greenhouse": data.get("greenhouse", []) or [],
        "lever": data.get("lever", []) or [],
        "ashby": data.get("ashby", []) or [],
        "workday": data.get("workday", []) or [],
        "xml_feeds": data.get("xml_feeds", []) or [],
    }


def _parse_iso_datetime(value: Optional[str]) -> Optional[datetime]:
    """Parse ISO-8601 timestamp string into a naive UTC datetime for MySQL storage."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except ValueError:
        return None


def _parse_epoch_ms(value: Optional[int]) -> Optional[datetime]:
    """Parse Lever millisecond epoch timestamp into a naive UTC datetime."""
    if not value:
        return None
    try:
        return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc).replace(tzinfo=None)
    except (ValueError, OSError, TypeError):
        return None


def fetch_greenhouse_board(slug: str, company_name: str, session: requests.Session) -> Tuple[List[Dict[str, Any]], int]:
    """Fetch and filter jobs from a public Greenhouse board.

    Returns:
        Tuple of (matched_postings, total_raw_jobs_seen)
    """
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    resp = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    payload = resp.json()
    raw_jobs = payload.get("jobs", []) or []

    matched: List[Dict[str, Any]] = []
    for item in raw_jobs:
        title = (item.get("title") or "").strip()
        loc_obj = item.get("location") or {}
        location_raw = (loc_obj.get("name") or "").strip()
        description_text = strip_html(item.get("content") or "")

        passed, workplace_type, job_hash, _ = evaluate_posting(
            company=company_name,
            title=title,
            location_raw=location_raw,
            description_text=description_text,
        )
        if not passed:
            continue

        date_posted = _parse_iso_datetime(item.get("first_published") or item.get("updated_at"))

        matched.append(
            {
                "job_hash": job_hash,
                "source": "greenhouse",
                "external_id": str(item.get("id")) if item.get("id") is not None else None,
                "company": company_name,
                "title": title,
                "location_raw": location_raw,
                "workplace_type": workplace_type,
                "salary_min": None,
                "salary_max": None,
                "url": item.get("absolute_url") or "",
                "description_text": description_text,
                "date_posted": date_posted,
            }
        )

    return matched, len(raw_jobs)


def fetch_lever_board(slug: str, company_name: str, session: requests.Session) -> Tuple[List[Dict[str, Any]], int]:
    """Fetch and filter jobs from a public Lever board.

    Returns:
        Tuple of (matched_postings, total_raw_jobs_seen)
    """
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    resp = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    raw_jobs = resp.json()
    if not isinstance(raw_jobs, list):
        return [], 0

    matched: List[Dict[str, Any]] = []
    for item in raw_jobs:
        title = (item.get("text") or "").strip()
        categories = item.get("categories") or {}
        all_locations = categories.get("allLocations") or []
        primary_loc = (categories.get("location") or "").strip()
        workplace_hint = (item.get("workplaceType") or "").strip()

        # Combine primary location, allLocations, and workplaceType hint so remote/local tags aren't missed
        loc_parts = [p for p in [primary_loc, ", ".join(all_locations), workplace_hint] if p]
        location_raw = " | ".join(dict.fromkeys(loc_parts))

        desc_plain = item.get("descriptionPlain") or strip_html(item.get("description") or "")
        lists_html = "\n".join(
            f"{lst.get('text', '')}\n{lst.get('content', '')}" for lst in (item.get("lists") or [])
        )
        additional_plain = item.get("additionalPlain") or strip_html(item.get("additional") or "")
        full_description = "\n\n".join(
            part for part in [desc_plain, strip_html(lists_html), additional_plain] if part
        )

        passed, workplace_type, job_hash, _ = evaluate_posting(
            company=company_name,
            title=title,
            location_raw=location_raw,
            description_text=full_description,
        )
        if not passed:
            continue

        salary_range = item.get("salaryRange") or {}
        salary_min = salary_range.get("min")
        salary_max = salary_range.get("max")

        matched.append(
            {
                "job_hash": job_hash,
                "source": "lever",
                "external_id": str(item.get("id")) if item.get("id") is not None else None,
                "company": company_name,
                "title": title,
                "location_raw": location_raw,
                "workplace_type": workplace_type,
                "salary_min": int(salary_min) if isinstance(salary_min, (int, float)) else None,
                "salary_max": int(salary_max) if isinstance(salary_max, (int, float)) else None,
                "url": item.get("hostedUrl") or item.get("applyUrl") or "",
                "description_text": full_description,
                "date_posted": _parse_epoch_ms(item.get("createdAt")),
            }
        )

    return matched, len(raw_jobs)


def fetch_ashby_board(slug: str, company_name: str, session: requests.Session) -> Tuple[List[Dict[str, Any]], int]:
    """Fetch and filter jobs from a public Ashby job board API.

    Endpoint:
        https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true
    """
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"
    resp = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
    resp.raise_for_status()
    payload = resp.json() or {}
    raw_jobs = payload.get("jobs", []) or []

    matched: List[Dict[str, Any]] = []
    for item in raw_jobs:
        if item.get("isListed") is False:
            continue

        title = (item.get("title") or "").strip()
        primary_loc = (item.get("location") or "").strip()
        workplace_type_hint = (item.get("workplaceType") or "").strip()
        is_remote = item.get("isRemote") is True

        secondary_locs = [
            (sec.get("location") or "").strip()
            for sec in (item.get("secondaryLocations") or [])
            if isinstance(sec, dict) and sec.get("location")
        ]
        loc_parts = [p for p in [primary_loc, ", ".join(secondary_locs), workplace_type_hint] if p]
        if (
            is_remote
            and workplace_type_hint.lower() not in ("hybrid", "onsite", "on-site")
            and not any("remote" in p.lower() for p in loc_parts)
        ):
            loc_parts.append("Remote")
        location_raw = " | ".join(dict.fromkeys(loc_parts))

        desc_plain = item.get("descriptionPlain") or strip_html(item.get("descriptionHtml") or "")

        passed, workplace_type, job_hash, _ = evaluate_posting(
            company=company_name,
            title=title,
            location_raw=location_raw,
            description_text=desc_plain,
        )
        if not passed:
            continue

        # Parse optional compensation bounds if annual USD salary is provided
        salary_min: Optional[int] = None
        salary_max: Optional[int] = None
        comp = item.get("compensation") or {}
        for summary_comp in (comp.get("summaryComponents") or []):
            if (summary_comp.get("compensationType") == "Salary") and (
                summary_comp.get("interval") in ("1 YEAR", "YEARLY", "Annual", None)
            ):
                low = summary_comp.get("minValue")
                high = summary_comp.get("maxValue")
                if isinstance(low, (int, float)) and low >= 30000:
                    salary_min = int(low)
                if isinstance(high, (int, float)) and high >= 30000:
                    salary_max = int(high)

        matched.append(
            {
                "job_hash": job_hash,
                "source": "ashby",
                "external_id": str(item.get("id")) if item.get("id") is not None else None,
                "company": company_name,
                "title": title,
                "location_raw": location_raw,
                "workplace_type": workplace_type,
                "salary_min": salary_min,
                "salary_max": salary_max,
                "url": item.get("jobUrl") or item.get("applyUrl") or "",
                "description_text": desc_plain,
                "date_posted": _parse_iso_datetime(item.get("publishedAt")),
            }
        )

    return matched, len(raw_jobs)


def _workday_request_with_backoff(
    session: requests.Session,
    method: str,
    url: str,
    *,
    headers: Dict[str, str],
    json_payload: Optional[Dict[str, Any]] = None,
    max_retries: int = 2,
    base_delay: float = 10.0,
) -> requests.Response:
    """Execute a Workday CXS request with polite exponential backoff on HTTP 429 Too Many Requests."""
    resp: Optional[requests.Response] = None
    for attempt in range(max_retries + 1):
        if method == "POST":
            resp = session.post(url, headers=headers, json=json_payload, timeout=REQUEST_TIMEOUT_SECONDS)
        else:
            resp = session.get(url, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)

        status_code = getattr(resp, "status_code", 200)
        if status_code != 429 or attempt >= max_retries:
            return resp

        retry_after_raw = (getattr(resp, "headers", None) or {}).get("Retry-After")
        delay = base_delay * (2 ** attempt)
        if retry_after_raw:
            try:
                delay = max(2.0, min(float(retry_after_raw), 45.0))
            except (ValueError, TypeError):
                pass
        time.sleep(delay)

    assert resp is not None
    return resp


def fetch_workday_cxs_board(
    tenant: str,
    wd_instance: str,
    site: str,
    company_name: str,
    session: requests.Session,
    search_terms: Sequence[str] = WORKDAY_SEARCH_TERMS,
    page_delay_seconds: float = 0.0,
    detail_delay_seconds: float = 0.0,
    known_url_hashes: Optional[Dict[str, str]] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """Poll an unauthenticated public Workday CXS JSON endpoint (`/wday/cxs/{tenant}/{site}/jobs`).

    Pre-filters listings by title and location (RTP/NC, DMV Corridor, or US-Remote) before fetching
    individual requisition detail JSONs so network traffic stays fast and polite.
    """
    base_cxs = f"https://{tenant}.{wd_instance}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"
    public_base = f"https://{tenant}.{wd_instance}.myworkdayjobs.com/en-US/{site}"
    jobs_url = f"{base_cxs}/jobs"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    seen_paths: Dict[str, Dict[str, Any]] = {}
    total_raw_seen = 0
    successful_terms = 0
    last_exc: Optional[Exception] = None

    for idx, term in enumerate(search_terms):
        if idx > 0 and page_delay_seconds > 0:
            time.sleep(page_delay_seconds)
        payload = {"limit": 20, "offset": 0, "searchText": term}
        try:
            resp = _workday_request_with_backoff(
                session,
                "POST",
                jobs_url,
                headers=headers,
                json_payload=payload,
                max_retries=2 if page_delay_seconds > 0 else 0,
            )
            resp.raise_for_status()
            data = resp.json() or {}
            postings = data.get("jobPostings", []) or []
            total_raw_seen += len(postings)
            successful_terms += 1
            for item in postings:
                ext_path = (item.get("externalPath") or "").strip()
                if ext_path and ext_path not in seen_paths:
                    seen_paths[ext_path] = item
        except Exception as exc:
            last_exc = exc
            # If we already hit a hard 429 after retries, stop hammering this tenant
            if "429" in str(exc):
                break

    if successful_terms == 0 and last_exc is not None:
        raise last_exc

    matched: List[Dict[str, Any]] = []
    detail_fetches = 0
    for ext_path, item in seen_paths.items():
        title = (item.get("title") or "").strip()
        if is_excluded_title(title) or not is_target_title(title):
            continue

        public_url = f"{public_base}{ext_path}"
        if known_url_hashes and public_url in known_url_hashes:
            matched.append(
                {
                    "job_hash": known_url_hashes[public_url],
                    "source": "workday",
                    "company": company_name,
                    "title": title,
                    "url": public_url,
                    "known_cached": True,
                }
            )
            continue

        loc_hint = (item.get("locationsText") or "").strip()
        # If listing already shows a concrete single city/state that fails location filter, skip detail call;
        # if it says "2 Locations" or "Multiple Locations" or passes, inspect the detail payload.
        is_multi_loc = "locations" in loc_hint.lower()
        if loc_hint and not is_multi_loc and classify_location(loc_hint) is None:
            continue

        description_text = ""
        detail_loc = loc_hint
        external_id: Optional[str] = None
        date_posted: Optional[datetime] = None

        bullet_fields = item.get("bulletFields") or []
        if bullet_fields and isinstance(bullet_fields, list):
            external_id = str(bullet_fields[0])[:128]

        try:
            if detail_fetches > 0 and detail_delay_seconds > 0:
                time.sleep(detail_delay_seconds)
            detail_fetches += 1
            det_resp = _workday_request_with_backoff(
                session,
                "GET",
                f"{base_cxs}{ext_path}",
                headers=headers,
                max_retries=2 if detail_delay_seconds > 0 else 0,
            )
            if getattr(det_resp, "status_code", 0) == 200:
                info = (det_resp.json() or {}).get("jobPostingInfo") or {}
                description_text = strip_html(info.get("jobDescription") or "")
                primary_loc = (info.get("location") or "").strip()
                add_locs = info.get("additionalLocations") or []
                add_locs_str = ", ".join(str(x) for x in add_locs if x) if isinstance(add_locs, list) else ""
                loc_parts = [p for p in [primary_loc, add_locs_str, loc_hint] if p]
                if loc_parts:
                    detail_loc = " | ".join(dict.fromkeys(loc_parts))
                if info.get("jobReqId"):
                    external_id = str(info["jobReqId"])[:128]
                date_posted = _parse_iso_datetime(info.get("startDate"))
        except Exception:
            pass

        passed, workplace_type, job_hash, _ = evaluate_posting(
            company=company_name,
            title=title,
            location_raw=detail_loc,
            description_text=description_text,
        )
        if not passed:
            continue

        matched.append(
            {
                "job_hash": job_hash,
                "source": "workday",
                "external_id": external_id or ext_path[-64:],
                "company": company_name,
                "title": title,
                "location_raw": detail_loc[:255],
                "workplace_type": workplace_type,
                "salary_min": None,
                "salary_max": None,
                "url": f"{public_base}{ext_path}",
                "description_text": description_text,
                "date_posted": date_posted,
            }
        )

    return matched, total_raw_seen


def parse_xml_job_feed(
    xml_text: str,
    company_name: str,
    default_location: str = "Remote - US",
) -> Tuple[List[Dict[str, Any]], int]:
    """Parse a compliant RSS `<item>` (including NEOGOV/GovernmentJobs) or XML Sitemap `<url>` feed and apply knockout filters."""
    cleaned_xml = (xml_text or "").lstrip("\ufeff").strip()
    if not cleaned_xml:
        return [], 0

    root = ET.fromstring(cleaned_xml)
    matched: List[Dict[str, Any]] = []
    raw_count = 0

    # Strip XML namespace if present
    def _local_tag(elem: ET.Element) -> str:
        return elem.tag.split("}", 1)[-1].lower()

    for elem in root.iter():
        tag = _local_tag(elem)
        if tag not in ("item", "job", "url"):
            continue

        children = {_local_tag(c): (c.text or "").strip() for c in list(elem)}
        title = children.get("title") or ""
        link = children.get("link") or children.get("loc") or ""
        location_raw = children.get("location") or children.get("city") or default_location
        desc_raw = children.get("description") or children.get("content") or ""
        department = children.get("department") or ""
        pub_date_raw = children.get("pubdate") or ""

        # If a sitemap <url> only has a <loc> URL without a <title>, infer title from URL slug if possible
        if not title and link:
            slug_part = link.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").replace("_", " ")
            title = slug_part

        if not title and not link:
            continue
        raw_count += 1

        description_text = strip_html(desc_raw)
        if department:
            description_text = f"[Department: {department}]\n{description_text}" if description_text else f"[Department: {department}]"

        date_posted: Optional[datetime] = None
        if pub_date_raw:
            try:
                parsed_dt = parsedate_to_datetime(pub_date_raw)
                if parsed_dt.tzinfo is not None:
                    parsed_dt = parsed_dt.astimezone(timezone.utc).replace(tzinfo=None)
                date_posted = parsed_dt
            except Exception:
                date_posted = _parse_iso_datetime(pub_date_raw)

        passed, workplace_type, job_hash, _ = evaluate_posting(
            company=company_name,
            title=title,
            location_raw=location_raw,
            description_text=description_text,
        )
        if not passed:
            continue

        matched.append(
            {
                "job_hash": job_hash,
                "source": "xml_feed",
                "external_id": (children.get("guid") or children.get("reqid") or link[-64:])[:128],
                "company": company_name,
                "title": title,
                "location_raw": location_raw[:255],
                "workplace_type": workplace_type,
                "salary_min": None,
                "salary_max": None,
                "url": link,
                "description_text": description_text,
                "date_posted": date_posted,
            }
        )

    return matched, raw_count


def fetch_smartrecruiters_board(
    slug: str,
    company_name: str,
    session: requests.Session,
    max_pages: int = 3,
) -> Tuple[List[Dict[str, Any]], int]:
    """Fetch public unauthenticated SmartRecruiters JSON postings and fetch full details for target matches."""
    base_url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
    matched: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    raw_total = 0

    for page_idx in range(max_pages):
        offset = page_idx * 100
        resp = session.get(base_url, params={"limit": 100, "offset": offset}, timeout=REQUEST_TIMEOUT_SECONDS)
        resp.raise_for_status()
        payload = resp.json() or {}
        items = payload.get("content") or []
        if not items:
            break
        raw_total += len(items)

        for item in items:
            job_id = str(item.get("id") or "")
            if not job_id or job_id in seen_ids:
                continue
            seen_ids.add(job_id)

            title = (item.get("name") or "").strip()
            if is_excluded_title(title) or not is_target_title(title):
                continue

            loc_obj = item.get("location") or {}
            loc_parts = [
                str(loc_obj.get(k) or "").strip()
                for k in ("city", "region", "country")
                if loc_obj.get(k)
            ]
            if loc_obj.get("remote") is True:
                loc_parts.insert(0, "Remote")
            location_raw = ", ".join(loc_parts)
            if classify_location(location_raw) is None:
                continue

            # Fetch full posting details for description text
            desc_text = ""
            job_url = f"https://jobs.smartrecruiters.com/{slug}/{job_id}"
            try:
                det_resp = session.get(f"{base_url}/{job_id}", timeout=REQUEST_TIMEOUT_SECONDS)
                if det_resp.status_code == 200:
                    det = det_resp.json() or {}
                    sections = ((det.get("jobAd") or {}).get("sections") or {})
                    section_texts = [
                        strip_html(str((sec or {}).get("text") or ""))
                        for sec in sections.values()
                        if isinstance(sec, dict)
                    ]
                    desc_text = "\n".join(t for t in section_texts if t)
                    job_url = det.get("applyUrl") or det.get("postingUrl") or job_url
            except Exception:
                pass

            passed, workplace_type, job_hash, _ = evaluate_posting(
                company=company_name,
                title=title,
                location_raw=location_raw,
                description_text=desc_text,
            )
            if not passed:
                continue

            matched.append(
                {
                    "job_hash": job_hash,
                    "source": "smartrecruiters",
                    "external_id": job_id,
                    "company": company_name,
                    "title": title,
                    "location_raw": location_raw,
                    "workplace_type": workplace_type,
                    "salary_min": None,
                    "salary_max": None,
                    "url": job_url,
                    "description_text": desc_text,
                    "date_posted": _parse_iso_datetime(item.get("releasedDate")),
                }
            )

        if len(items) < 100:
            break
        time.sleep(0.3)

    return matched, raw_total


def fetch_oracle_hcm_board(
    base_url: str,
    site_number: str,
    company_name: str,
    session: requests.Session,
    search_terms: Tuple[str, ...] = ("Data Scientist", "Data Engineer", "Machine Learning", "Quantitative"),
) -> Tuple[List[Dict[str, Any]], int]:
    """Fetch public unauthenticated Oracle Fusion Cloud Recruiting JSON requisitions."""
    endpoint = f"{base_url.rstrip('/')}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    matched: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    raw_total = 0

    for term in search_terms:
        finder = f"findReqs;siteNumber={site_number},keyword={term},limit=25,offset=0"
        resp = session.get(
            endpoint,
            params={"onlyData": "true", "expand": "requisitionList.secondaryLocations", "finder": finder},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        items = (resp.json() or {}).get("items") or []
        req_list = (items[0].get("requisitionList") or []) if items and isinstance(items[0], dict) else []
        raw_total += len(req_list)

        for req in req_list:
            req_id = str(req.get("Id") or "")
            if not req_id or req_id in seen_ids:
                continue
            seen_ids.add(req_id)

            title = (req.get("Title") or "").strip()
            if is_excluded_title(title) or not is_target_title(title):
                continue

            primary_loc = (req.get("PrimaryLocation") or "").strip()
            sec_locs = [
                (loc.get("Name") or "").strip()
                for loc in (req.get("secondaryLocations") or [])
                if isinstance(loc, dict) and loc.get("Name")
            ]
            location_raw = " | ".join(dict.fromkeys([l for l in [primary_loc] + sec_locs if l]))
            if classify_location(location_raw) is None:
                continue

            desc_text = strip_html(
                f"{req.get('ShortDescriptionStr') or ''}\n{req.get('ExternalDescriptionStr') or ''}"
            )
            passed, workplace_type, job_hash, _ = evaluate_posting(
                company=company_name,
                title=title,
                location_raw=location_raw,
                description_text=desc_text,
            )
            if not passed:
                continue

            job_url = f"{base_url.rstrip('/')}/hcmUI/CandidateExperience/en/sites/{site_number}/job/{req_id}"
            matched.append(
                {
                    "job_hash": job_hash,
                    "source": "oracle_hcm",
                    "external_id": req_id,
                    "company": company_name,
                    "title": title,
                    "location_raw": location_raw,
                    "workplace_type": workplace_type,
                    "salary_min": None,
                    "salary_max": None,
                    "url": job_url,
                    "description_text": desc_text,
                    "date_posted": _parse_iso_datetime(req.get("PostedDate")),
                }
            )
        time.sleep(0.3)

    return matched, raw_total


def poll_all_ats(
    config_path: Path = DEFAULT_CONFIG_PATH,
    console: Optional[Console] = None,
    known_workday_urls: Optional[Dict[str, str]] = None,
    enable_workday: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Poll all configured Greenhouse and Lever boards and deduplicate by job_hash.

    Returns:
        Tuple of (deduplicated_matched_jobs, board_stats)
    """
    cfg = load_companies_config(config_path)
    deduped: Dict[str, Dict[str, Any]] = {}
    stats: List[Dict[str, Any]] = []

    with requests.Session() as session:
        session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})

        for entry in cfg.get("greenhouse", []):
            slug = entry["slug"]
            name = entry.get("name", slug)
            try:
                matched, raw_count = fetch_greenhouse_board(slug, name, session)
                for job in matched:
                    deduped.setdefault(job["job_hash"], job)
                stats.append(
                    {"ats": "Greenhouse", "company": name, "raw": raw_count, "matched": len(matched), "status": "OK"}
                )
            except Exception as exc:
                stats.append(
                    {"ats": "Greenhouse", "company": name, "raw": 0, "matched": 0, "status": f"ERROR: {exc}"}
                )
                if console:
                    console.print(f"[yellow]Warning:[/yellow] Failed polling Greenhouse ({name}): {exc}")

        for entry in cfg.get("lever", []):
            slug = entry["slug"]
            name = entry.get("name", slug)
            try:
                matched, raw_count = fetch_lever_board(slug, name, session)
                for job in matched:
                    deduped.setdefault(job["job_hash"], job)
                stats.append(
                    {"ats": "Lever", "company": name, "raw": raw_count, "matched": len(matched), "status": "OK"}
                )
            except Exception as exc:
                stats.append(
                    {"ats": "Lever", "company": name, "raw": 0, "matched": 0, "status": f"ERROR: {exc}"}
                )
                if console:
                    console.print(f"[yellow]Warning:[/yellow] Failed polling Lever ({name}): {exc}")

        for entry in cfg.get("ashby", []):
            slug = entry["slug"]
            name = entry.get("name", slug)
            try:
                matched, raw_count = fetch_ashby_board(slug, name, session)
                for job in matched:
                    deduped.setdefault(job["job_hash"], job)
                stats.append(
                    {"ats": "Ashby", "company": name, "raw": raw_count, "matched": len(matched), "status": "OK"}
                )
            except Exception as exc:
                stats.append(
                    {"ats": "Ashby", "company": name, "raw": 0, "matched": 0, "status": f"ERROR: {exc}"}
                )
                if console:
                    console.print(f"[yellow]Warning:[/yellow] Failed polling Ashby ({name}): {exc}")

        # Workday CXS endpoints (*.myworkdayjobs.com) currently return HTTP 429 with Cloudflare
        # `Cf-Mitigated: challenge` to automated HTTP clients; disabled by default so runs stay clean
        # while JSearch/Adzuna/Jooble cover those employers compliantly.
        if enable_workday:
            for wd_idx, entry in enumerate(cfg.get("workday", [])):
                if wd_idx > 0:
                    time.sleep(3.0)
                name = entry.get("name", entry.get("tenant", "Workday"))
                tenant = entry["tenant"]
                wd_instance = entry.get("wd_instance", "wd5")
                site = entry["site"]
                try:
                    matched, raw_count = fetch_workday_cxs_board(
                        tenant=tenant,
                        wd_instance=wd_instance,
                        site=site,
                        company_name=name,
                        session=session,
                        page_delay_seconds=1.2,
                        detail_delay_seconds=0.6,
                        known_url_hashes=known_workday_urls,
                    )
                    for job in matched:
                        deduped.setdefault(job["job_hash"], job)
                    stats.append(
                        {"ats": "Workday", "company": name, "raw": raw_count, "matched": len(matched), "status": "OK"}
                    )
                except Exception as exc:
                    stats.append(
                        {"ats": "Workday", "company": name, "raw": 0, "matched": 0, "status": f"ERROR: {exc}"}
                    )
                    if console:
                        console.print(f"[yellow]Warning:[/yellow] Failed polling Workday ({name}): {exc}")
                    if "429" in str(exc):
                        time.sleep(15.0)
        elif cfg.get("workday") and console:
            console.print(
                "[dim]Workday CXS: Paused (Cloudflare anti-bot challenge active); "
                "Workday primes covered via JSearch & Adzuna.[/dim]"
            )

        for entry in cfg.get("smartrecruiters", []):
            slug = entry["slug"]
            name = entry.get("name", slug)
            try:
                matched, raw_count = fetch_smartrecruiters_board(slug, name, session)
                for job in matched:
                    deduped.setdefault(job["job_hash"], job)
                stats.append(
                    {"ats": "SmartRecruiters", "company": name, "raw": raw_count, "matched": len(matched), "status": "OK"}
                )
            except Exception as exc:
                stats.append(
                    {"ats": "SmartRecruiters", "company": name, "raw": 0, "matched": 0, "status": f"ERROR: {exc}"}
                )
                if console:
                    console.print(f"[yellow]Warning:[/yellow] Failed polling SmartRecruiters ({name}): {exc}")

        for entry in cfg.get("oracle_hcm", []):
            name = entry.get("name", "Oracle HCM")
            base_url = entry.get("base_url", "")
            site_number = entry.get("site_number", "CX_1")
            if not base_url:
                continue
            try:
                matched, raw_count = fetch_oracle_hcm_board(base_url, site_number, name, session)
                for job in matched:
                    deduped.setdefault(job["job_hash"], job)
                stats.append(
                    {"ats": "Oracle HCM", "company": name, "raw": raw_count, "matched": len(matched), "status": "OK"}
                )
            except Exception as exc:
                stats.append(
                    {"ats": "Oracle HCM", "company": name, "raw": 0, "matched": 0, "status": f"ERROR: {exc}"}
                )
                if console:
                    console.print(f"[yellow]Warning:[/yellow] Failed polling Oracle HCM ({name}): {exc}")

        for entry in cfg.get("xml_feeds", []):
            name = entry.get("name", "XML Feed")
            feed_url = entry.get("url", "")
            default_loc = entry.get("default_location", "Remote - US")
            if not feed_url:
                continue
            try:
                resp = session.get(feed_url, timeout=REQUEST_TIMEOUT_SECONDS)
                resp.raise_for_status()
                xml_payload = resp.content.decode("utf-8-sig", errors="replace") if getattr(resp, "content", None) else resp.text
                matched, raw_count = parse_xml_job_feed(xml_payload, company_name=name, default_location=default_loc)
                for job in matched:
                    deduped.setdefault(job["job_hash"], job)
                stats.append(
                    {"ats": "XML Feed", "company": name, "raw": raw_count, "matched": len(matched), "status": "OK"}
                )
            except Exception as exc:
                stats.append(
                    {"ats": "XML Feed", "company": name, "raw": 0, "matched": 0, "status": f"ERROR: {exc}"}
                )
                if console:
                    console.print(f"[yellow]Warning:[/yellow] Failed polling XML Feed ({name}): {exc}")

    return list(deduped.values()), stats


def main() -> None:
    """CLI entrypoint to verify live ATS job fetching and knockout filtering."""
    console = Console()
    console.print("[bold cyan]Stage 1: Polling Greenhouse & Lever ATS feeds...[/bold cyan]")

    jobs, stats = poll_all_ats(console=console)

    board_table = Table(title="ATS Board Poll Summary", show_lines=False)
    board_table.add_column("ATS", style="cyan")
    board_table.add_column("Company", style="bold")
    board_table.add_column("Total Postings", justify="right")
    board_table.add_column("Passed Filters", justify="right", style="green")
    board_table.add_column("Status")

    total_raw = 0
    for s in stats:
        total_raw += s["raw"]
        board_table.add_row(s["ats"], s["company"], str(s["raw"]), str(s["matched"]), s["status"])

    console.print(board_table)
    console.print(
        f"\n[bold green]Total Raw Postings Scanned:[/bold green] {total_raw} | "
        f"[bold green]Unique Target Matches (Remote US / Local RTP):[/bold green] {len(jobs)}\n"
    )

    if jobs:
        match_table = Table(title="Filtered Target Postings (Preview)", show_lines=True)
        match_table.add_column("Company", style="bold cyan", no_wrap=True)
        match_table.add_column("Title", style="white")
        match_table.add_column("Mode", justify="center")
        match_table.add_column("Location", style="dim")
        match_table.add_column("Hash (prefix)", style="magenta", no_wrap=True)

        for job in jobs[:25]:
            badge = (
                "[green][REMOTE][/green]"
                if job["workplace_type"] == "Remote"
                else f"[yellow][{job['workplace_type'].upper()}][/yellow]"
            )
            match_table.add_row(
                job["company"],
                job["title"],
                badge,
                job["location_raw"] or "",
                job["job_hash"][:10],
            )
        console.print(match_table)


if __name__ == "__main__":
    main()
