import os
import re
import json
import time
import threading
from datetime import datetime, timezone
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import pandas as pd
import streamlit as st
from dotenv import load_dotenv

try:
    from dateutil import parser as dateparser
except Exception:
    dateparser = None

_HERE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_HERE, ".env"))
load_dotenv()
API_KEY = (os.getenv("TINYFISH_API_KEY") or "").strip().strip('"').strip("'")
HEAD = {"X-API-Key": API_KEY, "Content-Type": "application/json"}

SEARCH_URL = "https://api.search.tinyfish.ai"
FETCH_URL = "https://api.fetch.tinyfish.ai"
AGENT_BASE = "https://agent.tinyfish.ai"


@st.cache_resource
def _get_cache():
    return {}


_CACHE = _get_cache()
_LOCK = threading.Lock()


def _cache_get(k):
    with _LOCK:
        return _CACHE.get(k)


def _cache_put(k, v):
    with _LOCK:
        _CACHE[k] = v


def _ok(data):
    return {"ok": True, "data": data, "error": None}


def _fail(msg):
    return {"ok": False, "data": None, "error": str(msg)}


def _call(method, url, timeout, retries=1, **kw):
    last = "unknown error"
    for attempt in range(retries + 1):
        try:
            r = requests.request(method, url, headers=HEAD, timeout=timeout, **kw)
            if r.status_code >= 500 and attempt < retries:
                time.sleep(2)
                continue
            if r.status_code >= 400:
                return _fail(f"HTTP {r.status_code}: {r.text[:200]}")
            try:
                return _ok(r.json())
            except ValueError:
                return _fail("response was not valid JSON")
        except (requests.Timeout, requests.ConnectionError) as e:
            last = f"network: {e}"
            if attempt < retries:
                time.sleep(2)
                continue
        except Exception as e:
            return _fail(e)
    return _fail(last)


def tf_search(query):
    key = "s:" + query
    hit = _cache_get(key)
    if hit:
        return hit
    res = _call("GET", SEARCH_URL, 30, retries=1, params={"query": query})
    if res["ok"]:
        _cache_put(key, res)
    return res


def tf_fetch(url):
    key = "f:" + url
    hit = _cache_get(key)
    if hit:
        return hit
    res = _call("POST", FETCH_URL, 45, retries=1, json={"urls": [url]})
    if res["ok"]:
        _cache_put(key, res)
    return res


def tf_agent(url, goal, max_wait=150):
    key = "a:" + url
    hit = _cache_get(key)
    if hit:
        return hit

    start = _call("POST", f"{AGENT_BASE}/v1/automation/run-async", 30, retries=0,
                  json={"url": url, "goal": goal})
    if not start["ok"]:
        if any(c in str(start["error"]) for c in ("HTTP 404", "HTTP 405")):
            res = _call("POST", f"{AGENT_BASE}/v1/automation/run", max_wait, retries=0,
                        json={"url": url, "goal": goal})
            if res["ok"]:
                _cache_put(key, res)
            return res
        return start

    d = start["data"] if isinstance(start["data"], dict) else {}
    run_id = d.get("run_id") or d.get("id")
    if not run_id:
        return _fail(f"no run_id in response: {str(d)[:200]}")

    t0 = time.time()
    while time.time() - t0 < max_wait:
        time.sleep(4)
        r = _call("GET", f"{AGENT_BASE}/v1/runs/{run_id}", 20, retries=1)
        if not r["ok"]:
            return r
        data = r["data"] if isinstance(r["data"], dict) else {}
        if isinstance(data.get("run"), dict):
            data = data["run"]
        status = str(data.get("status", "")).upper()
        if status in ("COMPLETED", "SUCCEEDED", "SUCCESS"):
            res = _ok(data)
            _cache_put(key, res)
            return res
        if status in ("FAILED", "CANCELLED", "ERROR", "TIMEOUT"):
            return _fail(f"run {status}: {str(data.get('error') or '')[:200]}")
    _call("POST", f"{AGENT_BASE}/v1/runs/{run_id}/cancel", 15, retries=0)
    return _fail(f"timed out after {max_wait}s (reported, not faked)")


