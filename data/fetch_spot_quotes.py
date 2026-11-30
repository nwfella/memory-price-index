"""Fetch + parse TrendForce weekly spot-price posts (absolute quotes).

Outputs spot_series.csv with, per post:
  obs_date, ddr4_mainstream_usd, nand512_tlc_usd, source_url

Parsing rules learned from the actual article text:
  "... mainstream chips (i.e., DDR4 1Gx8 3200MT/s) has increased by 0.55% from
   US$46.79 last week (October 21) to US$47.04 this week (October 27)."
  -> the CURRENT value is the one immediately followed by "this week (Month D)".
  "Spot prices of 512Gb TLC wafers dropped by 9.19% this week (October 26),
   with average quotations arriving at US$16.883."
"""
import re, json, csv, ssl, time, urllib.request, os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
MONTHS = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"], 1)}
MONTHS.update({"Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "Jun": 6, "Jul": 7,
               "Aug": 8, "Sep": 9, "Sept": 9, "Oct": 10, "Nov": 11, "Dec": 12})
# a healthy re-parse yields ~40 priced weekly quotes; below this the upstream
# answer is degraded and the existing history must survive untouched
MIN_PRICED = 20


def _ctx():
    """Some conda installs export a stale SSL_CERT_FILE that fails DigiCert chains
    with 'self-signed certificate in certificate chain'. Prefer certifi when present."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def get(url, tries=2):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=35, context=_ctx()) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            time.sleep(1 + 2 * i)
    raise last



def clean(html):
    t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S | re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    t = t.replace("&nbsp;", " ").replace("&amp;", "&").replace("&#39;", "'")
    return re.sub(r"\s+", " ", t)


def parse(url):
    try:
        return _parse(url)
    except Exception as e:
        return {"url": url, "article_date": None, "obs_date": None, "ddr4_mainstream_usd": None,
                "nand512_tlc_usd": None, "ddr4_pct_change": None, "nand_pct_change": None,
                "title": "", "err": "PARSE:" + str(e)[:80], "nand_ctx": "", "ddr4_ctx": ""}


ISO_DATE = r"([A-Z][a-z]{2,9})\.?\s*(\d{1,2})"

# "Nov. 16" / "Sept. 2" — the dot belongs to the abbreviation, not the sentence.
# Matched against the text BEFORE the dot, so the pattern ends on the abbreviation.
MONTH_ABBR_AT_END = re.compile(r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)$")


def _sentence_around(txt, idx, span=420):
    """Text from idx forward to the next real sentence end (capped at span chars).

    A dot closing a month abbreviation ("Nov. 16") is NOT a sentence end. Cutting there
    truncated the sentence before the price, which on the 25 Nov 2026 post dropped the
    512Gb TLC quote entirely (the chart's NAND series froze on 9 Nov) and made DDR4 fall
    back to the prior week's number. Skip abbreviation dots, then take the first real one.
    """
    chunk = txt[idx:idx + span]
    for m in re.finditer(r"\.\s", chunk):
        if m.start() <= 20:
            continue
        if MONTH_ABBR_AT_END.search(chunk[:m.start()]):
            continue
        return chunk[:m.start() + 1]
    return chunk


def _money_in(s):
    """Pick the CURRENT-week figure out of a sentence.

    The last-resort "take the final US$ amount" branch is only safe once a sentence
    boundary is trustworthy: a truncated sentence ending in "... from US$44.03 last
    week (Nov." would hand back the PRIOR week's price, which is how the 25 Nov 2026
    DDR4 point came out as 44.03 instead of 43.32.
    """
    for pat in (
        r"to\s+US\$(\d+(?:\.\d+)?)\s+this week",          # "from US$x last week to US$y this week"
        r"US\$(\d+(?:\.\d+)?)\s+this week",               # "to US$y this week"
        r"quotations arriving (?:at|to) US\$(\d+(?:\.\d+)?)",  # NAND phrasing
        r"arriving (?:at|to) US\$(\d+(?:\.\d+)?)",
        r"decreased to\s+US\$(\d+(?:\.\d+)?)",
        r"to\s+US\$(\d+(?:\.\d+)?)",
    ):
        m = re.search(pat, s)
        if m and m.groups():
            return float(m.group(1))
    # No current-week phrasing: only trust a lone amount if the sentence does not
    # contrast it against "last week" (in which case the amount IS last week's).
    if "last week" in s:
        return None
    amounts = re.findall(r"US\$(\d+(?:\.\d+)?)", s)
    return float(amounts[-1]) if amounts else None


def _week_date(s, year):
    m = re.search(r"this week\s*\(" + ISO_DATE + r"\)", s) or re.search(r"\(" + ISO_DATE + r"\)", s)
    if not m:
        return None
    mi = MONTHS.get(m.group(1).rstrip("."))
    if not mi:
        return None
    return f"{year}-{mi:02d}-{int(m.group(2)):02d}"


def _clamp_session(d, art):
    """TrendForce quotes the *previous* week's session, so a session date belongs in
    [article - 21d, article]. Anything outside that is a mis-parse (wrong month, wrong
    year at a rollover): drop the date so the builder falls back to the article date
    instead of plotting a real price under a wrong week."""
    if not d or not art:
        return d
    try:
        dd = datetime.strptime(d, "%Y-%m-%d")
        ad = datetime.strptime(art, "%Y-%m-%d")
    except Exception:
        return d
    if ad - timedelta(days=21) <= dd <= ad:
        return d
    return None


def _parse(url):
    art = re.search(r"/news/(\d{4})[-/](\d{2})[-/](\d{2})/", url)
    row = {"url": url,
           "article_date": f"{art.group(1)}-{art.group(2)}-{art.group(3)}" if art else None,
           "ddr4_date": None, "nand_date": None, "obs_date": None,
           "ddr4_mainstream_usd": None, "nand512_tlc_usd": None,
           "ddr4_pct_change": None, "nand_pct_change": None,
           "title": "", "err": None, "ddr4_ctx": "", "nand_ctx": ""}
    try:
        html = get(url)
    except Exception as e:
        row["err"] = str(e)[:120]
        return row

    t = clean(html)
    y = int(row["article_date"][:4]) if row["article_date"] else 2026
    title = re.search(r'"headline"\s*:\s*"([^"]+)"', html) or re.search(r"<title>([^<]+)", html)
    row["title"] = (title.group(1) if title else "")[:120]

    # ---- DDR4 mainstream chip: anchor on the benchmark sentence ----
    for anchor in ("mainstream chips", "mainstream DDR4", "DDR4 1Gx8 3200"):
        idx = t.find(anchor)
        if idx < 0:
            continue
        s = _sentence_around(t, idx)
        val = _money_in(s)
        if val and 3 < val < 200:
            row["ddr4_mainstream_usd"] = val
            row["ddr4_date"] = _clamp_session(_week_date(s, y), row["article_date"])
            row["ddr4_ctx"] = s[:240]
            pcm = re.search(r"(-?\d+(?:\.\d+)?)%", s)
            if pcm:
                row["ddr4_pct_change"] = float(pcm.group(1))
            break

    # ---- 512Gb TLC wafer spot: first occurrence that actually carries a price ----
    for m in re.finditer(r"512Gb TLC", t):
        s = _sentence_around(t, m.start())
        val = _money_in(s)
        if val and 0.5 < val < 60:
            row["nand512_tlc_usd"] = val
            row["nand_date"] = _clamp_session(_week_date(s, y), row["article_date"])
            row["nand_ctx"] = s[:240]
            pcm = re.search(r"(-?\d+(?:\.\d+)?)%", s)
            if pcm:
                row["nand_pct_change"] = float(pcm.group(1))
            break

    row["obs_date"] = row["ddr4_date"] or row["nand_date"] or row["article_date"]
    return row


if __name__ == "__main__":
    urls = [u.strip() for u in open("spot_urls.txt", encoding="utf-8") if u.strip()]
    # normalise: force https + www + trailing slash, fix YYYY-MM-DD style dates
    norm = []
    for u in urls:
        u = u.replace("http://", "https://")
        u = re.sub(r"https://trendforce\.com", "https://www.trendforce.com", u)
        u = re.sub(r"/news/(\d{4})-(\d{2})-(\d{2})/", r"/news/\1/\2/\3/", u)
        if not u.endswith("/"):
            u += "/"
        norm.append(u)
    norm = sorted(set(norm))
    print(f"{len(norm)} urls")
    with ThreadPoolExecutor(max_workers=6) as ex:
        rows = list(ex.map(parse, norm))
    rows = [r for r in rows if not r["err"] or r["ddr4_mainstream_usd"] or r["nand512_tlc_usd"]]
    rows.sort(key=lambda r: r["obs_date"] or "")
    priced = sum(1 for r in rows if r["ddr4_mainstream_usd"] or r["nand512_tlc_usd"])
    if priced < MIN_PRICED:
        # Upstream refused us (TLS/DNS/throttle): leave the last good history in place
        # instead of rewriting the CSV with an empty table. The chart keeps its points
        # and the retail series can still publish downstream.
        print(f"DEGRADED: only {priced} priced posts (need {MIN_PRICED}) — "
              f"spot_series.csv left untouched")
        print(f"{priced} DDR4 points, {priced} priced rows overall")
        raise SystemExit(0)
    # ---- freshness self-check ------------------------------------------------
    # A post that parsed one series but not the other is the signature of a layout
    # change, and it freezes that one series on the chart while every other series
    # keeps moving (the 512Gb TLC line silently ended on 9 Nov 2026 this way).
    dated = [r for r in rows if r["article_date"]]
    for r in sorted(dated, key=lambda r: r["article_date"])[-3:]:
        print("   check %s  DDR4 %s  NAND512 %s  %s" % (
            r["article_date"],
            ("$%.3f" % r["ddr4_mainstream_usd"]) if r["ddr4_mainstream_usd"] else "MISSING",
            ("$%.3f" % r["nand512_tlc_usd"]) if r["nand512_tlc_usd"] else "MISSING",
            r["url"].rstrip("/").rsplit("/", 1)[-1][:52]))
    newest = max(dated, key=lambda r: r["article_date"]) if dated else None
    if newest:
        for field, label in (("ddr4_mainstream_usd", "DDR4"), ("nand512_tlc_usd", "NAND512")):
            if newest[field]:
                continue
            prior = [r for r in dated if r["article_date"] < newest["article_date"] and r[field]]
            if prior:
                print("   WARN: %s did not parse on the newest post %s, though it parsed on %s "
                      "— parser drift, the chart will lag"
                      % (label, newest["article_date"], max(p["article_date"] for p in prior)))

    with open("spot_series.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["obs_date", "ddr4_date", "nand_date", "article_date", "ddr4_mainstream_usd",
                                          "ddr4_pct_change", "nand512_tlc_usd",
                                          "nand_pct_change", "url", "title"])
        w.writeheader()
        for r in rows:
            w.writerow({k: r[k] for k in w.fieldnames})
    json.dump(rows, open("spot_posts.json", "w", encoding="utf-8"), indent=1)
    print(f"{sum(1 for r in rows if r['ddr4_mainstream_usd'])} DDR4 points, "
          f"{sum(1 for r in rows if r['nand512_tlc_usd'])} NAND points")
    for r in rows:
        print(f"{r['obs_date']}  DDR4 ${r['ddr4_mainstream_usd'] or '-':>8}  "
              f"NAND512 ${r['nand512_tlc_usd'] or '-':>8}  {r['title'][:50]}")
