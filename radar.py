import re
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from urllib.parse import urlparse
from dateutil import parser as dparser
from core import search, fetch, run_agent, parallel_map, now_iso

NS = "not stated"

# The three platforms the brief requires. Events themselves are never hardcoded.
PLATFORMS = {
    "Devfolio": "https://devfolio.co/hackathons",
    "Unstop": "https://unstop.com/hackathons",
    "Luma": "https://lu.ma/discover",
}
SKIP_DOMAINS = ("youtube", "linkedin", "facebook", "instagram", "reddit", "twitter",
                "x.com", "devfolio", "unstop", "lu.ma", "luma.com", "wikipedia")

INTERESTS = {
    "AI/ML": ["ai", "ml", "machine learning", "artificial", "data science", "genai"],
    "Web": ["web", "frontend", "full stack", "fullstack", "app development"],
    "Web3": ["web3", "blockchain", "crypto", "ethereum", "solana"],
    "Security": ["security", "cyber", "ctf", "hacking"],
    "Design": ["design", "ui", "ux", "product"],
}

GOAL = (
    "List the upcoming hackathons visible on this page. Scroll down at most 3 times. "
    "Do NOT open individual event pages. Return JSON with one key 'events': a list of at most 12 objects "
    "with these keys: event_name, organiser, start_date, end_date, registration_deadline, "
    "mode (online, hybrid or on-site), venue, eligibility_text, team_size, fee, prize_pool, "
    "themes (list of strings), event_url, registration_url. "
    "Copy values exactly as shown on the cards. If a value is not visible write 'not stated'. Never guess."
)


# ---------- 1. Discovery and extraction ----------
def _extract_events(result):
    if isinstance(result, list):
        return [e for e in result if isinstance(e, dict)]
    if isinstance(result, dict):
        if isinstance(result.get("events"), list):
            return [e for e in result["events"] if isinstance(e, dict)]
        for v in result.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return v
    return []


def collect_source(task):
    name, url = task
    out = run_agent(url, GOAL, timeout=420)
    if not out.get("ok"):
        return {"source": name, "url": url, "ok": False, "events": [], "error": out.get("error", "failed")}
    events = _extract_events(out["result"])
    return {"source": name, "url": url, "ok": True, "events": events, "error": None}


def discover_extra_sources(interests, how_many=3):
    queries = ["upcoming hackathon VIT Vellore 2027"] + [f"upcoming {i} hackathon India 2027" for i in interests[:2]]
    found, seen = [], set()
    for q in queries:
        res = search(q)
        for r in res.get("results", []):
            path = urlparse(r["url"]).path.lower()
            if any(w in path for w in ("terms", "privacy", "login", "signin", "about", "contact", "blog", "news")):
                continue
            d = r["domain"].lower()
            if d in seen or any(s in d for s in SKIP_DOMAINS):
                continue
            seen.add(d)
            found.append((d, r["url"]))
    return found[:how_many]


# ---------- 2. Normalisation and de-duplication ----------
def to_iso(s):
    if not s or str(s).strip().lower().startswith("not"):
        return NS
    try:
        return dparser.parse(str(s), dayfirst=True, fuzzy=True).date().isoformat()
    except Exception:
        return NS


def _txt(v):
    v = "" if v is None else str(v).strip()
    return v if v else NS


def normalise(e, source):
    reg = _txt(e.get("registration_url"))
    if reg == NS:
        reg = _txt(e.get("event_url"))
    mode = _txt(e.get("mode")).lower()
    if mode != NS:
        mode = "online" if ("online" in mode or "virtual" in mode) else "hybrid" if "hybrid" in mode else "on-site"
    themes = e.get("themes")
    themes = themes if isinstance(themes, list) else ([] if _txt(themes) == NS else [str(themes)])
    return {
        "event_name": _txt(e.get("event_name")), "organiser": _txt(e.get("organiser")),
        "type": "hackathon",
        "start_date": to_iso(e.get("start_date")), "end_date": to_iso(e.get("end_date")),
        "registration_deadline": to_iso(e.get("registration_deadline")),
        "mode": mode, "venue": _txt(e.get("venue")),
        "eligibility_text": _txt(e.get("eligibility_text")),
        "team_size": _txt(e.get("team_size")), "fee": _txt(e.get("fee")),
        "prize_pool": _txt(e.get("prize_pool")), "themes": themes,
        "event_url": _txt(e.get("event_url")), "registration_url": reg,
        "sources": [source],
    }


def _same_event(a, b):
    if SequenceMatcher(None, a["event_name"].lower(), b["event_name"].lower()).ratio() < 0.85:
        return False
    return a["start_date"] == b["start_date"] or NS in (a["start_date"], b["start_date"])