SKIP_DOMAINS = ["youtube.com", "facebook.com", "instagram.com", "twitter.com", "x.com",
                "reddit.com", "quora.com", "pinterest.com", "wikipedia.org"]
ATS = ["greenhouse.io", "lever.co", "myworkdayjobs.com", "smartrecruiters.com",
       "ashbyhq.com", "workable.com", "icims.com", "jobvite.com", "breezy.hr"]
PLATFORMS = ["linkedin.com", "internshala.com", "indeed.com", "naukri.com", "glassdoor.",
             "unstop.com", "wellfound.com", "foundit.in", "letsintern.com", "ziprecruiter.com"]
RANK = {"employer ATS": 0, "possible official site": 1, "job platform": 2}
CLOSED_PHRASES = ["no longer accepting", "position has been filled", "this job has expired",
                  "job is no longer available", "applications are closed", "applications closed",
                  "this position is closed", "no longer available", "posting has expired",
                  "position is no longer open"]


def source_type(url):
    d = urlparse(url).netloc.lower()
    if any(a in d for a in ATS):
        return "employer ATS"
    if any(p in d for p in PLATFORMS):
        return "job platform"
    return "possible official site"


def parse_search(data):
    found, seen = [], set()

    def walk(x):
        if isinstance(x, dict):
            u = x.get("url") or x.get("link") or x.get("href")
            if isinstance(u, str) and u.startswith("http") and u not in seen:
                seen.add(u)
                found.append({"url": u, "title": str(x.get("title") or x.get("name") or "")})
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(data)
    return found


def collect_text(x):
    parts = []

    def walk(v):
        if isinstance(v, str):
            parts.append(v)
        elif isinstance(v, dict):
            for i in v.values():
                walk(i)
        elif isinstance(v, list):
            for i in v:
                walk(i)

    walk(x)
    return " ".join(parts)


def extract_json(s):
    s = s.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.M).strip()
    try:
        return json.loads(s)
    except Exception:
        pass
    m = re.search(r"(\[.*\]|\{.*\})", s, re.S)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:
            return None
    return None


def flatten_postings(x):
    out = []
    if isinstance(x, list):
        for i in x:
            out += flatten_postings(i)
    elif isinstance(x, dict):
        if "role_title" in x or "company" in x or x.get("blocked") is not None:
            out.append(x)
        else:
            for v in x.values():
                out += flatten_postings(v)
    return out


def parse_agent(data):
    res = data.get("result") if isinstance(data, dict) else None
    if isinstance(res, str):
        res = extract_json(res)
    return flatten_postings(res)


NS = "not stated"


def val(p, key):
    v = p.get(key)
    if v is None:
        return NS
    s = str(v).strip()
    if s.lower() in ("", "null", "none", "n/a", "na", "not stated", "not specified", "unknown"):
        return NS
    return s


def skills_list(p):
    s = p.get("skills_required")
    if isinstance(s, str):
        s = [x for x in re.split(r"[,;/\n]", s) if x.strip()]
    if not isinstance(s, list):
        return []
    return [str(x).strip() for x in s if str(x).strip()]


def norm_deadline(raw):
    if raw == NS:
        return NS
    if "rolling" in raw.lower():
        return "rolling"
    if dateparser:
        try:
            return dateparser.parse(raw, dayfirst=True).date().isoformat()
        except Exception:
            pass
    return raw


def has_word(text, term):
    return re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text) is not None


