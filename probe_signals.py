"""
probe_signals.py - test new relevance signals WITHOUT touching project files.

For every tool in data/tools.json it looks up:
  1. Tranco rank   - global top-1M site ranking (downloaded once, local lookups, no rate limit)
  2. GDELT news    - article counts for the last 3 months and the last 30 days

Results go to logs/probe_YYYY-MM-DD-HHMM.csv (opens in Excel).
Successful GDELT results are cached in logs/gdelt_cache.json for 3 days,
so a re-run only queries the tools that are still missing.
Nothing in data/ or index.html is modified.

Usage (from the project root):
    py -m pip install tranco
    py probe_signals.py --limit 5            # quick test on the first 5 tools
    py probe_signals.py                      # all tools (slow on purpose)
    py probe_signals.py --no-gdelt           # Tranco only (seconds)
    py probe_signals.py --gdelt-delay 20     # wait longer between GDELT requests
"""

import argparse
import csv
import json
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests

TOOLS_JSON = Path("data/tools.json")
LOG_DIR = Path("logs")
CACHE_PATH = LOG_DIR / "gdelt_cache.json"
CACHE_DAYS = 3
GDELT_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
DEFAULT_GDELT_DELAY = 12   # seconds between GDELT requests
STOP_AFTER_LIMITED = 3     # stop asking GDELT after this many rate-limits in a row
USER_AGENT = "genai-wheel-probe/0.2 (+https://github.com/jialushan/genai-wheel-v2)"

# Optional custom GDELT queries for tool names that are common words.
# Fill in after looking at the first results, for example:
#   "Make": '"Make.com"',
QUERY_OVERRIDES = {}


# ---------------------------------------------------------------- tools.json

