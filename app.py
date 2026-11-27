import datetime
import io
import json
import re
import time
from urllib.parse import quote, urlparse

from bs4 import BeautifulSoup
import cloudscraper
from curl_cffi import requests as cffi_requests
from google import genai
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import (
    HRFlowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
import requests
import streamlit as st
import tldextract

# --- 1. SECURE API CONFIGURATION KEYS ---
AHREFS_API_KEY = st.secrets.get("AHREFS_API_KEY", "")
GEMINI_API_KEY = st.secrets.get("GEMINI_API_KEY", "")
GROQ_API_KEY = st.secrets.get("GROQ_API_KEY", "")
SCRAPERANT_KEY = st.secrets.get("SCRAPERANT_KEY", "")

# ClickUp Configuration
CLICKUP_API_TOKEN = st.secrets.get("CLICKUP_API_TOKEN", "")
CLICKUP_TEAM_ID = st.secrets.get("CLICKUP_TEAM_ID", "90152316361")
CLICKUP_SPACE_ID = st.secrets.get("CLICKUP_SPACE_ID", "901510491615")

# Optional explicit field IDs (falls back to matching by field name automatically)
CLICKUP_PUBLISHED_URL_FIELD_ID = st.secrets.get(
    "CLICKUP_CUSTOM_URL_FIELD_ID", "f06c29f4-d964-4719-a37d-b283ef19f48b"
)
CLICKUP_TARGET_URL_FIELD_ID = st.secrets.get("CLICKUP_TARGET_URL_FIELD_ID", "")
CLICKUP_ANCHOR_FIELD_ID = st.secrets.get("CLICKUP_ANCHOR_FIELD_ID", "")

CLICKUP_HEADERS = {
    "Authorization": CLICKUP_API_TOKEN,
    "Content-Type": "application/json",
}

gemini_client = (
    genai.Client(
        api_key=GEMINI_API_KEY,
        http_options={"timeout": 20000},
    )
    if GEMINI_API_KEY
    else None
)


# --- 2. URL, ANCHOR & CLICKUP HELPERS ---
def normalize_domain(url: str) -> str:
  """Extracts registered root domain (e.g. 'sub.example.co.uk' -> 'example.co.uk')."""
  if not url:
    return ""
  ext = tldextract.extract(url)
  if ext.domain and ext.suffix:
    return f"{ext.domain}.{ext.suffix}".lower()
  netloc = urlparse(url).netloc.lower()
  return netloc[4:] if netloc.startswith("www.") else netloc


def normalize_url(url: str) -> str:
  """Normalizes URL by stripping trailing slashes, whitespace, and lowercasing."""
  if not url:
    return ""
  return url.strip().rstrip("/").lower()


def parse_anchor_options(raw_anchor: str) -> list[str]:
  """Splits ClickUp anchor text into clean options when multiple anchors are provided."""
  if not raw_anchor:
    return []
  # Split on newlines, pipes, slashes with spaces, commas, or " or "
  parts = re.split(r"[\n|,]+|\s+/\s+|\s+or\s+", str(raw_anchor), flags=re.IGNORECASE)
  cleaned = []
  for p in parts:
    # Strip surrounding quotes or bullet markers
    item = p.strip().strip("\"'•-*").strip()
    if item:
      cleaned.append(item)
  return cleaned


def extract_clickup_task_info(task_input: str) -> tuple[str | None, bool]:
  """Parses a ClickUp task URL or raw ID. Returns (task_id, is_custom_id)."""
  raw = task_input.strip().split("?")[0].rstrip("/")
  if not raw:
    return None, False

  # Matches https://app.clickup.com/t/{team_id}/{CUSTOM-ID}
  custom_match = re.search(r"app\.clickup\.com/t/\d+/([A-Za-z0-9_-]+)$", raw)
  if custom_match:
    return custom_match.group(1), True

  # Matches https://app.clickup.com/t/{task_id}
  std_match = re.search(r"app\.clickup\.com/t/([A-Za-z0-9]+)$", raw)
  if std_match:
    return std_match.group(1), False

  # Fallback if user pasted just the ID directly
  if "-" in raw and "/" not in raw:
    return raw, True
  if "/" not in raw:
    return raw, False

  return None, False


def _extract_cf_string(cf: dict) -> str:
  """Extracts clean string/URL value from any ClickUp custom field object."""
  val = cf.get("value")
  if val is None:
    return ""
  if isinstance(val, dict):
    return str(val.get("url") or val.get("value") or "").strip()
  if isinstance(val, list):
    return ", ".join(str(v) for v in val if v).strip()
  return str(val).strip()


def fetch_clickup_task_details(task_url_or_id: str) -> dict:
  """Fetches single ClickUp task and extracts Published URL, Target URL, Folder (Brand), and Anchor Text."""
  if not CLICKUP_API_TOKEN:
    return {"error": "CLICKUP_API_TOKEN is missing in secrets."}

  task_id, is_custom_id = extract_clickup_task_info(task_url_or_id)
  if not task_id:
    return {"error": "Invalid ClickUp Task URL format."}

  api_url = f"https://api.clickup.com/api/v2/task/{task_id}"
  params = {}
  if is_custom_id and CLICKUP_TEAM_ID:
    params = {"custom_task_ids": "true", "team_id": CLICKUP_TEAM_ID}

  try:
    resp = requests.get(
        api_url, headers=CLICKUP_HEADERS, params=params, timeout=15
    )
    if resp.status_code != 200:
      return {
          "error": f"ClickUp API Error ({resp.status_code}): {resp.text}"
      }
    task = resp.json()
  except Exception as e:
    return {"error": f"ClickUp Request Exception: {e}"}

  folder_info = task.get("folder", {})
  brand_name = folder_info.get("name", "").strip()
  folder_id = folder_info.get("id", "N/A")

  published_url = ""
  target_url = ""
  raw_anchor = ""

  for cf in task.get("custom_fields", []):
    cf_id = cf.get("id", "")
    cf_name = cf.get("name", "").strip().lower()
    val = _extract_cf_string(cf)
    if not val:
      continue

    if cf_id == CLICKUP_PUBLISHED_URL_FIELD_ID or cf_name in [
        "published url",
        "live url",
        "live page url",
    ]:
      published_url = val
    elif (
        (CLICKUP_TARGET_URL_FIELD_ID and cf_id == CLICKUP_TARGET_URL_FIELD_ID)
        or cf_name in ["target url", "client url", "landing page", "destination url"]
    ):
      target_url = val
    elif (
        (CLICKUP_ANCHOR_FIELD_ID and cf_id == CLICKUP_ANCHOR_FIELD_ID)
        or "anchor" in cf_name
    ):
      raw_anchor = val

  return {
      "error": None,
      "task_id": task.get("custom_id") or task.get("id"),
      "task_name": task.get("name", "Untitled Task"),
      "task_url": task.get("url", task_url_or_id),
      "folder_id": folder_id,
      "brand_name": brand_name,
      "published_url": published_url,
      "target_url": target_url,
      "raw_anchor": raw_anchor,
      "anchor_options": parse_anchor_options(raw_anchor),
  }


@st.cache_data(ttl=300)
def fetch_clickup_database(space_id: str, custom_url_field_id: str):
  """Crawls Space strictly via Folder hierarchy for duplicate checking."""
  if not CLICKUP_API_TOKEN:
    return []

  records = []
  folders_url = f"https://api.clickup.com/api/v2/space/{space_id}/folder?archived=false"
  try:
    f_resp = requests.get(folders_url, headers=CLICKUP_HEADERS, timeout=15)
    if f_resp.status_code != 200:
      st.error(
          f"ClickUp Folder Fetch Error ({f_resp.status_code}): {f_resp.text}"
      )
      return []
    folders = f_resp.json().get("folders", [])
  except Exception as e:
    st.error(f"Exception fetching ClickUp folders: {e}")
    return []

  for folder in folders:
    folder_id = folder.get("id")
    folder_name = folder.get("name", "").strip()
    if not folder_name:
      continue

    for lst in folder.get("lists", []):
      list_id = lst.get("id")
      page = 0
      while True:
        tasks_url = f"https://api.clickup.com/api/v2/list/{list_id}/task"
        params = {"include_closed": "true", "subtasks": "true", "page": page}
        try:
          t_resp = requests.get(
              tasks_url, headers=CLICKUP_HEADERS, params=params, timeout=15
          )
          if t_resp.status_code != 200:
            break
          tasks = t_resp.json().get("tasks", [])
          if not tasks:
            break

          for task in tasks:
            pub_url = None
            for cf in task.get("custom_fields", []):
              if cf.get("id") == custom_url_field_id:
                pub_url = _extract_cf_string(cf)
                break

            if pub_url:
              task_identifier = task.get("custom_id") or task.get("id")
              records.append({
                  "task_id": task_identifier,
                  "task_name": task.get("name", "Untitled Task"),
                  "task_url": task.get(
                      "url", f"https://app.clickup.com/t/{task_identifier}"
                  ),
                  "folder_id": folder_id,
                  "client_folder": folder_name,
                  "client_key": folder_name.lower(),
                  "raw_url": pub_url,
                  "normalized_url": normalize_url(pub_url),
                  "domain": normalize_domain(pub_url),
              })

          page += 1
          if page > 50:
            break
        except Exception:
          break

  return records


def validate_clickup_duplicates(page_url: str, records: list):
  """Scopes duplicate checks to the specific client folder owning the task."""
  target_norm_url = normalize_url(page_url)
  target_domain = normalize_domain(page_url)

  matching_url_records = [
      r for r in records if r["normalized_url"] == target_norm_url
  ]

  if not matching_url_records:
    return {
        "is_passed": False,
        "is_url_valid": False,
        "is_domain_valid": False,
        "url_count": 0,
        "domain_count": 0,
        "detected_client": "Not Found in ClickUp",
        "detected_folder_id": "N/A",
        "target_domain": target_domain,
        "client_url_matches": [],
        "same_client_domain_matches": [],
    }

  primary_task = matching_url_records[0]
  detected_client_folder = primary_task["client_folder"]
  detected_folder_id = primary_task.get("folder_id", "N/A")
  client_key = primary_task["client_key"]

  client_url_matches = [
      r for r in matching_url_records if r["client_key"] == client_key
  ]
  url_count = len(client_url_matches)

  same_client_domain_matches = [
      r
      for r in records
      if r["domain"] == target_domain and r["client_key"] == client_key
  ]
  domain_count = len(same_client_domain_matches)

  is_url_valid = url_count == 1
  is_domain_valid = domain_count == 1

  return {
      "is_passed": is_url_valid and is_domain_valid,
      "is_url_valid": is_url_valid,
      "is_domain_valid": is_domain_valid,
      "url_count": url_count,
      "domain_count": domain_count,
      "detected_client": detected_client_folder,
      "detected_folder_id": detected_folder_id,
      "target_domain": target_domain,
      "client_url_matches": client_url_matches,
      "same_client_domain_matches": same_client_domain_matches,
  }


# --- 3. CORE BACKEND HELPERS & SCRAPERS ---
def fetch_url_content(url):
  """Multi-stage scraper pipeline."""
  if SCRAPERANT_KEY:
    try:
      encoded_url = quote(url, safe="")
      api_endpoint = (
          f"https://api.scrapingant.com/v2/general"
          f"?x-api-key={SCRAPERANT_KEY}"
          f"&url={encoded_url}"
          f"&browser=true"
      )
      ant_response = requests.get(api_endpoint, timeout=60)
      if ant_response.status_code == 200:
        return ant_response
      elif ant_response.status_code in [401, 403]:
        st.error(
            "❌ **ScrapingAnt API Error:** Invalid API Key or out of credits."
        )
    except Exception:
      pass

  headers = {
      "User-Agent": (
          "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML,"
          " like Gecko) Chrome/124.0.0.0 Safari/537.36"
      ),
      "Accept": (
          "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
      ),
      "Accept-Language": "en-US,en;q=0.9",
  }
  try:
    response = cffi_requests.get(
        url,
        impersonate="chrome124",
        headers=headers,
        timeout=10,
        allow_redirects=True,
    )
    if response.status_code == 200:
      return response
  except Exception:
    pass

  try:
    scraper = cloudscraper.create_scraper(
        browser={"browser": "chrome", "platform": "windows", "desktop": True}
    )
    cs_response = scraper.get(url, timeout=12)
    if cs_response.status_code == 200:
      return cs_response
  except Exception:
    pass

  try:
    jina_url = f"https://r.jina.ai/{url}"
    jina_res = requests.get(jina_url, timeout=15)
    if jina_res.status_code == 200:
      return jina_res
  except Exception:
    pass

  return None


def extract_page_summary_text(url: str, max_words: int = 350) -> str:
  """Fetches title, meta description, H1, and intro body text from a URL (used to infer Target URL topic)."""
  resp = fetch_url_content(url)
  if not resp or resp.status_code != 200:
    return f"URL: {url} (Could not scrape target landing page directly; infer from URL slug and domain)."

  soup = BeautifulSoup(resp.text, "html.parser")
  title = soup.title.get_text(strip=True) if soup.title else ""
  meta_desc = ""
  meta_tag = soup.find("meta", attrs={"name": "description"})
  if meta_tag:
    meta_desc = meta_tag.get("content", "").strip()
  h1 = soup.find("h1").get_text(strip=True) if soup.find("h1") else ""

  for tag in soup(["script", "style", "nav", "footer", "header"]):
    tag.decompose()
  body_words = " ".join(soup.get_text(separator=" ").split()[:max_words])

  return (
      f"URL: {url}\n"
      f"Title: {title}\n"
      f"Meta Description: {meta_desc}\n"
      f"H1: {h1}\n"
      f"Content Excerpt: {body_words}"
  )


def get_domain_from_url(url):
  """Extracts the root domain from any URL string."""
  try:
    parsed_domain = urlparse(url).netloc
    if parsed_domain.startswith("www."):
      parsed_domain = parsed_domain[4:]
    return parsed_domain
  except Exception:
    return None


def check_link_and_tags(
    page_url: str,
    target_url: str,
    anchor_options: list[str],
    brand_name: str,
):
  """Local Scraper: Audits redirects, UGC indicators, listicle position, and multi-anchor backlink tags."""
  results = {
      "link_found": False,
      "anchor_matches": False,
      "matched_anchor": "",
      "found_anchor_text": "",
      "is_follow": True,
      "rel_tags": [],
      "brand_mentioned": False,
      "is_indexable": True,
      "is_ugc": False,
      "ugc_reason": "",
      "ugc_ai_verified": False,
      "ugc_ai_explanation": "",
      "link_context_snippet": "",
      "is_redirecting": False,
      "final_destination_url": page_url,
      "listicle_top_3_pass": "N/A",
      "html_content": "",
      "error": None,
  }

  response = fetch_url_content(page_url)
  if not response:
    results["error"] = (
        "Network Failure: Unable to connect to target domain across all"
        " scrapers."
    )
    return results

  if response.status_code != 200:
    results["error"] = f"Scrape Error: Status Code {response.status_code}"
    return results

  results["html_content"] = response.text

  if hasattr(response, "history") and len(response.history) > 0:
    results["is_redirecting"] = True
    results["final_destination_url"] = response.url

  soup = BeautifulSoup(response.text, "html.parser")
  page_text = soup.get_text().lower()

  if brand_name and brand_name.lower() in page_text:
    results["brand_mentioned"] = True

  robots_meta = soup.find("meta", attrs={"name": "robots"})
  if robots_meta and "noindex" in robots_meta.get("content", "").lower():
    results["is_indexable"] = False

  ugc_containers = soup.find_all(["div", "section", "ul", "ol"], class_=True)
  ugc_classes = {
      "comment-list",
      "comment-body",
      "comments-area",
      "forum-table",
      "vbulletin",
      "disqus_thread",
      "bbpress-forums",
  }
  ugc_text_patterns = [
      "leave a comment",
      "post a comment",
      "reply to this",
      "anonymous user",
  ]

  for element in ugc_containers:
    element_classes = set(" ".join(element.get("class", [])).lower().split())
    matched_classes = element_classes.intersection(ugc_classes)
    if matched_classes:
      results["is_ugc"] = True
      results["ugc_reason"] = (
          f"UGC markup container detected ({', '.join(matched_classes)})."
      )
      break

  if not results["is_ugc"] and any(
      phrase in page_text for phrase in ugc_text_patterns
  ):
    results["is_ugc"] = True
    results["ugc_reason"] = "User-Generated comment text patterns observed."

  target_clean = normalize_url(target_url)
  clean_options = [opt.strip().lower() for opt in anchor_options if opt.strip()]

  links = soup.find_all("a", href=True)
  for link in links:
    href_norm = normalize_url(link["href"])
    if target_clean and target_clean in href_norm:
      results["link_found"] = True
      actual_text = " ".join(link.get_text().split())
      results["found_anchor_text"] = actual_text
      actual_lower = actual_text.lower()

      for opt in anchor_options:
        if opt.strip().lower() in actual_lower:
          results["anchor_matches"] = True
          results["matched_anchor"] = opt.strip()
          break

      rel = link.get("rel", [])
      if isinstance(rel, str):
        rel = rel.split()
      results["rel_tags"] = rel

      if any(tag in ["nofollow", "sponsored", "ugc"] for tag in rel):
        results["is_follow"] = False

      parent_node = link.find_parent(["p", "li", "div", "article", "section"])
      if parent_node:
        ancestors = [
            f"{p.name}(class={p.get('class')}, id={p.get('id')})"
            for p in link.parents
            if p.name in ["article", "section", "div", "main", "aside", "footer"]
        ][:4]
        snippet_text = " ".join(parent_node.get_text().split())[:600]
        results["link_context_snippet"] = (
            f"DOM Ancestry: {' > '.join(ancestors)}\n"
            f"Anchor HTML: {str(link)}\n"
            f"Surrounding Paragraph Text: {snippet_text}"
        )
      else:
        results["link_context_snippet"] = f"Anchor HTML: {str(link)}"
      break

  page_title = soup.title.text.lower() if soup.title else ""
  listicle_triggers = [
      "best",
      "top",
      "tools",
      "ways",
      "apps",
      "platforms",
      "services",
  ]
  is_listicle = any(char.isdigit() for char in page_title) and any(
      w in page_title for w in listicle_triggers
  )

  if is_listicle and brand_name:
    headings = [
        h.text.strip().lower() for h in soup.find_all(["h1", "h2", "h3"])
    ][:3]
    brand_in_top_3 = any(brand_name.lower() in heading for heading in headings)
    results["listicle_top_3_pass"] = "PASS" if brand_in_top_3 else "FAIL"

  return results


# --- 4. AI RELEVANCY, AUTO-TOPIC INFERENCE & UGC DOUBLE-CHECKER ---
def _call_groq_relevancy_fallback(prompt: str) -> dict:
  """Secondary AI provider fallback via Groq's OpenAI-compatible Chat Completions API."""
  if not GROQ_API_KEY:
    raise RuntimeError("GROQ_API_KEY is not configured in secrets.")

  groq_url = "https://api.groq.com/openai/v1/chat/completions"
  headers = {
      "Authorization": f"Bearer {GROQ_API_KEY}",
      "Content-Type": "application/json",
  }

  system_instruction = (
      "You are an expert SEO Quality Assurance Auditor. Respond ONLY with a valid"
      " JSON object containing exactly seven keys: 'inferred_target_niche'"
      " (concise string), 'inferred_business_topic' (concise string),"
      " 'niche_pass' ('PASS' or 'FAIL'), 'topic_pass' ('PASS' or 'FAIL'),"
      " 'reason' (string), 'is_actual_ugc' (boolean: true ONLY if the backlink"
      " itself is placed inside a user comment, forum post, or unmoderated"
      " profile; false if it is inside the main editorial article body even if"
      " a comment box exists elsewhere on the page), and 'ugc_audit_reason'"
      " (concise string explaining where the link sits)."
  )

  groq_models = ["llama-3.3-70b-versatile", "openai/gpt-oss-120b"]
  last_groq_error = ""

  for model_name in groq_models:
    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": prompt},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.1,
    }
    try:
      resp = requests.post(
          groq_url, headers=headers, json=payload, timeout=20
      )
      if resp.status_code == 200:
        content = resp.json()["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        niche_val = str(parsed.get("niche_pass", "FAIL")).upper()
        topic_val = str(parsed.get("topic_pass", "FAIL")).upper()
        return {
            "inferred_target_niche": str(
                parsed.get("inferred_target_niche", "General")
            ),
            "inferred_business_topic": str(
                parsed.get("inferred_business_topic", "General")
            ),
            "niche_pass": niche_val if niche_val in ["PASS", "FAIL"] else "FAIL",
            "topic_pass": topic_val if topic_val in ["PASS", "FAIL"] else "FAIL",
            "reason": (
                f"[Evaluated via Groq Fallback: {model_name}]"
                f" {parsed.get('reason', 'No reason provided.')}"
            ),
            "is_actual_ugc": bool(parsed.get("is_actual_ugc", False)),
            "ugc_audit_reason": str(
                parsed.get("ugc_audit_reason", "Verified by Groq AI.")
            ),
        }
      else:
        last_groq_error = f"HTTP {resp.status_code}: {resp.text}"
    except Exception as e:
      last_groq_error = str(e)

  raise RuntimeError(f"Groq fallback failed: {last_groq_error}")


def analyze_relevancy_and_ugc_with_ai(
    page_url: str,
    page_html: str,
    target_url: str,
    target_page_summary: str,
    brand_name: str,
    anchor_options: list[str],
    qa_results: dict,
    manual_niche: str = "",
    manual_topic: str = "",
):
  """Infers Target Niche (from Published URL + Anchor Text) and Business Topic (from Target URL),
  then evaluates alignment and double-checks UGC placement.
  """
  default_ugc = qa_results.get("is_ugc", False)
  default_ugc_reason = qa_results.get("ugc_reason", "")

  if not gemini_client and not GROQ_API_KEY:
    return {
        "inferred_target_niche": manual_niche or "Error",
        "inferred_business_topic": manual_topic or "Error",
        "niche_pass": "Error",
        "topic_pass": "Error",
        "reason": "Both GEMINI_API_KEY and GROQ_API_KEY are missing.",
        "is_actual_ugc": default_ugc,
        "ugc_audit_reason": default_ugc_reason,
    }
  if not page_html:
    return {
        "inferred_target_niche": manual_niche or "Error",
        "inferred_business_topic": manual_topic or "Error",
        "niche_pass": "Error",
        "topic_pass": "Error",
        "reason": "No HTML content was retrieved from Published URL.",
        "is_actual_ugc": default_ugc,
        "ugc_audit_reason": default_ugc_reason,
    }

  soup = BeautifulSoup(page_html, "html.parser")
  for script in soup(["script", "style", "nav", "footer", "header"]):
    script.decompose()

  pure_text = soup.get_text(separator=" ")
  truncated_text = " ".join(pure_text.split()[:1500])

  link_snippet = qa_results.get(
      "link_context_snippet", "Target link node was not isolated in DOM."
  )
  dom_ugc_flag = (
      f"Flagged ({default_ugc_reason})" if default_ugc else "Clean (No UGC DOM flags)"
  )
  anchors_str = ", ".join(anchor_options) if anchor_options else "Not specified"

  niche_instruction = (
      f"Use provided Target Niche: '{manual_niche}'."
      if manual_niche
      else (
          f"Infer 'inferred_target_niche' (2-5 words) from the Published URL ({page_url}), "
          f"its article context, and the expected anchor text ({anchors_str})."
      )
  )
  topic_instruction = (
      f"Use provided Client Business Topic: '{manual_topic}'."
      if manual_topic
      else (
          f"Infer 'inferred_business_topic' (2-6 words) describing the core product/service "
          f"of brand '{brand_name}' from the Client Target URL & Landing Page excerpt below."
      )
  )

  prompt = f"""
    You are an expert SEO Quality Assurance Auditor. Analyze this backlink placement to:
    (A) Extract the Target Niche and Client Business Topic,
    (B) Evaluate contextual relevancy, and
    (C) Verify whether the backlink placement is genuine editorial content or User-Generated Content (UGC).

    --- CLIENT & ANCHOR INPUTS ---
    Customer Brand Name: {brand_name}
    Published URL: {page_url}
    Expected Anchor Text Options: {anchors_str}
    {niche_instruction}
    {topic_instruction}

    --- CLIENT TARGET URL LANDING PAGE EXCERPT ---
    {target_page_summary}

    --- BACKLINK PLACEMENT CONTEXT ON PUBLISHED PAGE ---
    Automated DOM Scraper UGC Status: {dom_ugc_flag}
    {link_snippet}

    --- PUBLISHED PAGE CONTENT (TRUNCATED) ---
    \"\"\"{truncated_text}\"\"\"

    Evaluate & Return JSON:
    1. 'inferred_target_niche': The publisher/anchor niche (2-5 words).
    2. 'inferred_business_topic': The client's core product/topic from their Target URL (2-6 words).
    3. 'niche_pass': 'PASS' if the published page is contextually relevant or adjacent to the inferred/provided target niche, else 'FAIL'.
    4. 'topic_pass': 'PASS' if the published article's theme makes semantic sense to reference the client's core product/topic, else 'FAIL'.
    5. 'reason': Concise explanation justifying both niche and topic verdicts.
    6. 'is_actual_ugc': Set to TRUE ONLY if the target backlink itself sits inside a reader comment, forum thread, or unmoderated user profile. Set to FALSE if placed inside the main editorial article body or listicle (even if a comment box exists at the bottom of the template).
    7. 'ugc_audit_reason': Brief explanation of where the link sits in the DOM.
    """

  gemini_error = "Gemini API Key not configured."

  if gemini_client:
    candidate_models = [
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    ]
    for model_id in candidate_models:
      try:
        response = gemini_client.models.generate_content(
            model=model_id,
            contents=prompt,
            config=genai.types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema={
                    "type": "OBJECT",
                    "properties": {
                        "inferred_target_niche": {"type": "STRING"},
                        "inferred_business_topic": {"type": "STRING"},
                        "niche_pass": {"type": "STRING", "enum": ["PASS", "FAIL"]},
                        "topic_pass": {"type": "STRING", "enum": ["PASS", "FAIL"]},
                        "reason": {"type": "STRING"},
                        "is_actual_ugc": {"type": "BOOLEAN"},
                        "ugc_audit_reason": {"type": "STRING"},
                    },
                    "required": [
                        "inferred_target_niche",
                        "inferred_business_topic",
                        "niche_pass",
                        "topic_pass",
                        "reason",
                        "is_actual_ugc",
                        "ugc_audit_reason",
                    ],
                },
                temperature=0.1,
            ),
        )
        result = json.loads(response.text)
        result["reason"] = f"[Evaluated via Gemini: {model_id}] {result['reason']}"
        result["ugc_audit_reason"] = (
            f"[{model_id}] {result['ugc_audit_reason']}"
        )
        return result
      except Exception as e:
        gemini_error = str(e)
        continue

  if GROQ_API_KEY:
    try:
      return _call_groq_relevancy_fallback(prompt)
    except Exception as groq_err:
      return {
          "inferred_target_niche": manual_niche or "Error",
          "inferred_business_topic": manual_topic or "Error",
          "niche_pass": "Error",
          "topic_pass": "Error",
          "reason": (
              f"Primary (Gemini) failed: {gemini_error} | Secondary (Groq)"
              f" failed: {groq_err}"
          ),
          "is_actual_ugc": default_ugc,
          "ugc_audit_reason": default_ugc_reason,
      }

  return {
      "inferred_target_niche": manual_niche or "Error",
      "inferred_business_topic": manual_topic or "Error",
      "niche_pass": "Error",
      "topic_pass": "Error",
      "reason": f"Gemini Exception (and no GROQ_API_KEY set): {gemini_error}",
      "is_actual_ugc": default_ugc,
      "ugc_audit_reason": default_ugc_reason,
  }


