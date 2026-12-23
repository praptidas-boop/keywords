"""The run: keywords in, ranked CSV out."""

from __future__ import annotations

import csv
import datetime
import io
import json
import os
import re
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor

from . import analyze, pool, report, search, signals
from .net import Cache

COLLAB_URL_WORDS = ("write-for-us", "write_for_us", "writeforus", "guest-post", "guestpost",
                    "contribute", "submit-guest", "advertise")

CATEGORY_PHRASE = {
    # The live pool uses these four; the seed file uses the words below them.
    "insurance": "insurance",
    "banking": "banking",
    "investing": "personal finance",
    "tax": "tax saving",
    "life": "life insurance",
    "health": "health insurance",
    "claims": "insurance claim",
    "tax": "tax saving",
    "money": "personal finance",
    "general": "insurance",
}

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CSV_FIELDS = [
    "rank", "domain", "score", "tranco", "traffic", "collab", "collab_url", "email", "type",
    "queries_hit", "matched_queries", "sample_url", "sample_title", "engine", "checked_at",
]


def load_keywords(path):
    rows = []
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            keyword = (row.get("keyword") or "").strip()
            if not keyword:
                continue
            rows.append({
                "keyword": keyword,
                "category": (row.get("category") or "general").strip().lower() or "general",
                "anchor_page_url": (row.get("anchor_page_url") or "").strip(),
            })
    return rows


def build_queries(keywords, cfg, cache, log):
    """One query per keyword, plus a few 'write for us' footprint queries per category."""
    queries = []
    seen = set()

    def add(text, kind, keyword="", category=""):
        key = text.lower().strip()
        if not key or key in seen:
            return
        seen.add(key)
        queries.append({"q": text, "kind": kind, "keyword": keyword, "category": category})

    # Footprints go in first: they find the best hits, so a full keyword slice
    # must not push them past the query budget.
    categories = sorted({item["category"] for item in keywords})
    if cfg.get("footprint_queries", True):
        for category in categories:
            phrase = CATEGORY_PHRASE.get(category, category)
            add('"write for us" %s' % phrase, "footprint", "", category)
            add('"write for us" %s india' % phrase, "footprint", "", category)
            add('"guest post" %s india' % phrase, "footprint", "", category)
            add('%s "submit a guest post"' % phrase, "footprint", "", category)

    # Blogs and news sites that write about the topic but never advertise a
    # guest-post page. Harder to convert, but this is where the traffic is.
    if cfg.get("discovery_queries", True):
        for category in categories:
            phrase = CATEGORY_PHRASE.get(category, category)
            add('%s blog india' % phrase, "discovery", "", category)
            add('%s news india' % phrase, "discovery", "", category)

    for item in keywords:
        add(item["keyword"], "keyword", item["keyword"], item["category"])

    if cfg.get("expand_keywords", False):
        for item in keywords:
            for suggestion in search.autocomplete(item["keyword"], cfg, cache, limit=2):
                add(suggestion, "expanded", item["keyword"], item["category"])

    limit = int(cfg.get("max_queries", 60))
    if len(queries) > limit:
        log("query budget: keeping %d of %d (raise max_queries in config.json to run more)" % (limit, len(queries)))
        queries = queries[:limit]
    return queries


def looks_like_collab_url(url):
    low = (url or "").lower()
    return any(word in low for word in COLLAB_URL_WORDS)


def collect(queries, cfg, cache, keys, log):
    """Run every query, group the results by domain."""
    stats = {}
    domains = {}
    for index, item in enumerate(queries, 1):
        results = search.run_query(item["q"], cfg, cache, keys, stats, kind=item["kind"])
        log("  [%d/%d] %-55s %3d results" % (index, len(queries), item["q"][:55], len(results)))
        for result in results:
            domain = analyze.registrable_domain(result["url"])
            if not domain:
                continue
            entry = domains.setdefault(domain, {
                "domain": domain, "queries": [], "sample_url": result["url"],
                "sample_title": result["title"], "snippet": result["snippet"],
                "engine": result["engine"], "collab_url": "",
            })
            label = item["keyword"] or item["category"]
            if label and label not in entry["queries"]:
                entry["queries"].append(label)
            if looks_like_collab_url(result["url"]) and not entry["collab_url"]:
                entry["collab_url"] = result["url"]
            if len(result["snippet"]) > len(entry["snippet"]):
                entry["snippet"] = result["snippet"]
        if cfg.get("request_delay_seconds"):
            time.sleep(float(cfg["request_delay_seconds"]))
    return domains, stats