def score(p, skills_in, roles, loc):
    mine = [s.strip().lower() for s in skills_in.split(",") if s.strip()]
    text = collect_text(p).lower()
    matched = sorted({s for s in mine if has_word(text, s)})
    req = [s.lower() for s in skills_list(p)]
    missing = sorted({r for r in req if not any(m in r or r in m for m in mine)})
    skill_pts = 60 * len(matched) / max(len(mine), 1)

    title = val(p, "role_title").lower()
    role_pts = 0
    for r in roles:
        r = r.strip().lower()
        if not r:
            continue
        if r in title:
            role_pts = 25
            break
        words = [w for w in r.split() if len(w) > 3]
        if any(w in title for w in words):
            role_pts = max(role_pts, 12)

    where = (val(p, "location") + " " + val(p, "work_mode")).lower()
    loc_pts = 15 if (loc and (loc.lower() in where or "remote" in where)) else 0

    total = round(skill_pts + role_pts + loc_pts)
    why = (f"{len(matched)}/{len(mine)} of your skills appear in the posting "
           f"({', '.join(matched) or 'none'}); role match: {'strong' if role_pts == 25 else 'partial' if role_pts else 'no'}; "
           f"location match: {'yes' if loc_pts else 'no'}")
    return total, matched, missing, why


GOAL = (
    "Read this page. If it is a single internship posting, return ONE JSON object. If it is a careers or job "
    "listing page, return a JSON array of up to 3 of the most relevant INTERNSHIP postings (open each one if needed). "
    "Each object must have exactly these keys: is_internship (true/false), company, role_title, location, "
    "work_mode (on-site/hybrid/remote), duration, stipend, eligibility, skills_required (list of strings), "
    "deadline, apply_url, page_says_closed (true/false), blocked (true/false), blocked_reason. "
    "Copy eligibility wording exactly as written on the page. Use the exact string 'not stated' for anything the "
    "page does not show. NEVER guess or invent any value. If the page needs a login or shows a CAPTCHA, do not try "
    "to get around it: return a single object with blocked=true and blocked_reason. Do not apply or submit anything."
)


def interleave(cands):
    buckets = {0: [], 1: [], 2: []}
    for c in cands:
        buckets[RANK[source_type(c["url"])]].append(c)
    out = []
    while any(buckets.values()):
        for k in (0, 1, 2):
            if buckets[k]:
                out.append(buckets[k].pop(0))
    return out