# --- 5. ADVANCED AHREFS SITEWIDE ENGINE ---
def fetch_advanced_ahrefs_data(target_url):
  domain = get_domain_from_url(target_url)
  results = {"dr": "N/A", "traffic_history": None, "keywords": [], "error": ""}

  if not domain:
    results["error"] = "Invalid target domain format."
    return results
  if not AHREFS_API_KEY:
    results["error"] = "Ahrefs API key configuration is missing."
    return results

  headers = {
      "Authorization": f"Bearer {AHREFS_API_KEY}",
      "Accept": "application/json",
  }
  today = datetime.date.today()
  yesterday_str = (today - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
  six_months_ago = (today - datetime.timedelta(days=180)).strftime("%Y-%m-%d")

  try:
    res = requests.get(
        "https://api.ahrefs.com/v3/site-explorer/domain-rating",
        headers=headers,
        params={"target": domain, "date": yesterday_str, "output": "json"},
        timeout=10,
    )
    if res.status_code == 200:
      results["dr"] = res.json().get("domain_rating", {}).get(
          "domain_rating", "N/A"
      )
  except Exception:
    pass

  time.sleep(1.0)

  try:
    res = requests.get(
        "https://api.ahrefs.com/v3/site-explorer/metrics-history",
        headers=headers,
        params={
            "target": domain,
            "mode": "subdomains",
            "date_from": six_months_ago,
            "date_to": yesterday_str,
            "history_grouping": "monthly",
            "output": "json",
        },
        timeout=10,
    )
    if res.status_code == 200:
      raw = res.json().get("metrics", [])
      results["traffic_history"] = sorted(raw, key=lambda x: x.get("date", ""))
  except Exception:
    pass

  return results


# --- 6. PDF REPORT GENERATOR ENGINE ---
def generate_pdf_report(
    clickup_task_url,
    page_url,
    target_url,
    brand_name,
    anchor_display,
    client_name,
    folder_id,
    clickup_check,
    qa_results,
    ahrefs_results,
    ai_relevancy,
):
  """Generates a downloadable PDF report summarizing all 4 audit sections."""
  buffer = io.BytesIO()
  doc = SimpleDocTemplate(
      buffer,
      pagesize=letter,
      rightMargin=36,
      leftMargin=36,
      topMargin=36,
      bottomMargin=36,
  )
  styles = getSampleStyleSheet()

  title_style = ParagraphStyle(
      "ReportTitle",
      parent=styles["Heading1"],
      fontSize=20,
      leading=24,
      textColor=colors.HexColor("#1E293B"),
  )
  subtitle_style = ParagraphStyle(
      "ReportSubtitle",
      parent=styles["Normal"],
      fontSize=10,
      leading=14,
      textColor=colors.HexColor("#64748B"),
  )
  heading_style = ParagraphStyle(
      "SectionHeading",
      parent=styles["Heading2"],
      fontSize=13,
      leading=16,
      textColor=colors.HexColor("#0F172A"),
      spaceBefore=12,
      spaceAfter=6,
  )
  body_style = ParagraphStyle(
      "BodyTextCustom",
      parent=styles["Normal"],
      fontSize=9,
      leading=12,
      textColor=colors.HexColor("#334155"),
  )
  badge_pass = ParagraphStyle(
      "PassBadge",
      parent=body_style,
      textColor=colors.HexColor("#166534"),
      fontName="Helvetica-Bold",
  )
  badge_fail = ParagraphStyle(
      "FailBadge",
      parent=body_style,
      textColor=colors.HexColor("#991B1B"),
      fontName="Helvetica-Bold",
  )

  elements = []

  elements.append(Paragraph("<b>MADX Link Building QA Audit</b>", title_style))
  elements.append(
      Paragraph(
          "Generated on:"
          f" {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} UTC",
          subtitle_style,
      )
  )
  elements.append(Spacer(1, 10))
  elements.append(
      HRFlowable(
          width="100%",
          thickness=1,
          color=colors.HexColor("#CBD5E1"),
          spaceAfter=15,
      )
  )

  # Section 1: Specs & Summary
  elements.append(
      Paragraph(
          "1. Audit Input Specifications & High-Level Summary", heading_style
      )
  )
  spec_data = [
      [
          Paragraph("<b>ClickUp Task URL:</b>", body_style),
          Paragraph(clickup_task_url, body_style),
      ],
      [
          Paragraph("<b>Client Folder / Brand:</b>", body_style),
          Paragraph(f"{client_name} (ID: {folder_id})", body_style),
      ],
      [
          Paragraph("<b>Live Page URL:</b>", body_style),
          Paragraph(page_url, body_style),
      ],
      [
          Paragraph("<b>Target Landing URL:</b>", body_style),
          Paragraph(target_url, body_style),
      ],
      [
          Paragraph("<b>Expected Anchor(s):</b>", body_style),
          Paragraph(anchor_display or "N/A", body_style),
      ],
      [
          Paragraph("<b>Inferred Niche / Topic:</b>", body_style),
          Paragraph(
              f"{ai_relevancy.get('inferred_target_niche', 'N/A')} / "
              f"{ai_relevancy.get('inferred_business_topic', 'N/A')}",
              body_style,
          ),
      ],
  ]
  spec_table = Table(spec_data, colWidths=[160, 380])
  spec_table.setStyle(
      TableStyle([
          ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
          ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E2E8F0")),
          ("PADDING", (0, 0), (-1, -1), 5),
      ])
  )
  elements.append(spec_table)
  elements.append(Spacer(1, 10))

  summary_metrics = [
      [
          Paragraph("<b>ClickUp Uniqueness</b>", body_style),
          Paragraph("<b>Domain Rating</b>", body_style),
          Paragraph("<b>Crawler Index Status</b>", body_style),
      ],
      [
          Paragraph(
              "PASS (Unique)"
              if clickup_check.get("is_passed")
              else "FAIL (Validation Error)",
              badge_pass if clickup_check.get("is_passed") else badge_fail,
          ),
          Paragraph(f"DR {ahrefs_results.get('dr', 'N/A')}", body_style),
          Paragraph(
              "PASS (Indexable)"
              if qa_results.get("is_indexable")
              else "FAIL (NoIndex)",
              badge_pass if qa_results.get("is_indexable") else badge_fail,
          ),
      ],
  ]
  summary_table = Table(summary_metrics, colWidths=[180, 180, 180])
  summary_table.setStyle(
      TableStyle([
          ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
          ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
          ("ALIGN", (0, 0), (-1, -1), "CENTER"),
          ("PADDING", (0, 0), (-1, -1), 6),
      ])
  )
  elements.append(summary_table)
  elements.append(Spacer(1, 15))

  # Section 2: ClickUp Conflict Verification
  elements.append(
      Paragraph("2. ClickUp Database Uniqueness Audit", heading_style)
  )
  url_status_label = "PASS" if clickup_check["is_url_valid"] else "FAIL"
  if clickup_check["url_count"] == 0:
    url_detail_text = (
        "Not found in ClickUp Published URL field (0 occurrences)."
    )
  elif clickup_check["url_count"] == 1:
    url_detail_text = (
        f"Verified: Exists exactly once in folder '{client_name}'."
    )
  else:
    url_detail_text = (
        f"Duplicate Conflict: Found {clickup_check['url_count']} times inside"
        f" folder '{client_name}'."
    )

  domain_status_label = "PASS" if clickup_check["is_domain_valid"] else "FAIL"
  if clickup_check["domain_count"] == 0:
    domain_detail_text = (
        f"Domain '{clickup_check['target_domain']}' not found under"
        f" {client_name} (0 occurrences)."
    )
  elif clickup_check["domain_count"] == 1:
    domain_detail_text = (
        f"Verified: Domain '{clickup_check['target_domain']}' is unique for"
        f" folder '{client_name}'."
    )
  else:
    domain_detail_text = (
        f"Duplicate Conflict: Domain '{clickup_check['target_domain']}' appears"
        f" {clickup_check['domain_count']} times under folder '{client_name}'."
    )

  clickup_rows = [
      ["Check Criterion", "Status", "Details / Diagnostics"],
      [f"Folder URL Count ({client_name})", url_status_label, url_detail_text],
      [
          f"Folder Domain Count ({client_name})",
          domain_status_label,
          domain_detail_text,
      ],
  ]

  clickup_table_data = []
  for row in clickup_rows:
    status_p = (
        Paragraph(
            f"<b>{row[1]}</b>",
            badge_pass if row[1] == "PASS" else badge_fail,
        )
        if row[1] in ["PASS", "FAIL"]
        else Paragraph(f"<b>{row[1]}</b>", body_style)
    )
    clickup_table_data.append(
        [Paragraph(row[0], body_style), status_p, Paragraph(row[2], body_style)]
    )

  clickup_table = Table(clickup_table_data, colWidths=[160, 80, 300])
  clickup_table.setStyle(
      TableStyle([
          ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
          ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
          ("PADDING", (0, 0), (-1, -1), 5),
      ])
  )
  elements.append(clickup_table)
  elements.append(Spacer(1, 15))

  # Section 3: Technical Compliance
  elements.append(
      Paragraph("3. Technical Placement & Compliance Audit", heading_style)
  )
  tech_checks = [
      ["Check Item", "Status", "Details / Diagnostics"],
      [
          "Redirect Inspection",
          "WARNING" if qa_results.get("is_redirecting") else "PASS",
          f"Destination: {qa_results.get('final_destination_url')}",
      ],
      [
          "UGC Structural Check",
          "FAIL" if qa_results.get("is_ugc") else "PASS",
          qa_results.get("ugc_reason") or "Clean article layout.",
      ],
      [
          "Backlink Node Check",
          "PASS" if qa_results.get("link_found") else "FAIL",
          (
              "Target link source anchor discovered."
              if qa_results.get("link_found")
              else "Target link missing from HTML source."
          ),
      ],
      [
          "Anchor Text Alignment",
          "PASS" if qa_results.get("anchor_matches") else "FAIL",
          f"Expected: '{anchor_display}' | Found: '{qa_results.get('found_anchor_text', 'N/A')}'",
      ],
      [
          "Link Follow Attribution",
          "PASS" if qa_results.get("is_follow") else "RESTRICTED",
          f"Rel attributes: {qa_results.get('rel_tags')}"
          if qa_results.get("rel_tags")
          else "DoFollow",
      ],
  ]

  tech_table_data = []
  for row in tech_checks:
    status_p = (
        Paragraph(
            f"<b>{row[1]}</b>",
            badge_pass if row[1] == "PASS" else badge_fail,
        )
        if row[1] in ["PASS", "FAIL", "WARNING", "RESTRICTED"]
        else Paragraph(f"<b>{row[1]}</b>", body_style)
    )
    tech_table_data.append(
        [Paragraph(row[0], body_style), status_p, Paragraph(row[2], body_style)]
    )

  tech_table = Table(tech_table_data, colWidths=[150, 90, 300])
  tech_table.setStyle(
      TableStyle([
          ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
          ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
          ("PADDING", (0, 0), (-1, -1), 5),
      ])
  )
  elements.append(tech_table)
  elements.append(Spacer(1, 15))

  # Section 4: Semantic AI
  elements.append(
      Paragraph(
          "4. Semantic AI Relevancy Audit (AI Evaluation)", heading_style
      )
  )
  ai_data = [
      [
          Paragraph("<b>Niche Relevancy:</b>", body_style),
          Paragraph(
              f"{ai_relevancy.get('niche_pass', 'N/A')} ({ai_relevancy.get('inferred_target_niche', 'N/A')})",
              badge_pass
              if ai_relevancy.get("niche_pass") == "PASS"
              else badge_fail,
          ),
      ],
      [
          Paragraph("<b>Topic Alignment:</b>", body_style),
          Paragraph(
              f"{ai_relevancy.get('topic_pass', 'N/A')} ({ai_relevancy.get('inferred_business_topic', 'N/A')})",
              badge_pass
              if ai_relevancy.get("topic_pass") == "PASS"
              else badge_fail,
          ),
      ],
      [
          Paragraph("<b>AI Reason Log:</b>", body_style),
          Paragraph(ai_relevancy.get("reason", "N/A"), body_style),
      ],
  ]
  ai_table = Table(ai_data, colWidths=[120, 420])
  ai_table.setStyle(
      TableStyle([
          ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
          ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E2E8F0")),
          ("PADDING", (0, 0), (-1, -1), 6),
      ])
  )
  elements.append(ai_table)

  doc.build(elements)
  buffer.seek(0)
  return buffer


# --- 7. STREAMLIT FRONT-END DASHBOARD UI ---
st.set_page_config(
    page_title="MADX Link Building QA", page_icon="🔗", layout="wide"
)

head_col1, head_col2 = st.columns([4, 1])
with head_col1:
  st.title("🔗 MADX Link Building QA")
with head_col2:
  st.write("")
  if st.button("🔄 Refresh ClickUp Cache", use_container_width=True):
    fetch_clickup_database.clear()
    st.toast("ClickUp database cache refreshed!", icon="🧹")

with st.spinner(
    "Syncing ClickUp Workspace (traversing client folders & custom fields)..."
):
  clickup_records = fetch_clickup_database(
      CLICKUP_SPACE_ID, CLICKUP_PUBLISHED_URL_FIELD_ID
  )

with st.form("qa_form"):
  st.subheader("📋 ClickUp Task Input")
  st.caption(
      "💡 *Paste the ClickUp task link below. Published URL, Target URL, Client"
      " Brand (Folder), Anchor Text(s), Niche, and Product Topic are fetched"
      " automatically.*"
  )

  clickup_task_link = st.text_input(
      "ClickUp Task Link",
      placeholder="https://app.clickup.com/t/8694abcde or https://app.clickup.com/t/90152316361/TASK-123",
  )

  with st.expander("⚙️ Optional Manual Overrides (Leave blank to auto-detect)"):
    ov_col1, ov_col2 = st.columns(2)
    with ov_col1:
      override_niche = st.text_input(
          "Manual Target Niche / Industry",
          placeholder="Auto-inferred from Published URL & Anchor Text",
      )
    with ov_col2:
      override_topic = st.text_input(
          "Manual Client Business Topic / Core Product",
          placeholder="Auto-inferred from Target URL",
      )

  submitted = st.form_submit_button(
      "Execute Full System QA Audit", use_container_width=True
  )


# --- 8. UNIFIED FORM SUBMISSION & ALL-IN-ONE REPORT VIEW ---
if submitted:
  if not clickup_task_link.strip():
    st.error("❌ Form Incomplete: Please paste a ClickUp Task Link.")
  else:
    # STEP 0: Fetch Task Fields from ClickUp
    with st.spinner("Fetching task fields & client folder from ClickUp..."):
      task_data = fetch_clickup_task_details(clickup_task_link)

    if task_data.get("error"):
      st.error(f"❌ ClickUp Task Fetch Failed: {task_data['error']}")
      st.stop()

    page_url = task_data["published_url"]
    target_url = task_data["target_url"]
    brand_name = task_data["brand_name"]
    anchor_options = task_data["anchor_options"]
    anchor_display = (
        " | ".join(anchor_options)
        if anchor_options
        else task_data["raw_anchor"]
    )

    if not page_url or not target_url:
      st.error(
          "❌ Missing Custom Fields in ClickUp Task: Ensure both **Published"
          f" URL** (`{page_url or 'Empty'}`) and **Target URL**"
          f" (`{target_url or 'Empty'}`) are filled out in ClickUp."
      )
      st.stop()

    # STEP 1: ClickUp Database Conflict Check
    with st.spinner(
        "Step 1/4: Auditing folder-level URL & domain uniqueness in ClickUp..."
    ):
      clickup_check = validate_clickup_duplicates(page_url, clickup_records)
      detected_client = (
          brand_name
          if brand_name
          else clickup_check["detected_client"]
      )
      detected_folder_id = (
          task_data["folder_id"]
          if task_data["folder_id"] != "N/A"
          else clickup_check["detected_folder_id"]
      )

    # STEP 2: Live HTML Scrape & Target Landing Page Scrape
    with st.spinner(
        "Step 2/4: Scraping live published page & client target landing page..."
    ):
      qa_results = check_link_and_tags(
          page_url, target_url, anchor_options, brand_name
      )
      target_page_summary = extract_page_summary_text(target_url)

    # STEP 3: Ahrefs Metrics
    with st.spinner(
        "Step 3/4: Fetching sitewide authority metrics from Ahrefs v3..."
    ):
      ahrefs_results = fetch_advanced_ahrefs_data(page_url)

    # STEP 4: Semantic AI Relevancy, Niche/Topic Inference & UGC Double-Check
    with st.spinner(
        "Step 4/4: Inferring niche/topic & verifying relevancy/UGC (Gemini /"
        " Groq)..."
    ):
      ai_relevancy = analyze_relevancy_and_ugc_with_ai(
          page_url=page_url,
          page_html=qa_results.get("html_content", ""),
          target_url=target_url,
          target_page_summary=target_page_summary,
          brand_name=brand_name,
          anchor_options=anchor_options,
          qa_results=qa_results,
          manual_niche=override_niche.strip(),
          manual_topic=override_topic.strip(),
      )

      if qa_results["is_ugc"] and ai_relevancy.get("niche_pass") != "Error":
        if not ai_relevancy.get("is_actual_ugc", True):
          qa_results["is_ugc"] = False
          qa_results["ugc_ai_verified"] = True
          qa_results["ugc_reason"] = (
              "DOM comment markup detected on page, but AI verified backlink is"
              f" placed in main editorial content ({ai_relevancy.get('ugc_audit_reason', '')})."
          )
        else:
          qa_results["ugc_ai_verified"] = True
          qa_results["ugc_reason"] = (
              f"{qa_results['ugc_reason']} — AI Confirmed:"
              f" {ai_relevancy.get('ugc_audit_reason', '')}"
          )

    inferred_niche = ai_relevancy.get("inferred_target_niche", "N/A")
    inferred_topic = ai_relevancy.get("inferred_business_topic", "N/A")

    st.markdown("---")
    st.subheader("📊 Full System QA Verification Report")

    if qa_results["error"]:
      st.error(f"System Blocked: {qa_results['error']}")

    # =========================================================================
    # SECTION 1: Audit Input Specifications & High-Level Summary
    # =========================================================================
    with st.container(border=True):
      st.markdown("### 1️⃣ Audit Input Specifications & High-Level Summary")

      sm1, sm2, sm3, sm4 = st.columns(4)
      with sm1:
        dupe_val = (
            "PASS (Unique)"
            if clickup_check["is_passed"]
            else "FAIL (Validation Error)"
        )
        st.metric(label="ClickUp Uniqueness", value=dupe_val)
      with sm2:
        st.metric(label="Domain Rating", value=f"DR {ahrefs_results['dr']}")
      with sm3:
        status = "Indexable" if qa_results["is_indexable"] else "NoIndex ❌"
        st.metric(label="Crawler Index Status", value=status)
      with sm4:
        brand_status = "Found" if qa_results["brand_mentioned"] else "Missing"
        st.metric(label="Brand Placement", value=brand_status)

      st.markdown("#### Auto-Extracted ClickUp & AI Context")
      spec_col1, spec_col2 = st.columns(2)
      with spec_col1:
        st.markdown(
            f"**ClickUp Task:** [{task_data['task_name']}]({task_data['task_url']})"
        )
        st.markdown(
            f"**Client Brand (Folder):** `{detected_client}` (Folder ID:"
            f" `{detected_folder_id}`)"
        )
        st.markdown(f"**Live Page URL:** [{page_url}]({page_url})")
        st.markdown(f"**Target Landing URL:** [{target_url}]({target_url})")
      with spec_col2:
        st.markdown(
            f"**Expected Anchor Text(s):** `{anchor_display or 'N/A'}`"
        )
        st.markdown(
            f"**Inferred Target Niche:** `{inferred_niche}`"
        )
        st.markdown(
            f"**Inferred Business Topic:** `{inferred_topic}`"
        )

    # =========================================================================
    # SECTION 2: ClickUp Database Uniqueness Audit
    # =========================================================================
    with st.container(border=True):
      st.markdown("### 2️⃣ ClickUp Database Uniqueness Audit")

      if clickup_check["is_passed"]:
        st.success(
            "✅ **Verified Unique Placement!**  \n"
            f"- **Client Folder:** `{detected_client}` (Folder ID:"
            f" `{detected_folder_id}`)  \n"
            "- **Published URL:** Appears **exactly once** in this folder.  \n"
            f"- **Domain:** `{clickup_check['target_domain']}` is unique for"
            " this client folder."
        )
        matched_task = clickup_check["client_url_matches"][0]
        st.markdown(
            f"- **Active Task:** [{matched_task['task_name']}]({matched_task['task_url']})"
            f" | **Folder:** `{matched_task['client_folder']}` (`{matched_task['folder_id']}`)"
        )
      else:
        if clickup_check["url_count"] == 0:
          st.warning(
              "⚠️ **Missing ClickUp Record:** This URL was not found in the"
              " ClickUp `Published URL` field cache (0 occurrences). Try"
              " clicking **Refresh ClickUp Cache** if it was just added."
          )
        elif clickup_check["url_count"] > 1:
          st.error(
              "🚨 **Duplicate Published URL in Client Folder!**  \n"
              f"Expected 1 record in folder **{detected_client}** (ID:"
              f" `{detected_folder_id}`), but found"
              f" **{clickup_check['url_count']}** entries:"
          )
          for match in clickup_check["client_url_matches"]:
            st.markdown(
                f"- **Task:** [{match['task_name']}]({match['task_url']}) |"
                f" **Folder:** `{match['client_folder']}` (`{match['folder_id']}`)"
            )

        if clickup_check["domain_count"] > 1:
          st.error(
              "⚠️ **Client Domain Conflict:** Root domain"
              f" `{clickup_check['target_domain']}` appears"
              f" **{clickup_check['domain_count']}** times in folder"
              f" **{detected_client}**:"
          )
          for match in clickup_check["same_client_domain_matches"]:
            st.markdown(
                f"- **Task:** [{match['task_name']}]({match['task_url']}) |"
                f" **Live URL:** `{match['raw_url']}`"
            )

    # =========================================================================
    # SECTION 3: Technical Placement & Compliance Audit
    # =========================================================================
    with st.container(border=True):
      st.markdown("### 3️⃣ Technical Placement & Compliance Audit")

      tcol1, tcol2 = st.columns(2)
      with tcol1:
        st.markdown("**Page Level Integrity**")
        if qa_results["is_redirecting"]:
          st.warning(
              "⚠️ **Redirect Alert:** Destination resolved at:"
              f" `{qa_results['final_destination_url']}`"
          )
        else:
          st.success("✅ **Redirect Check:** Clean direct destination.")

        if qa_results["is_ugc"]:
          st.error(f"❌ **UGC Risk Confirmed:** {qa_results['ugc_reason']}")
        elif qa_results.get("ugc_ai_verified"):
          st.success(
              "✅ **Layout Check (AI Double-Checked):**"
              f" {qa_results['ugc_reason']}"
          )
        else:
          st.success("✅ **Layout Check:** Editorial article layout verified.")

        if qa_results["is_indexable"]:
          st.success("✅ **Meta Robots:** Page is indexable by crawlers.")
        else:
          st.error("❌ **Meta Robots:** `noindex` tag detected!")

      with tcol2:
        st.markdown("**Backlink & Node Verification**")
        if qa_results["link_found"]:
          st.success("✅ **Anchor Node Found:** Target backlink present in DOM.")
          if qa_results["anchor_matches"]:
            st.success(
                f"✅ **Anchor String:** Matched option `'{qa_results['matched_anchor']}'`"
                f" (Live text: `'{qa_results['found_anchor_text']}'`)"
            )
          else:
            st.warning(
                "⚠️ **Anchor String Discrepancy:** Expected one of"
                f" `{anchor_options}`, but found"
                f" `'{qa_results['found_anchor_text']}'`."
            )

          if qa_results["is_follow"]:
            st.success("✅ **Attribution:** DoFollow link verified.")
          else:
            st.error(
                "❌ **Link Restricted:** Rel attributes:"
                f" `{qa_results['rel_tags']}`"
            )
        else:
          st.error(
              "❌ **Backlink Missing:** Target destination string was not"
              " found."
          )

      if ahrefs_results["traffic_history"]:
        st.markdown("#### 📈 Sitewide Authority Organic Trend (Ahrefs)")
        dates = [i.get("date") for i in ahrefs_results["traffic_history"]]
        traffic = [
            i.get("org_traffic", 0) for i in ahrefs_results["traffic_history"]
        ]
        st.line_chart(data=dict(zip(dates, traffic)))

    # =========================================================================
    # SECTION 4: Semantic AI Relevancy Audit
    # =========================================================================
    with st.container(border=True):
      st.markdown("### 4️⃣ Semantic AI Relevancy Audit (AI Evaluation)")

      r_col1, r_col2 = st.columns(2)
      with r_col1:
        if ai_relevancy.get("niche_pass") == "PASS":
          st.success(f"✅ **Niche Relevancy:** PASS ({inferred_niche})")
        else:
          st.error(f"❌ **Niche Relevancy:** FAIL ({inferred_niche})")

      with r_col2:
        if ai_relevancy.get("topic_pass") == "PASS":
          st.success(f"✅ **Topic Alignment:** PASS ({inferred_topic})")
        else:
          st.error(f"❌ **Topic Alignment:** FAIL ({inferred_topic})")

      st.info(f"🤖 **AI Auditor Reasoning Log:**\n\n{ai_relevancy['reason']}")

    # --- DOWNLOAD REPORT BUTTON ---
    st.markdown("---")
    st.subheader("📥 Export Complete Audit Report")

    pdf_buffer = generate_pdf_report(
        clickup_task_url=task_data["task_url"],
        page_url=page_url,
        target_url=target_url,
        brand_name=brand_name,
        anchor_display=anchor_display,
        client_name=detected_client,
        folder_id=detected_folder_id,
        clickup_check=clickup_check,
        qa_results=qa_results,
        ahrefs_results=ahrefs_results,
        ai_relevancy=ai_relevancy,
    )

    st.download_button(
        label="📄 Download Full QA Audit Report (PDF)",
        data=pdf_buffer,
        file_name=f"Backlink_QA_Report_{normalize_domain(page_url)}.pdf",
        mime="application/pdf",
        use_container_width=True,
    )