def dedupe(rows):
    merged = []
    for r in rows:
        if r["event_name"] == NS:
            continue
        for m in merged:
            if _same_event(m, r):
                for s in r["sources"]:
                    if s not in m["sources"]:
                        m["sources"].append(s)
                for k, v in r.items():          # fill gaps, keep every source
                    if m.get(k) == NS and v != NS:
                        m[k] = v
                break
        else:
            merged.append(r)
    return merged


def in_window(r, today, last_day):
    if r["start_date"] == NS:
        return True
    end = r["end_date"] if r["end_date"] != NS else r["start_date"]
    return end >= today.isoformat() and r["start_date"] <= last_day.isoformat()


# ---------- 3. Eligibility (rules only, "unclear" when unsure) ----------
def label_eligibility(text, profile):
    t = text.lower()
    if text == NS:
        return "unclear", "The source gives no eligibility text."
    m = re.search(r"(\d+)\s*(?:-|to|–)\s*(\d+)", t)
    if m and "team" in t and not (int(m.group(1)) <= profile["team_size"] <= int(m.group(2))):
        return "not eligible", f"Teams must have {m.group(1)} to {m.group(2)} members."
    if "final year" in t or "last year" in t:
        return ("eligible", "Open to final-year students.") if profile["year"] == 4 else \
               ("not eligible", "Restricted to final-year students.")
    if "first year" in t or "1st year" in t:
        return ("eligible", "Open to first-year students.") if profile["year"] == 1 else \
               ("not eligible", "Restricted to first-year students.")
    if "women" in t or "female" in t or "girls" in t:
        return "unclear", "Mentions women or girls; check the rules on the official page."
    if profile["institution"].lower() in t:
        return "eligible", "Your institution is named in the eligibility text."
    if any(k in t for k in ["open to all", "all students", "anyone", "open for all", "everyone", "any college"]):
        return "eligible", "Stated as open to all."
    if "only" in t:
        return "unclear", "Restricted to specific groups; check the official page."
    if "student" in t or "college" in t or "university" in t:
        return "likely eligible", "Open to students, with no restriction that excludes you."
    return "unclear", "The eligibility text could not be matched to your profile."


# ---------- 4. Verification ----------
CLOSED = ["registration closed", "registrations closed", "registrations are closed",
          "applications closed", "event has ended", "sold out"]
CANCELLED = ["has been cancelled", "has been canceled", "has been postponed"]


def verify(row):
    today = date.today().isoformat()
    for k in ("registration_deadline", "end_date"):
        if row[k] != NS and row[k] < today:
            row["status"], row["status_reason"] = "closed", f"{k} {row[k]} has passed."
            return row
    if (row["start_date"] != NS and row["start_date"] < today
            and row["registration_deadline"] == NS):
        row["status"] = "unverified"
        row["status_reason"] = "Event already started and no registration deadline is stated."
        return row
    url = row["registration_url"] if row["registration_url"] != NS else row["event_url"]
    if url == NS:
        row["status"], row["status_reason"] = "unverified", "No link was found."
        return row
    r = fetch(url)
    if not r.get("ok"):
        row["status"], row["status_reason"] = "unverified", f"Link could not be opened: {r.get('error')}"
        return row
    txt = r["text"].lower()
    if any(p in txt for p in CANCELLED):
        row["status"], row["status_reason"] = "cancelled", "The page says cancelled or postponed."
    elif any(p in txt for p in CLOSED):
        row["status"], row["status_reason"] = "closed", "The page says registration is closed."
    else:
        row["status"], row["status_reason"] = "open", "Link opened and showed no closed notice."
    row["verified_at"] = now_iso()
    return row


