import os, json
import time
from datetime import datetime, timezone
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor
import pandas as pd
from dotenv import load_dotenv
from tinyfish import TinyFish, RunStatus, BrowserProfile

load_dotenv()
client = TinyFish()  # reads TINYFISH_API_KEY from .env

from pathlib import Path
CACHE_FILE = Path("cache.json")
MAX_AGE_SECONDS = 3 * 3600   # entries older than 3 hours are ignored

def _is_fresh(entry):
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(entry["retrieved_at"])).total_seconds()
        return age < MAX_AGE_SECONDS
    except Exception:
        return False

def _load_cache():
    try:
        raw = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        return {tuple(json.loads(k)): v for k, v in raw.items() if _is_fresh(v)}
    except Exception:
        return {}

def _save_cache():
    try:
        raw = {json.dumps(list(k)): v for k, v in _cache.items()}
        CACHE_FILE.write_text(json.dumps(raw, default=str), encoding="utf-8")
    except Exception:
        pass

_cache = _load_cache()             # same query/URL is never processed twice
_timeout_pool = ThreadPoolExecutor(max_workers=8)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _with_timeout(fn, seconds):
    """Run fn(); give up after `seconds` so one slow site can't freeze the app."""
    future = _timeout_pool.submit(fn)
    try:
        return future.result(timeout=seconds)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def search(query, timeout=30):
    """Free. Use for discovery: returns title, url, domain, snippet."""
    key = ("search", query)
    if key in _cache:
        return _cache[key]

    def call():
        resp = client.search.query(query)
        results = [{
            "title": getattr(r, "title", ""),
            "url": r.url,
            "domain": urlparse(r.url).netloc,
            "snippet": getattr(r, "snippet", ""),   # a lead only, never proof
        } for r in resp.results]
        return {"ok": True, "results": results, "retrieved_at": now_iso()}

    out = _with_timeout(call, timeout)
    if out.get("ok"):
        _cache[key] = out
    return out


def fetch(url, timeout=60):
    """Free. Use for pages that need no clicking. Returns page text as markdown."""
    key = ("fetch", url)
    if key in _cache:
        return _cache[key]

    def call():
        resp = client.fetch.get_contents([url], format="markdown")
        if resp.results:
            return {"ok": True, "url": url, "text": resp.results[0].text,
                    "retrieved_at": now_iso()}
        err = resp.errors[0].error if resp.errors else "unknown error"
        return {"ok": False, "url": url, "error": str(err), "retrieved_at": now_iso()}

    out = _with_timeout(call, timeout)
    if out.get("ok"):
        _cache[key] = out
    return out


def run_agent(url, goal, stealth=False, timeout=120):
    """Costs credits. Starts the run, then checks on it every 4 seconds until the deadline."""
    key = ("agent", url, goal, stealth)
    if key in _cache:
        return _cache[key]
    try:
        kwargs = {"goal": goal, "url": url}
        if stealth:
            kwargs["browser_profile"] = BrowserProfile.STEALTH
        queued = client.agent.queue(**kwargs)
        if queued.error or not queued.run_id:
            return {"ok": False, "url": url, "error": f"could not start: {queued.error}",
                    "retrieved_at": now_iso()}
        deadline = time.time() + timeout
        while time.time() < deadline:
            run = client.runs.get(queued.run_id)
            if run.status == RunStatus.COMPLETED:
                out = {"ok": True, "result": run.result, "url": url,
                       "run_id": queued.run_id, "retrieved_at": now_iso()}
                _cache[key] = out
                _save_cache()
                return out
            if run.status in (RunStatus.FAILED, RunStatus.CANCELLED):
                msg = run.error.message if run.error else str(run.status)
                return {"ok": False, "url": url, "error": msg,
                        "run_id": queued.run_id, "retrieved_at": now_iso()}
            time.sleep(4)
        return {"ok": False, "url": url, "run_id": queued.run_id, "retrieved_at": now_iso(),
                "error": f"still running after {timeout}s"}
    except Exception as e:
        return {"ok": False, "url": url, "error": f"{type(e).__name__}: {e}",
                "retrieved_at": now_iso()}

def parallel_map(fn, items, max_workers=4):
    """Run fn on many items at once, at most 4 at a time. One failure doesn't stop the rest."""
    def safe(item):
        try:
            return fn(item)
        except Exception as e:
            return {"ok": False, "error": str(e)}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        return list(pool.map(safe, items))


def to_csv(rows):
    return pd.DataFrame(rows).to_csv(index=False)


def to_json(rows):
    return json.dumps(rows, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    s = search("hackathon India 2027 students")
    print("search ok:", s["ok"], "| results:", len(s.get("results", [])))
    if s["ok"] and s["results"]:
        first = s["results"][0]["url"]
        f = fetch(first)
        print("fetch ok:", f["ok"], "|", first)
        print((f.get("text") or f.get("error", ""))[:300])