def shortlist(domains, blocklist, cfg, log):
    """Drop competitors, platforms, government sites and things we cannot score."""
    keep, dropped = [], {}
    for entry in domains.values():
        domain = entry["domain"]
        if analyze.is_blocked(domain, blocklist):
            dropped["blocklist"] = dropped.get("blocklist", 0) + 1
            continue
        if cfg.get("india_only", True) and not analyze.is_india(
                domain, 0, entry["sample_title"], entry["snippet"], entry["sample_url"]):
            dropped["not-india"] = dropped.get("not-india", 0) + 1
            continue
        if cfg.get("require_topic", True) and not analyze.is_on_topic(
                domain, entry["sample_title"], entry["snippet"]):
            dropped["off-topic"] = dropped.get("off-topic", 0) + 1
            continue
        dtype = analyze.domain_type(domain, entry["sample_title"], entry["snippet"])
        entry["type"] = dtype
        if dtype in analyze.DROP_TYPES:
            dropped[dtype] = dropped.get(dtype, 0) + 1
            continue
        keep.append(entry)

    keep.sort(key=lambda e: (-len(e["queries"]), e["domain"]))
    cap = int(cfg.get("max_domains", 150))
    if len(keep) > cap:
        log("site budget: checking %d of %d candidates (raise max_domains in config.json to check more)" % (cap, len(keep)))
        keep = keep[:cap]
    return keep, dropped


def check_all(entries, cfg, cache, log):
    """Look at every shortlisted site, a few at a time."""
    workers = max(1, int(cfg.get("workers", 8)))
    results = []
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(signals.check_site, e["domain"], cfg, cache, e["collab_url"])
                   for e in entries]
        for entry, future in zip(entries, futures):
            try:
                sig = future.result()
            except Exception as exc:  # a broken site must not kill the run
                sig = {"collab_level": "none", "collab_url": "", "email": "",
                       "page_title": "", "status": None, "note": type(exc).__name__}
            if cfg.get("india_only", True) and not analyze.is_india(
                    entry["domain"], sig.get("india_mentions", 0),
                    sig.get("page_title", ""), entry["sample_title"]):
                entry["not_india"] = True
            if cfg.get("probe_common_paths") and sig.get("collab_level") == "none":
                extra = signals.probe_paths(entry["domain"], cfg, cache)
                if extra:
                    sig.update(extra)
            entry.update(sig)
            results.append(entry)
            done += 1
            if done % 10 == 0:
                log("  checked %d/%d sites" % (done, len(entries)))
    return results


def build_rows(entries, cfg=None):
    cfg = cfg or {}
    rows = []
    for entry in entries:
        if cfg.get("india_only", True) and entry.get("not_india"):
            continue
        tokens = set()
        for query in entry["queries"]:
            tokens |= analyze.keyword_tokens(query)
        fit = analyze.topical_fit(tokens, entry.get("page_title", ""), entry.get("sample_title", ""),
                                  entry.get("snippet", ""))
        total, parts = analyze.score(entry["domain"], entry, fit, entry.get("type", ""),
                                     bool(entry.get("email")), len(entry["queries"]))
        rows.append({
            "domain": entry["domain"],
            "score": total,
            "collab": entry.get("collab_level", "none"),
            "collab_url": entry.get("collab_url", ""),
            "email": entry.get("email", ""),
            "type": entry.get("type", ""),
            "queries_hit": len(entry["queries"]),
            "matched_queries": "; ".join(entry["queries"][:4]),
            "sample_url": entry.get("sample_url", ""),
            "sample_title": entry.get("sample_title", "")[:120],
            "engine": entry.get("engine", ""),
            "checked_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "_parts": parts,
        })
    rows.sort(key=lambda r: (-r["score"], r["domain"]))
    for index, row in enumerate(rows, 1):
        row["rank"] = index
    return rows