# ---------- 5. Ranking ----------
def rank(row, interests, window):
    blob = " ".join([row["event_name"], " ".join(row["themes"]), row["organiser"]]).lower()
    hits = sum(any(re.search(rf"\b{re.escape(k)}\b", blob) for k in INTERESTS[i]) for i in interests)
    i_score = hits / max(len(interests), 1)
    ref = row["registration_deadline"] if row["registration_deadline"] != NS else row["start_date"]
    days = (date.fromisoformat(ref) - date.today()).days if ref != NS else None
    if days is not None and days < 0:
        days = None
    row["days_remaining"] = days if days is not None else NS
    u_score = 0.3 if days is None else max(0.0, 1 - min(max(days, 0), window) / window)
    nums = [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", row["prize_pool"]) if n.replace(",", "").isdigit()]
    p_score = 0.0 if row["prize_pool"] == NS else (1.0 if nums and max(nums) >= 10000 else 0.5)
    score = round(100 * (0.5 * i_score + 0.3 * u_score + 0.2 * p_score))
    row["rank_score"] = score if row.get("status") in ("open", "unverified") else 0
    row["rank_reason"] = f"{hits}/{len(interests)} interests matched, {row['days_remaining']} days left, prize: {row['prize_pool']}"
    return row


# ---------- Pipeline ----------
def run_radar(profile, interests, window_days=60, progress=print):
    tasks = list(PLATFORMS.items())
    progress("Finding extra sources with live search...")
    tasks += discover_extra_sources(interests)
    progress(f"Reading {len(tasks)} sources (15 to 60 seconds each, 4 at a time)...")
    results = parallel_map(collect_source, tasks, max_workers=4)

    rows, coverage, failed = [], {}, []
    for res in results:
        name = res.get("source", "unknown")
        if not res.get("ok"):
            failed.append({"source": name, "url": res.get("url"), "reason": res.get("error")})
            continue
        coverage[name] = len(res["events"])
        rows += [normalise(e, name) for e in res["events"]]
    progress(f"Collected {len(rows)} raw events. Removing duplicates...")
    rows = dedupe(rows)
    today = date.today()
    rows = [r for r in rows if in_window(r, today, today + timedelta(days=window_days))]
    for r in rows:
        r["eligibility_label"], r["eligibility_reason"] = label_eligibility(r["eligibility_text"], profile)
        r["retrieved_at"] = now_iso()
    progress(f"Verifying {len(rows)} registration links...")
    rows = parallel_map(verify, rows, max_workers=4)
    rows = [rank(r, interests, window_days) for r in rows if "event_name" in r]
    rows.sort(key=lambda r: r["rank_score"], reverse=True)
    return {"rows": rows, "coverage": coverage, "failed": failed, "retrieved_at": now_iso()}


def to_ics(rows):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//GDG Hackathon Radar//EN"]
    stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    for i, r in enumerate(rows):
        if r["start_date"] == NS:
            continue
        end = r["end_date"] if r["end_date"] != NS else r["start_date"]
        end_excl = (date.fromisoformat(end) + timedelta(days=1)).strftime("%Y%m%d")
        lines += ["BEGIN:VEVENT", f"UID:radar-{i}-{r['start_date']}@gdg", f"DTSTAMP:{stamp}",
                  f"DTSTART;VALUE=DATE:{r['start_date'].replace('-', '')}", f"DTEND;VALUE=DATE:{end_excl}",
                  f"SUMMARY:{r['event_name'].replace(chr(10), ' ')}", f"URL:{r['registration_url']}", "END:VEVENT"]
    return "\r\n".join(lines + ["END:VCALENDAR"])


# ---------- Streamlit tab ----------
def render():
    import streamlit as st
    import pandas as pd
    from core import to_csv, to_json

    with st.form("radar_form"):
        c1, c2 = st.columns(2)
        interests = c1.multiselect("Interests", list(INTERESTS), default=["AI/ML"])
        window = c1.number_input("Window (days)", 7, 180, 60)
        inst = c2.text_input("Institution", "VIT Vellore")
        year = c2.selectbox("Year of study", [1, 2, 3, 4, 5], index=1)
        team = c2.number_input("Team size", 1, 6, 3)
        go = st.form_submit_button("Find events")
    if go:
        if not interests:
            st.warning("Pick at least one interest.")
            return
        profile = {"institution": inst, "year": year, "team_size": int(team)}
        with st.status("Searching live sources...", expanded=True) as status:
            st.session_state["radar_out"] = run_radar(profile, interests, int(window), progress=st.write)
            status.update(label="Done", state="complete")
    out = st.session_state.get("radar_out")
    if not out:
        return
    st.caption(f"Retrieved {out['retrieved_at']}. Informational only: confirm on the official page before registering.")
    st.write("Events per source:", out["coverage"] or "none")
    for f in out["failed"]:
        st.error(f"Source failed: {f['source']} ({f['url']}): {f['reason']}")
    show_closed = st.checkbox("Show closed and cancelled events")
    rows = [r for r in out["rows"] if show_closed or r["status"] in ("open", "unverified")]
    st.metric("Distinct events", len(rows))
    cols = ["event_name", "status", "rank_score", "days_remaining", "start_date", "registration_deadline",
            "mode", "eligibility_label", "eligibility_reason", "prize_pool", "sources", "registration_url", "rank_reason"]
    df = pd.DataFrame(rows)
    if not df.empty:
        st.dataframe(df[cols].astype({"sources": str}), use_container_width=True)
    a, b, c = st.columns(3)
    a.download_button("CSV", to_csv(rows), "events.csv")
    b.download_button("JSON", to_json(rows), "events.json")
    c.download_button("Calendar (.ics)", to_ics(rows), "events.ics")