def load_tools(path):
    """Flatten tools.json into rows of {category, name, url}. Handles common layouts."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "categories" in data:
        data = data["categories"]
    if isinstance(data, dict):
        categories = [
            {"name": k, "tools": v.get("tools", []) if isinstance(v, dict) else v}
            for k, v in data.items()
        ]
    else:
        categories = data

    rows = []
    for cat in categories:
        cat_name = cat.get("name") or cat.get("category") or cat.get("title") or "?"
        for tool in cat.get("tools", []):
            rows.append({"category": cat_name, "name": tool["name"], "url": tool.get("url", "")})
    return rows


# ---------------------------------------------------------------- Tranco

def domain_candidates(url):
    """notebooklm.google.com -> ['notebooklm.google.com', 'google.com']"""
    if "://" not in url:
        url = "https://" + url
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    return [".".join(parts[i:]) for i in range(len(parts) - 1)]


def tranco_lookup(tranco_list, url):
    """Return (rank, matched_domain). rank = -1 if not in the top 1M."""
    cands = domain_candidates(url)
    for domain in cands:
        rank = tranco_list.rank(domain)
        if rank and rank > 0:
            return rank, domain
    return -1, (cands[0] if cands else "")


# ---------------------------------------------------------------- GDELT

def gdelt_counts(session, query):
    """Return (articles_3m, articles_30d, error_text, rate_limited)."""
    params = {"query": query, "mode": "timelinevolraw", "format": "json", "timespan": "3m"}
    for attempt in range(2):
        try:
            resp = session.get(GDELT_URL, params=params, timeout=40)
        except requests.RequestException as exc:
            return None, None, f"network: {exc.__class__.__name__}", False

        text = resp.text.strip()
        if resp.status_code == 429 or "limit requests" in text.lower():
            if attempt == 0:
                print("    GDELT asked to slow down - waiting 60 s, then one more try...")
                time.sleep(60)
                continue
            return None, None, "rate-limited", True
        try:
            data = resp.json()
        except ValueError:
            return None, None, text[:150].replace("\n", " "), False

        series = (data.get("timeline") or [{}])[0].get("data", [])
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        total = recent = 0
        for point in series:
            value = int(point.get("value") or 0)
            total += value
            try:
                day = datetime.strptime(str(point.get("date", ""))[:8], "%Y%m%d")
            except ValueError:
                continue
            if day.replace(tzinfo=timezone.utc) >= cutoff:
                recent += value
        return total, recent, "", False

    return None, None, "rate-limited", True


def load_cache():
    try:
        return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def save_cache(cache):
    LOG_DIR.mkdir(exist_ok=True)
    CACHE_PATH.write_text(json.dumps(cache, indent=1, ensure_ascii=False), encoding="utf-8")


def is_fresh(entry):
    try:
        fetched = datetime.fromisoformat(entry["fetched"])
    except (KeyError, TypeError, ValueError):
        return False
    return datetime.now(timezone.utc) - fetched < timedelta(days=CACHE_DAYS)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Probe Tranco + GDELT signals (read-only).")
    ap.add_argument("--limit", type=int, default=0, help="only probe the first N tools")
    ap.add_argument("--no-gdelt", action="store_true", help="skip GDELT, Tranco only")
    ap.add_argument("--gdelt-delay", type=float, default=DEFAULT_GDELT_DELAY,
                    help=f"seconds between GDELT requests (default {DEFAULT_GDELT_DELAY})")
    args = ap.parse_args()

    tools = load_tools(TOOLS_JSON)
    if args.limit:
        tools = tools[: args.limit]
    print(f"Loaded {len(tools)} tools from {TOOLS_JSON}")

    # 1) Tranco: one download, then local lookups
    from tranco import Tranco

    print("Loading Tranco list (the first run downloads it)...")
    tranco_list = Tranco(cache=True, cache_dir=".tranco").list()
    for t in tools:
        t["tranco_rank"], t["tranco_domain"] = tranco_lookup(tranco_list, t["url"])

    # Several tools resolving to the same domain (e.g. google.com) = parent-company rank
    shared = Counter(t["tranco_domain"] for t in tools if t["tranco_rank"] > 0)
    for t in tools:
        t["shared_domain"] = "yes" if shared[t["tranco_domain"]] > 1 else ""

    # 2) GDELT: one request per tool, written row by row so partial results survive
    LOG_DIR.mkdir(exist_ok=True)
    out_path = LOG_DIR / f"probe_{datetime.now():%Y-%m-%d-%H%M}.csv"
    fields = [
        "category", "name", "url", "tranco_rank", "tranco_domain", "shared_domain",
        "gdelt_query", "gdelt_3m", "gdelt_30d", "gdelt_error",
    ]
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    cache = load_cache()
    gdelt_on = not args.no_gdelt
    limited_in_a_row = 0
    gdelt_stopped = False

    with out_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for i, t in enumerate(tools, 1):
            t.update(gdelt_query="", gdelt_3m="", gdelt_30d="", gdelt_error="")
            note = ""

            if gdelt_on:
                primary = QUERY_OVERRIDES.get(t["name"], f'"{t["name"]}" AI')
                hit = cache.get(t["name"])
                if hit and hit.get("requested") == primary and is_fresh(hit):
                    t.update(gdelt_query=hit["query"], gdelt_3m=hit["gdelt_3m"],
                             gdelt_30d=hit["gdelt_30d"])
                    note = "(cached)"
                else:
                    query = primary
                    total, recent, err, limited = gdelt_counts(session, query)
                    if err and not limited and not err.startswith("network") \
                            and t["name"] not in QUERY_OVERRIDES:
                        # GDELT may reject the extra keyword; retry with the name alone
                        time.sleep(args.gdelt_delay)
                        query = f'"{t["name"]}"'
                        total, recent, err, limited = gdelt_counts(session, query)
                    t.update(gdelt_query=query, gdelt_3m=total, gdelt_30d=recent, gdelt_error=err)

                    if not err:
                        cache[t["name"]] = {
                            "requested": primary, "query": query, "gdelt_3m": total,
                            "gdelt_30d": recent, "fetched": datetime.now(timezone.utc).isoformat(),
                        }
                        save_cache(cache)

                    limited_in_a_row = limited_in_a_row + 1 if limited else 0
                    if limited_in_a_row >= STOP_AFTER_LIMITED:
                        gdelt_on = False
                        gdelt_stopped = True
                        print("    GDELT keeps rate-limiting - skipping it for the remaining tools.")
                    time.sleep(args.gdelt_delay)
            elif gdelt_stopped:
                t["gdelt_error"] = "skipped (GDELT rate-limited)"

            writer.writerow({k: t.get(k, "") for k in fields})
            f.flush()
            print(
                f"[{i}/{len(tools)}] {t['name']:<24} tranco={t['tranco_rank']:>8}  "
                f"gdelt_3m={t['gdelt_3m']!s:>6}  gdelt_30d={t['gdelt_30d']!s:>5}  "
                f"{t['gdelt_error']} {note}".rstrip()
            )

    print(f"\nSaved: {out_path}")
    unranked = sum(1 for t in tools if t["tranco_rank"] == -1)
    on_shared = sum(1 for t in tools if t["shared_domain"])
    print(f"Tranco: {unranked} not in top 1M, {on_shared} on a shared domain")
    if not args.no_gdelt:
        ok = sum(1 for t in tools if not t["gdelt_error"])
        zero = sum(1 for t in tools if t["gdelt_3m"] == 0)
        print(f"GDELT:  {ok}/{len(tools)} tools have data, {zero} with 0 articles")
        if ok < len(tools):
            print("        Re-run later to fill the gaps - tools with data are cached.")


if __name__ == "__main__":
    main()