def _num(value):
    try:
        return int(str(value).strip() or 0)
    except Exception:
        return 0


def merge_previous(rows, path):
    """Carry forward the sites earlier runs already found.

    Each run works through a new slice of the keyword pool, so writing only this
    run's rows would drop yesterday's sites off the page every night. Domains are
    unique, so this run's row wins for a domain it re-found and every other domain
    is kept as it was.
    """
    if not os.path.exists(path):
        return rows
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            old = [row for row in csv.DictReader(fh) if (row.get("domain") or "").strip()]
    except Exception:
        return rows
    fresh = {row["domain"] for row in rows}
    merged = rows + [row for row in old if row["domain"] not in fresh]
    merged.sort(key=lambda row: (-_num(row.get("score")), row.get("domain") or ""))
    for index, row in enumerate(merged, 1):
        row["rank"] = index
    return merged


TRANCO_URL = "https://tranco-list.eu/top-1m.csv.zip"


def _tranco_zip(cache, log):
    """Today's Tranco top-1M list. Free, no key, one download a day."""
    day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    path = os.path.join(cache.root, "tranco-%s.zip" % day)
    if os.path.exists(path) and os.path.getsize(path) > 1000000:
        return path
    import urllib.request
    request = urllib.request.Request(TRANCO_URL, headers={"User-Agent": "collab-finder/1.0"})
    with urllib.request.urlopen(request, timeout=180) as response:
        blob = response.read()
    if len(blob) < 1000000:
        raise ValueError("short download (%d bytes)" % len(blob))
    with open(path, "wb") as fh:
        fh.write(blob)
    for name in os.listdir(cache.root):
        if name.startswith("tranco-") and name != os.path.basename(path):
            try:
                os.remove(os.path.join(cache.root, name))
            except OSError:
                pass
    log("traffic: pulled today's Tranco list (%.1f MB)" % (len(blob) / 1048576.0))
    return path


def load_tranco(cache, log=print):
    """domain -> global rank, for the million domains Tranco tracks."""
    ranks = {}
    with zipfile.ZipFile(_tranco_zip(cache, log)) as archive:
        member = archive.namelist()[0]
        with archive.open(member) as fh:
            for line in io.TextIOWrapper(fh, encoding="utf-8"):
                parts = line.strip().split(",")
                if len(parts) >= 2:
                    try:
                        ranks[parts[1].lower()] = int(parts[0])
                    except ValueError:
                        continue
    return ranks


def annotate_traffic(rows, cfg, cache, log=print):
    """Stamp every row with its Tranco rank, and flag the ones above the cut.

    Tranco is a rank, not a visit count, so the flag answers "is this site big
    enough to bother with", not "how many visits does it get". A domain that is
    not in the top million is not doing 15k visits a month; one inside the top
    300k almost certainly is. The cut is traffic_min_rank in config.json.
    """
    ranks = {}
    if cfg.get("traffic_enabled", True):
        try:
            ranks = load_tranco(cache, log)
        except Exception as exc:
            log("traffic: skipped this run (%s)" % exc)
    cut = int(cfg.get("traffic_min_rank", 300000))
    hits = 0
    for row in rows:
        rank = ranks.get((row.get("domain") or "").strip().lower())
        row["tranco"] = rank or ""
        row["traffic"] = "1" if (rank and rank <= cut) else ""
        if row["traffic"]:
            hits += 1
    log("traffic: %d of %d sites are inside the global top %d" % (hits, len(rows), cut))
    return rows


