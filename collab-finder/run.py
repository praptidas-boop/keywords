#!/usr/bin/env python3
"""Ditto collaboration finder.

Finds Indian sites that publish guest posts and link insertions on the topics
Ditto writes about. Free to run: no paid API, nothing to install.

    python run.py                  # full run: keywords from the live pool
    python run.py --selftest       # checks the code offline, no network needed
    python run.py --limit 5        # try it on five keywords first
    python run.py --report-only    # rebuild the page from the last run, no searching
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# The page she reads instead of opening GitHub. GitHub Pages serves docs/.
PAGE_DEFAULT = os.path.normpath(os.path.join(HERE, "..", "docs", "index.html"))

from finder import analyze, pipeline, pool, report, search, signals  # noqa: E402


def load_config(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Find sites that take guest posts for Ditto's topics.")
    parser.add_argument("--keywords", default=os.path.join(HERE, "keywords.csv"),
                        help="keyword file (default: keywords.csv)")
    parser.add_argument("--blocklist", default=os.path.join(HERE, "blocklist.txt"),
                        help="competitor domains, one per line (default: blocklist.txt)")
    parser.add_argument("--config", default=os.path.join(HERE, "config.json"),
                        help="settings file (default: config.json)")
    parser.add_argument("--out", dest="out_dir", default=os.path.join(HERE, "out"),
                        help="where to write results (default: out/)")
    parser.add_argument("--cache-dir", default=os.path.join(HERE, ".cache"),
                        help="search cache (default: .cache/)")
    parser.add_argument("--limit", type=int, default=0,
                        help="only use the first N keywords, for a quick test")
    parser.add_argument("--no-cache", action="store_true", help="ignore cached responses")
    parser.add_argument("--quiet", action="store_true", help="only print the final summary")
    parser.add_argument("--selftest", action="store_true", help="run offline checks and exit")
    parser.add_argument("--pool-url", default="",
                        help="keyword pool to read (default: config.json, then the live pool)")
    parser.add_argument("--no-pool", action="store_true",
                        help="ignore the live pool and use keywords.csv")
    parser.add_argument("--pool-slice", type=int, default=0,
                        help="how many pool keywords a run takes (default: config.json)")
    parser.add_argument("--pool-offset", type=int, default=None,
                        help="start at this keyword instead of where the last run stopped")
    parser.add_argument("--pool-state", default=os.path.join(HERE, "out", "pool_state.json"),
                        help="where the rotation bookmark is kept")
    parser.add_argument("--report", default=PAGE_DEFAULT,
                        help="where to write the results page (default: ../docs/index.html)")
    parser.add_argument("--no-report", action="store_true", help="skip the results page")
    parser.add_argument("--report-only", action="store_true",
                        help="rebuild the results page from the last run, no searching")
    return parser.parse_args(argv)


# --------------------------------------------------------------------------- selftest
FIXTURE_HOME = """<html><head><title>Fincover Blog - money guides</title></head><body>
<script>var a = "write for us";</script>
<p>We publish guest posts about personal finance and insurance in India.</p>
<a href="/write-for-us/">Write for us</a>
<a href="mailto:editor@fincover.com">Email us</a>
<a href="https://twitter.com/fincover">Twitter</a>
</body></html>"""

FIXTURE_NEWS = """<?xml version="1.0"?><rss><channel>
<item><title>Term insurance guide</title><link>https://news.google.com/rss/articles/abc</link>
<source url="https://www.moneycontrol.com">moneycontrol</source></item>
</channel></rss>"""

FIXTURE_POOL = json.dumps({
    "k": "term insurance india\nhealth cover for family\nsip for beginners\ntax saving options\n",
    "c": "ibft",
})

FIXTURE_POOL_GAPS = json.dumps({
    "k": "one keyword\n\n  \ntwo keyword\nthree keyword",
    "c": "ibft",
})

FIXTURE_SERPAPI = json.dumps({"organic_results": [
    {"link": "https://www.fincover.com/blog/write-for-us-finance-guest-post/", "title": "Write For Us Finance", "snippet": "guest post"},
    {"link": "https://www.policybazaar.com/term-insurance/", "title": "Term insurance", "snippet": "buy online"},
]})


def selftest():
    checks = []

    def check(name, condition, detail=""):
        checks.append((name, bool(condition), detail))

    check("registrable domain keeps .co.in", analyze.registrable_domain("https://blog.example.co.in/x") == "example.co.in",
          analyze.registrable_domain("https://blog.example.co.in/x"))
    check("registrable domain strips www", analyze.registrable_domain("www.policybazaar.com") == "policybazaar.com",
          analyze.registrable_domain("www.policybazaar.com"))

    blocklist = analyze.load_blocklist(os.path.join(HERE, "blocklist.txt"))
    check("blocklist matches a subdomain", analyze.is_blocked("blog.policybazaar.com", blocklist) is True)
    check("blocklist leaves a stranger alone", analyze.is_blocked("fincover.com", blocklist) is False)

    check("insurer is classified as a competitor",
          analyze.domain_type("policybazaar.com", "Term insurance") == "insurer-or-aggregator")
    check("news site is classified as news",
          analyze.domain_type("moneycontrol.com", "Term insurance guide") == "news")
    check("a blog writing about a brand is not dropped",
          analyze.domain_type("fincover.com", "Policybazaar vs Acko", "") == "independent-site",
          analyze.domain_type("fincover.com", "Policybazaar vs Acko", ""))
    check("government site is classified as government",
          analyze.domain_type("irdai.gov.in", "") == "government")
    check("platform is dropped",
          analyze.domain_type("reddit.com", "term insurance thread") == "platform")

    text = signals.page_text(FIXTURE_HOME)
    check("script contents are not read as page text", '"write for us"' not in text)
    check("guest-post phrase is detected", signals._level(text) == "strong", signals._level(text))
    check("a plain page is not flagged", signals._level(signals.page_text("<p>hello</p>")) == "none")
    check("email is found", signals.find_email(FIXTURE_HOME) == "editor@fincover.com",
          signals.find_email(FIXTURE_HOME))
    check("junk email is ignored", signals.find_email('<a href="mailto:noreply@wixpress.com">x</a>') == "")
    check("image filenames are not read as emails",
          signals.find_email('<img src="37135-featured-75x75@1.5x.jpeg">') == "",
          signals.find_email('<img src="37135-featured-75x75@1.5x.jpeg">'))
    check("only same-site links are followed",
          signals.collab_links(FIXTURE_HOME, "https://www.fincover.com/") == ["https://www.fincover.com/write-for-us/"])

    news_results = []
    for block in search.GNEWS_ITEM.findall(FIXTURE_NEWS):
        import re as _re
        source = _re.search(r'<source url="([^"]+)"', block)
        if source:
            news_results.append(source.group(1))
    check("news feed yields the publisher, not the redirect", news_results == ["https://www.moneycontrol.com"])

    parsed = json.loads(FIXTURE_SERPAPI)
    links = [item["link"] for item in parsed["organic_results"]]
    check("serpapi results are read from organic_results", links[0].endswith("write-for-us-finance-guest-post/"))

    total, parts = analyze.score("x", {"collab_level": "dedicated"}, 1.0, "blog", True, 2)
    check("a perfect site scores 100", total == 100, total)
    total_none, _ = analyze.score("x", {"collab_level": "none"}, 0.0, "news", False, 1)
    check("a weak site scores low", total_none <= 12, total_none)

    rows = [{"domain": "fincover.com", "score": 90, "collab": "dedicated", "collab_url": "u",
             "email": "a@b.com", "type": "blog", "queries_hit": 2, "matched_queries": "q",
             "sample_url": "s", "sample_title": "t", "engine": "e", "checked_at": "now", "rank": 1}]
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=pipeline.CSV_FIELDS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    check("csv header is stable", buffer.getvalue().splitlines()[0].startswith("rank,domain,score,tranco,traffic,collab"))

    keywords = pipeline.load_keywords(os.path.join(HERE, "keywords.csv"))
    check("keyword file loads", len(keywords) >= 10, "%d keywords" % len(keywords))
    queries = pipeline.build_queries(keywords, {"max_queries": 500, "footprint_queries": True}, None, lambda *a: None)
    check("footprint queries are added", any(q["kind"] == "footprint" for q in queries), len(queries))
    check("blog and news discovery queries are added",
          any(q["kind"] == "discovery" for q in queries),
          sum(1 for q in queries if q["kind"] == "discovery"))
    stamped = pipeline.annotate_traffic([{"domain": "thequint.com"}, {"domain": "tiny.example"}],
                                        {"traffic_enabled": False, "traffic_min_rank": 300000},
                                        types.SimpleNamespace(root="/tmp"), lambda *a: None)
    check("traffic is blank when the list cannot be read",
          stamped[0]["traffic"] == "" and stamped[0]["tranco"] == "")

    # --- the live keyword pool
    pooled = pool.decode(FIXTURE_POOL, min_entries=2)
    check("pool letters become categories",
          [e["category"] for e in pooled] == ["insurance", "banking", "investing", "tax"],
          [e["category"] for e in pooled])
    gapped = pool.decode(FIXTURE_POOL_GAPS, min_entries=2)
    check("blank lines are skipped and letters stay aligned",
          [e["category"] for e in gapped] == ["insurance", "tax", "general"],
          [e["category"] for e in gapped])

    def pool_rejects(payload):
        try:
            pool.decode(payload, min_entries=1)
            return False
        except pool.PoolError:
            return True

    check("a pool with no keyword string is rejected", pool_rejects('{"nope": 1}'))
    check("a pool that is not JSON is rejected", pool_rejects("not json at all"))

    sliced = pool.take_slice(pooled, 3, 3)
    check("the slice wraps round the end of the pool",
          [e["keyword"] for e in sliced] == ["tax saving options", "term insurance india",
                                             "health cover for family"],
          [e["keyword"] for e in sliced])
    slice_info = pool.summarise(sliced, len(pooled), 3, 3)
    check("the bookmark moves on by the slice size", slice_info["next_offset"] == 2,
          slice_info["next_offset"])
    check("the slice records which categories it took",
          slice_info["categories"] == {"insurance": 1, "banking": 1, "tax": 1},
          slice_info["categories"])

    seed_rows = pipeline.load_keywords(os.path.join(HERE, "keywords.csv"))
    pool_args = argparse.Namespace(pool_slice=5, pool_url="", pool_state="", pool_offset=None,
                                   no_pool=False)
    original_load = pool.load
    pool.load = lambda *a, **k: (_ for _ in ()).throw(pool.PoolError("test: nothing answered"))
    try:
        fallback, fallback_info = pool.keywords_for_run(seed_rows, {"pool_slice": 5}, pool_args,
                                                        lambda *a: None)
    finally:
        pool.load = original_load
    check("a pool that cannot be fetched falls back to the seed list",
          len(fallback) == len(seed_rows) and fallback_info["status"] == "unavailable",
          fallback_info.get("status"))
    off_args = argparse.Namespace(pool_slice=5, pool_url="", pool_state="", pool_offset=None,
                                  no_pool=True)
    off_rows, off_info = pool.keywords_for_run(seed_rows, {"pool_slice": 5}, off_args, lambda *a: None)
    check("the pool can be switched off", off_info["status"] == "off" and len(off_rows) == len(seed_rows),
          off_info.get("status"))

    # --- the page she reads instead of the CSV
    page_summary = {"run_at": "2026-12-18T12:59:15+00:00",
                    "pool": {"status": "ok", "size": 2, "offset": 10, "total": 6474,
                             "categories": {"insurance": 2}},
                    "keywords_used": ["term insurance india", "sip for beginners"]}
    page = report.build_html(rows, page_summary)
    check("the page lists the site and its email",
          "fincover.com" in page and "a@b.com" in page)
    check("the page links to the page to pitch", 'href="u"' in page)
    check("the page shows the run date in IST",
          "18 December 2026" in page and "6:29 pm IST" in page,
          report.human_time("2026-12-18T12:59:15+00:00"))
    check("the page names the pool slice", "#11 to #12 of 6474" in page)
    hostile = dict(rows[0], domain="evil.example", sample_title="<script>alert(1)</script>",
                   matched_queries="<img src=x onerror=alert(2)>")
    check("a hostile site title is escaped",
          "<script>alert(1)" not in report.build_html([hostile], {})
          and "<img src=x" not in report.build_html([hostile], {}))
    check("an empty run still renders a page", "No sites scored" in report.build_html([], {}))
    same = dict(rows[0], email="editor@fincover.com")
    check("an email on the site's own domain is not flagged",
          "not this site" not in report.build_html([same], {}))
    foreign = dict(rows[0], email="hello@ladoo.ooo")
    check("an email on another domain is flagged",
          "not this site" in report.build_html([foreign], {}))
    sibling = dict(rows[0], domain="peoplematters.in", email="writer@gopeoplematters.com")
    check("an email on a sibling domain is not flagged",
          "not this site" not in report.build_html([sibling], {}))
    freemail = dict(rows[0], domain="financegab.com", email="financegab07@gmail.com")
    check("a free mailbox on a small blog is not flagged",
          "not this site" not in report.build_html([freemail], {}))

    failed = [c for c in checks if not c[1]]
    for name, ok, detail in checks:
        print(("PASS  " if ok else "FAIL  ") + name + (("  [" + str(detail) + "]") if detail and not ok else ""))
    print("")
    print("%d checks, %d failed" % (len(checks), len(failed)))
    return 0 if not failed else 1


def rebuild_page(args):
    """Rewrite the page from the last run. No network, no searching."""
    rows = report.read_rows(os.path.join(args.out_dir, "latest.csv"))
    summary = report.read_summary(os.path.join(args.out_dir, "summary.json"))
    try:
        path = report.write_page(rows, summary, args.report,
                                 csv_source=os.path.join(args.out_dir, "latest.csv"))
    except Exception as exc:
        print("could not write the page: %s" % exc)
        return 1
    print("wrote %s from %d rows (last run %s)"
          % (path, len(rows), summary.get("run_at", "unknown")))
    return 0


def main(argv=None):
    args = parse_args(argv or sys.argv[1:])
    if args.selftest:
        return selftest()
    if args.report_only:
        return rebuild_page(args)

    log = (lambda *a, **k: None) if args.quiet else (lambda *a, **k: print(*a, **k))
    config = load_config(args.config)
    rows, summary = pipeline.run(config, args, log)
    if not rows:
        print("No sites scored. Check the engine lines above: a keyless run needs Google News or SearXNG to answer.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