def run_pipeline(mode, skills_in, roles_in, loc, companies_txt, max_pages, ui):
    roles = [r.strip() for r in roles_in.split(",") if r.strip()]
    failed, candidates = [], []
    where = f" {loc}" if loc else ""

    queries = []
    if mode in ("Discover for me", "Hybrid"):
        for r in roles[:2]:
            queries.append(f"{r} internship{where} apply")
            queries.append(f"{r} intern careers{where}")
    if mode in ("My target companies", "Hybrid"):
        for c in [x.strip() for x in companies_txt.splitlines() if x.strip()][:6]:
            if c.lower().startswith("http"):
                candidates.append({"url": c, "title": c, "found_via": "user-supplied URL"})
            else:
                queries.append(f"{c} careers internship{where}")

    ui["status"].write(f"Running {len(queries)} live searches...")
    with ThreadPoolExecutor(3) as ex:
        for q, r in zip(queries, ex.map(tf_search, queries)):
            if r["ok"]:
                for it in parse_search(r["data"]):
                    it["found_via"] = q
                    candidates.append(it)
            else:
                failed.append((f"search: {q}", r["error"]))

    seen, uniq = set(), []
    for c in candidates:
        dom = urlparse(c["url"]).netloc.lower()
        if c["url"] in seen or any(s in dom for s in SKIP_DOMAINS):
            continue
        seen.add(c["url"])
        uniq.append(c)
    uniq = interleave(uniq)[:max_pages]
    ui["status"].write(f"{len(uniq)} candidate pages selected.")
    if not uniq:
        return pd.DataFrame(), failed, {}, 0

    rows = []
    done = 0
    prog = ui["progress"]
    with ThreadPoolExecutor(3) as ex:
        futs = {ex.submit(tf_agent, c["url"], GOAL): c for c in uniq}
        for f in as_completed(futs):
            c = futs[f]
            done += 1
            prog.progress(done / len(uniq), text=f"Pages read: {done}/{len(uniq)}")
            r = f.result()
            if not r["ok"]:
                failed.append((c["url"], r["error"]))
                continue
            postings = parse_agent(r["data"])
            if not postings:
                failed.append((c["url"], "agent returned no readable postings"))
                continue
            for p in postings:
                if p.get("blocked") is True:
                    failed.append((c["url"], f"blocked (not bypassed): {p.get('blocked_reason') or 'login/CAPTCHA'}"))
                    continue
                if p.get("is_internship") is False:
                    continue
                sc, matched, missing, why = score(p, skills_in, roles, loc)
                closed = p.get("page_says_closed")
                rows.append({
                    "search_mode": mode,
                    "company": val(p, "company"),
                    "role_title": val(p, "role_title"),
                    "source_type": source_type(c["url"]),
                    "source_url": c["url"],
                    "location": val(p, "location"),
                    "work_mode": val(p, "work_mode"),
                    "duration": val(p, "duration"),
                    "stipend": val(p, "stipend"),
                    "eligibility": val(p, "eligibility"),
                    "skills_required": ", ".join(skills_list(p)),
                    "deadline": norm_deadline(val(p, "deadline")),
                    "apply_url": val(p, "apply_url") if val(p, "apply_url").startswith("http") else c["url"],
                    "match_score": sc,
                    "matched_skills": ", ".join(matched),
                    "missing_skills": ", ".join(missing),
                    "match_rationale": why,
                    "_page_closed": closed,
                    "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                })
    prog.empty()
    pages_opened = len(uniq)
    if not rows:
        return pd.DataFrame(), failed, {}, pages_opened

    groups = {}
    for r in rows:
        k = (r["company"].lower(), r["role_title"].lower())
        if NS in k:
            k = (r["source_url"], r["apply_url"])
        groups.setdefault(k, []).append(r)
    merged = []
    for g in groups.values():
        g.sort(key=lambda r: (RANK[r["source_type"]], -r["match_score"]))
        best = dict(g[0])
        urls = []
        for r in g:
            for u in (r["source_url"], r["apply_url"]):
                if u and u not in urls:
                    urls.append(u)
        best["all_source_urls"] = " | ".join(urls)
        best["preferred_source"] = best["source_url"]
        merged.append(best)
    merged.sort(key=lambda r: -r["match_score"])

    ui["status"].write("Verifying shortlisted links...")
    shortlist = merged[:8]
    with ThreadPoolExecutor(3) as ex:
        fetched = list(ex.map(lambda r: tf_fetch(r["apply_url"]), shortlist))
    fmap = {id(r): f for r, f in zip(shortlist, fetched)}
    for r in merged:
        f = fmap.get(id(r))
        page_closed = r.pop("_page_closed", None)
        if page_closed is True:
            r["status"], r["confidence"] = "closed", 0.7
        elif f and f["ok"]:
            text = collect_text(f["data"]).lower()
            if any(ph in text for ph in CLOSED_PHRASES):
                r["status"], r["confidence"] = "closed", 0.6
            elif page_closed is False:
                r["status"], r["confidence"] = "open", 0.6
            else:
                r["status"], r["confidence"] = "unverified", 0.3
        else:
            r["status"], r["confidence"] = "unverified", 0.2

    cols = ["search_mode", "company", "role_title", "match_score", "status", "confidence",
            "source_type", "source_url", "preferred_source", "apply_url", "all_source_urls",
            "location", "work_mode", "duration", "stipend", "eligibility", "skills_required",
            "deadline", "matched_skills", "missing_skills", "match_rationale", "retrieved_at"]
    df = pd.DataFrame(merged)[cols]
    coverage = df["source_type"].value_counts().to_dict()
    return df, failed, coverage, pages_opened


def render():
    st.header("Internship Finder")
    st.caption("Live results from the web via TinyFish. Read-only: this tool never applies or logs in for you.")

    if not API_KEY:
        st.error("TINYFISH_API_KEY not found. Create a file named .env next to this file with one line: "
                 "TINYFISH_API_KEY=your_key , save it, then restart the app.")
        return

    mode = st.radio("Search mode", ["Discover for me", "My target companies", "Hybrid"], index=2,
                    horizontal=True,
                    help="Discover = broad web search. Target = only your companies. Hybrid = both.")
    skills_in = st.text_input("Your skills (comma separated)", "python, machine learning, sql")
    roles_in = st.text_input("Preferred roles (comma separated)", "data science, machine learning")
    loc = st.text_input("Preferred location (optional)", "India")
    companies_txt = st.text_area("Target companies or career URLs (one per line)", "")
    max_pages = st.slider("Max pages to open (each uses agent credits)", 2, 12, 4)

    if st.button("Find internships", type="primary"):
        if not skills_in.strip():
            st.warning("Please enter at least one skill.")
        elif mode == "My target companies" and not companies_txt.strip():
            st.warning("Add at least one company or career URL for this mode.")
        else:
            if mode == "Hybrid" and not companies_txt.strip():
                st.info("No target companies entered, so only broad discovery is used.")
            with st.status("Working on live sources (agents take 15-150 s per page)...", expanded=True) as s:
                ui = {"status": s, "progress": st.progress(0.0, text="Starting...")}
                t0 = time.time()
                try:
                    df, failed, coverage, pages = run_pipeline(
                        mode, skills_in, roles_in, loc, companies_txt, max_pages, ui)
                    s.update(label=f"Finished in {round(time.time() - t0)} s", state="complete")
                    st.session_state["int_result"] = {
                        "df": df, "failed": failed, "coverage": coverage, "pages": pages,
                        "mode": mode, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                except Exception as e:
                    s.update(label="Run failed", state="error")
                    st.error(f"Unexpected error: {e}")

    res = st.session_state.get("int_result")
    if not res:
        return

    df, failed = res["df"], res["failed"]
    st.caption(f"Mode: {res['mode']} | Retrieved at (UTC): {res['at']} | Pages opened: {res['pages']}")

    if df.empty:
        st.info("No clear internship postings were found for this search. Try other roles, a different "
                "location, or add specific company names. See failed sources below.")
    else:
        c1, c2, c3 = st.columns(3)
        min_score = c1.slider("Minimum match score", 0, 100, 0)
        statuses = c2.multiselect("Status", ["open", "closed", "unverified"],
                                  default=["open", "unverified", "closed"])
        types = c3.multiselect("Source type", sorted(df["source_type"].unique()),
                               default=sorted(df["source_type"].unique()))
        view = df[(df["match_score"] >= min_score) & (df["status"].isin(statuses)) &
                  (df["source_type"].isin(types))]
        st.dataframe(view, hide_index=True,
                     column_config={"apply_url": st.column_config.LinkColumn("apply_url"),
                                    "source_url": st.column_config.LinkColumn("source_url")})
        d1, d2 = st.columns(2)
        d1.download_button("Download CSV", view.to_csv(index=False), "internships.csv", key="dl_csv")
        d2.download_button("Download JSON", view.to_json(orient="records", indent=2),
                           "internships.json", key="dl_json")
        st.caption("Informational only. Status 'open' means no closing notice was found when we looked. "
                   "Always confirm on the official page before applying.")

    st.subheader("Coverage")
    if res["coverage"]:
        st.write("Results by source category:", res["coverage"])
    st.write(f"Failed or unreadable sources: {len(failed)}")
    for src, err in failed:
        st.write(f"- {src}: {err}")


if __name__ == "__main__":
    st.set_page_config(page_title="Internship Finder", layout="wide")
    render()