def write_csv(rows, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def repo_relative(path):
    """A path as it reads from the repo root, so a committed summary makes sense."""
    try:
        return os.path.relpath(path, os.path.dirname(HERE))
    except Exception:
        return path


def run(cfg, args, log=print):
    started = time.time()
    cache = Cache(args.cache_dir, cfg.get("cache_ttl_hours", 168))
    keys = {"serpapi": os.environ.get("SERPAPI_KEY", "").strip(),
            "tavily": os.environ.get("TAVILY_API_KEY", "").strip()}
    if args.no_cache:
        cache.ttl = 0

    blocklist = analyze.load_blocklist(args.blocklist)
    log("blocked domains: %d" % len(blocklist))

    seeds = load_keywords(args.keywords)
    keywords, pool_info = pool.keywords_for_run(seeds, cfg, args, log)
    if getattr(args, "limit", 0) and len(keywords) > args.limit:
        keywords = keywords[:args.limit]
        log("quick test: using the first %d keywords" % len(keywords))
        if pool_info.get("status") == "ok":
            trimmed = pool.summarise(keywords, pool_info.get("total", 0),
                                     pool_info.get("offset", 0), len(keywords))
            trimmed["url"] = pool_info.get("url", "")
            trimmed["picked_at"] = pool_info.get("picked_at", "")
            pool_info = trimmed
    log("keywords: %d" % len(keywords))

    if keys["serpapi"]:
        log("search: SerpApi key found, real Google India results")
    elif keys["tavily"]:
        log("search: Tavily key found")
    else:
        log("search: no key set, using the free keyless sources (Google News + SearXNG)")

    queries = build_queries(keywords, cfg, cache, log)
    log("queries: %d" % len(queries))
    domains, stats = collect(queries, cfg, cache, keys, log)
    log("domains seen: %d" % len(domains))

    keep, dropped = shortlist(domains, blocklist, cfg, log)
    log("candidates to check: %d (dropped: %s)" % (len(keep), dropped or "none"))
    checked = check_all(keep, cfg, cache, log)
    rows = build_rows(checked, cfg)

    stamp = datetime.datetime.now().strftime("%Y-%m-%d")
    out_path = os.path.join(args.out_dir, "collab-finder-%s.csv" % stamp)
    latest_path = os.path.join(args.out_dir, "latest.csv")
    rows = merge_previous(rows, latest_path)
    rows = annotate_traffic(rows, cfg, cache, log)
    write_csv(rows, out_path)
    write_csv(rows, latest_path)

    summary = {
        "run_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "seconds": round(time.time() - started, 1),
        "keywords": len(keywords),
        "keywords_source": pool_info.get("status", ""),
        "keywords_used": [item["keyword"] for item in keywords],
        "pool": pool_info,
        "queries": len(queries),
        "domains_seen": len(domains),
        "dropped": dropped,
        "sites_checked": len(keep),
        "engines": stats,
        "total_sites": len(rows),
        "with_guest_post_page": sum(1 for r in rows if r["collab"] == "dedicated"),
        "with_collab_mention": sum(1 for r in rows if r["collab"] in ("dedicated", "strong", "medium")),
        "output": repo_relative(out_path),
    }

    # The page she reads instead of opening GitHub. A broken page must not lose
    # the CSV, so a failure is logged and recorded, not raised.
    page_path = getattr(args, "report", "")
    if page_path and not getattr(args, "no_report", False):
        try:
            report.write_page(rows, summary, page_path, csv_source=latest_path)
            summary["report"] = {"path": repo_relative(page_path), "status": "ok"}
            log("wrote the results page: %s" % page_path)
        except Exception as exc:
            summary["report"] = {"path": repo_relative(page_path), "status": "error",
                                 "error": str(exc)}
            log("could not write the results page: %s" % exc)

    os.makedirs(args.out_dir, exist_ok=True)
    with open(os.path.join(args.out_dir, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)

    # Move the bookmark only now, so a run that dies half way repeats its slice.
    pool.save_state(getattr(args, "pool_state", ""), pool_info)

    log("")
    log("done in %.0fs. %d sites scored, %d with a guest-post page, %d mentioning collaborations."
        % (summary["seconds"], len(rows), summary["with_guest_post_page"], summary["with_collab_mention"]))
    log("wrote %s" % out_path)
    for name, stat in sorted(stats.items()):
        if stat["queries"]:
            log("  engine %-12s %3d queries, %4d results, %d errors%s"
                % (name, stat["queries"], stat["results"], stat["errors"],
                   (" (" + stat["last_error"] + ")") if stat["last_error"] else ""))
    return rows, summary
