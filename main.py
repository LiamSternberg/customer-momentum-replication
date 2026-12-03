"""Build a customer-supplier link dataset from 10-K major-customer disclosures.

Run:    python main.py          full run over YEARS (set YEARS small for a first test)
        python main.py test     offline self-test of the text extraction, no network

The SEC wants a contact in the User-Agent. Set it once before running, e.g. in
PowerShell:   $env:SEC_USER_AGENT = "Your Name you@example.com"

Output (relative to the folder you run it from):
  data/raw/           every filing downloaded, cached so reruns never hit the SEC
  data/parts/         one links/rejected file per finished year, so reruns resume
  data/links.csv      one row per (supplier, customer, year) that passed every filter
  data/rejected.csv   every match thrown out, with the reason, for auditing the filters
  data/errors.log     anything that failed (a request, a filing); the run keeps going

Nothing in here raises on an SEC error. A failed request is retried, then logged,
and the run moves on. Check errors.log when it finishes.

Speed: downloads run on several threads behind one shared rate limiter (the SEC
allows 10 requests a second in total, however many threads ask), and the slow
part, turning HTML into text, runs on every CPU core. A finished year is never
redone; delete its files in data/parts/ to force it.
"""
import csv
import datetime as dt
import os
import re
import sys
import threading
import time
import warnings
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

import pycountry
import requests
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

try:  # lxml is much faster; fall back to the built-in parser if it isn't installed
    import lxml  # noqa: F401
    HTML_PARSER = "lxml"
except ImportError:
    HTML_PARSER = "html.parser"

# ============================================================== settings

USER_AGENT = os.environ.get("SEC_USER_AGENT", "")   # set it in your shell, see top
HEADERS = {"User-Agent": USER_AGENT}
SEARCH_URL = "https://efts.sec.gov/LATEST/search-index"
QUERY = '"accounted for" "of net sales"'
YEARS = range(2005, 2026)

RAW_DIR = "data/raw"
PARTS_DIR = "data/parts"
OUT_PATH = "data/links.csv"
REJECT_PATH = "data/rejected.csv"
ERROR_PATH = "data/errors.log"

MAX_RPS = 8          # requests per second across all threads (SEC limit: 10)
DOWNLOADERS = 8      # download threads; the rate limiter, not this, sets the pace
PARSERS = max(1, (os.cpu_count() or 2) - 1)   # processes turning HTML into links
RETRIES = 3          # attempts per request before logging it as failed
PAGE = 100           # hits per search page
MAX_PAGEABLE = 200   # the API returns 500 errors from page 3 on, so a query is
                     # only paged twice; bigger date ranges get split in half
MIN_PCT = 5.0        # below this it's not a "major customer"; real junk had 1.7, 2, 3
MAX_WORDS = 6        # real customer names are short; long captures are ALL-CAPS text
CUE_BEFORE = 300     # characters searched for a customer cue before each match
CUE_AFTER = 100      # ...and after it
TEXT_EXTS = (".htm", ".html", ".txt")   # anything else (.xml, .pdf, .jpg) is skipped

# ============================================================== patterns

WORD = r"[A-Z][A-Za-z0-9&.'\-]*"
SUFFIX = r"(?:,?\s+(?:Inc|Corp|Corporation|Co|Company|Ltd|LLC|L\.P|N\.V|plc|S\.A)\.?)?"
NAME = rf"(?P<name>{WORD}(?:\s+{WORD})*{SUFFIX})"
PCT = r"(?P<pct>\d+(?:\.\d+)?)%"
VERB = r"(?:accounted\s+for|comprised|represented|constituted|totaled|contributed|generated|made\s+up|was|were)"
OF_SALES = r"\s+of\s+(?:our\s+)?(?:total\s+)?(?:consolidated\s+)?(?:net\s+)?(?:sales|revenues?)"

PATTERNS = [
    # "Walmart accounted for approximately 20% of net sales" / "and Target 15% of net sales"
    re.compile(NAME + r",?\s+(?:" + VERB + r"\s+)?(?:approximately\s+)?" + PCT + OF_SALES),
    # "approximately 20% of net sales were to Walmart"
    re.compile(PCT + OF_SALES + r"\s+(?:was|were)\s+(?:made\s+)?(?:to|from|attributable\s+to)\s+" + NAME),
]

# A match only counts if the text around it talks about customers. This removes
# segments ("Water Transmission Group"), products ("Medical Products"), brands and
# vendors ("Fox Racing"), which all use the same "X% of net sales" wording.
CUSTOMER_CUE = re.compile(
    r"\b(customers?|clients?|sales\s+to|sold\s+to|shipments\s+to|revenues?\s+from|purchases\s+by)\b",
    re.IGNORECASE,
)

# Real customers with no stock. Kept, but flagged so the backtest can skip them.
GOVERNMENT = re.compile(
    r"\b(government|navy|army|air force|marine corps|department of|dod|dfas|federal|nasa|u\.s\. postal)\b",
    re.IGNORECASE,
)

# ============================================================== word lists
# All compared in lowercase. See DECISIONS.md for why each one is here.

# Stripped from the FRONT of a multi-word capture. Kept short on purpose: "First
# Solar" and "One Kings Lane" are real companies, so "first" and "one" are not here.
STRIP_LEADING = {
    "the", "our", "also", "however", "additionally", "approximately", "and", "or",
    "of", "in", "as", "during", "while", "since", "if", "when", "after", "before",
    "because", "although", "with", "for", "to",
}

# A capture that is ONLY one of these is rejected.
NOT_NAMES = STRIP_LEADING | {
    "one", "no", "each", "two", "three", "other", "another", "only", "first",
    "roughly", "geographically", "specifically", "about", "contents", "stores",
    "corporation", "company", "inc", "corp", "ltd", "lp", "world",
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
}

# Never part of a real customer's name: reject if they appear anywhere in it.
JUNK_WORDS = {
    "approximately", "net", "sales", "revenue", "revenues", "total", "percent",
    "customer", "customers", "over", "less", "more", "than", "segment", "segments",
    "division", "divisions", "oem", "oems", "distributors", "distribution",
    "dollars", "euros", "because", "although",
}

# Geographic revenue is not a customer. Whole-name match only, so "Japan Airlines"
# and "Texas Instruments" survive.
COUNTRIES = {c.name.lower() for c in pycountry.countries}
COUNTRIES |= {c.common_name.lower() for c in pycountry.countries if hasattr(c, "common_name")}
US_STATES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut",
    "delaware", "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa",
    "kansas", "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan",
    "minnesota", "mississippi", "missouri", "montana", "nebraska", "nevada",
    "new hampshire", "new jersey", "new mexico", "new york", "north carolina",
    "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island",
    "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont",
    "virginia", "washington", "west virginia", "wisconsin", "wyoming",
    "district of columbia", "washington, d.c.", "puerto rico",
}
REGIONS = {
    # country variants pycountry spells differently
    "u.s.", "u.s", "us", "usa", "u.s.a.", "united states", "america", "the americas",
    "americas", "south korea", "north korea", "korea", "taiwan", "russia", "soviet union",
    "uk", "great britain", "england", "hong kong", "macau", "vietnam", "iran", "syria",
    # continents and trade regions
    "europe", "eastern europe", "western europe", "asia", "asia pacific", "asia-pacific",
    "apac", "emea", "latam", "north america", "south america", "latin america",
    "central america", "middle east", "africa", "oceania", "australasia", "scandinavia",
    "the caribbean", "caribbean", "european union", "eu", "nafta",
    # how filings label "everywhere else"
    "domestic", "international", "foreign", "export", "exports", "overseas", "world",
    "rest of world", "rest of the world", "other countries", "other international",
    "international markets", "worldwide", "global", "other",
}
GEO = COUNTRIES | US_STATES | REGIONS

# Dropped when comparing names, so "Home Depot" and "Home Depot, Inc." are one customer.
SUFFIX_WORDS = {"inc", "corp", "corporation", "co", "company", "ltd", "llc", "lp", "plc", "the"}

# ============================================================== logging


def log(msg):
    """Print a problem and append it to errors.log. Never raises."""
    print("!!", msg)
    os.makedirs(os.path.dirname(ERROR_PATH), exist_ok=True)
    with open(ERROR_PATH, "a", encoding="utf-8") as f:
        f.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")


# ============================================================== SEC requests


class RateLimiter:
    """Hands out request slots so all threads together stay under MAX_RPS."""

    def __init__(self, per_second):
        self.gap = 1.0 / per_second
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next_at)
            self.next_at = at + self.gap
        time.sleep(at - now)

    def pause(self, seconds):
        """Hold every thread back, e.g. after the SEC says we are going too fast."""
        with self.lock:
            self.next_at = max(self.next_at, time.monotonic() + seconds)


LIMITER = RateLimiter(MAX_RPS)
_local = threading.local()


def session():
    """One keep-alive connection per thread: saves a TLS handshake per request."""
    if not hasattr(_local, "session"):
        _local.session = requests.Session()
        _local.session.headers.update(HEADERS)
    return _local.session


def get(url, params=None):
    """One HTTP request with retries. Returns the Response, or None after logging."""
    for attempt in range(1, RETRIES + 1):
        LIMITER.wait()
        try:
            resp = session().get(url, params=params, timeout=60)
        except requests.RequestException as e:
            resp, status = None, repr(e)
        else:
            status = resp.status_code
        if resp is not None and resp.ok:
            return resp
        if status in (403, 429):
            LIMITER.pause(60)        # throttled: everyone stops for a minute
        elif attempt < RETRIES:
            time.sleep(5 * attempt)  # back off, then try again
    log(f"request failed ({status}): {resp.url if resp is not None else url}")
    return None


def search_page(start, end, offset):
    """One page of search hits. Returns (total, hits) or (None, []) on failure."""
    params = {"q": QUERY, "forms": "10-K", "startdt": start, "enddt": end,
              "from": offset, "page": offset // PAGE + 1}
    resp = get(SEARCH_URL, params)
    if resp is None:
        return None, []
    try:
        data = resp.json()["hits"]
        return data["total"]["value"], data["hits"]
    except (ValueError, KeyError) as e:
        log(f"bad search response for {start}..{end} from={offset}: {e!r}")
        return None, []


def search(start, end):
    """Every hit filed between start and end (ISO date strings), never crashing.
    Ranges with too many hits to page are split in half. Failed ranges are
    split too, and a single failed day is logged and skipped."""
    total, hits = search_page(start, end, 0)
    if total is None or total > MAX_PAGEABLE:
        if start != end:
            d0, d1 = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
            mid = d0 + dt.timedelta(days=(d1 - d0).days // 2)
            return (search(start, mid.isoformat())
                    + search((mid + dt.timedelta(days=1)).isoformat(), end))
        if total is None:
            log(f"giving up on {start}: search failed repeatedly")
            return []
        print(f"warning: {total} hits on {start}; paging past {MAX_PAGEABLE} may fail")
    while len(hits) < total:
        _, page = search_page(start, end, len(hits))
        if not page or page[0]["_id"] == hits[0]["_id"]:
            log(f"paging stopped early for {start}..{end}: kept {len(hits)} of {total}")
            break
        hits.extend(page)
    return hits


def filing_url(hit):
    adsh, fname = hit["_id"].split(":", 1)
    cik = int(hit["_source"]["ciks"][0])  # int() drops leading zeros
    folder = adsh.replace("-", "")
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{folder}/{fname}"


def raw_path(hit):
    return os.path.join(RAW_DIR, hit["_id"].replace(":", "_"))


def download(hit):
    """Make sure the filing is on disk. Returns its path, or None on failure."""
    path = raw_path(hit)
    if not os.path.exists(path):
        resp = get(filing_url(hit))
        if resp is None:
            return None
        tmp = f"{path}.{threading.get_ident()}.tmp"   # never leave a half-written file
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(resp.text)
        os.replace(tmp, path)
    return path


# ============================================================== text


def html_to_text(html):
    text = BeautifulSoup(html, HTML_PARSER).get_text(" ")
    # Page headers land mid-sentence ("... Table of Contents 37% of net sales").
    text = re.sub(r"table\s+of\s+contents", " ", text, flags=re.IGNORECASE)
    # Fancy dashes and apostrophes break names like "Wal–Mart" and "Lowe’s".
    text = re.sub(r"[‐-―]", "-", text)
    text = re.sub(r"[‘’]", "'", text)
    # A missing space after a period glues words together ("Inc.comprised").
    text = re.sub(r"(?<=[A-Za-z])\.(?=[a-z])", ". ", text)
    text = re.sub(r"\s+", " ", text)  # collapse line breaks and spacing
    # A name split across two HTML tags comes out as "Wal- Mart": rejoin it.
    return re.sub(r"(?<=\w)-\s+(?=[A-Z])", "-", text)


def clean_name(raw, name_first=False):
    """Return (name, None) for a plausible customer, or (None, reason) for junk.
    name_first: the name came BEFORE the rest of the capture (reversed pattern)."""
    # A name can't cross a sentence boundary. Split on a period that ends a
    # lowercase word ("Costco. Whole Foods") but not on "U.S." or "Co.".
    parts = re.split(r"(?<=[a-z]{2})\.\s+", raw)
    raw = parts[0] if name_first else parts[-1]
    # "Schuh Group The Schuh Group" -> "Schuh Group"
    raw = re.split(r"\s+The\s+", raw)[-1]

    words = raw.split()
    while len(words) > 1 and words[0].lower().strip(".,") in STRIP_LEADING:
        words.pop(0)
    if not words:
        return None, "empty"
    if len(words) > MAX_WORDS:
        return None, "too long"
    if len(words) == 1 and words[0].lower().strip(".,") in NOT_NAMES:
        return None, "not a name"
    if any(w.lower().strip(".,") in JUNK_WORDS for w in words):
        return None, "junk word"
    name = " ".join(words)
    if name.lower() in GEO or name.lower().rstrip(".,") in GEO:
        return None, "geography"
    return name, None


def name_key(name):
    """Comparison key: lowercase, no punctuation, no corporate suffixes."""
    words = re.sub(r"[^a-z0-9 ]", " ", name.lower()).split()
    return " ".join(w for w in words if w not in SUFFIX_WORDS)


def same_customer(key, seen):
    """'L3Harris' and 'L3Harris Technologies' are the same customer."""
    return any(key == k or key.startswith(k + " ") or k.startswith(key + " ") for k in seen)


def extract(text):
    """Yield (name, pct, context, is_government, reject_reason) for every match."""
    seen = set()
    matches = sorted((m for p in PATTERNS for m in p.finditer(text)), key=lambda m: m.start())
    for m in matches:
        context = text[max(0, m.start() - CUE_BEFORE): m.end() + CUE_AFTER]
        pct = float(m.group("pct"))
        reversed_form = m.start("name") > m.start("pct")  # "...were to Walmart"
        name, reason = clean_name(m.group("name"), name_first=reversed_form)
        if name is None:
            yield m.group("name"), pct, context, False, reason
            continue
        if not (MIN_PCT <= pct <= 100):
            yield name, pct, context, False, "percent out of range"
            continue
        if not CUSTOMER_CUE.search(context):
            yield name, pct, context, False, "no customer cue"
            continue
        key = name_key(name)
        if same_customer(key, seen):
            # First mention wins: filings repeat prior-year numbers later in the text.
            yield name, pct, context, False, "duplicate in filing"
            continue
        seen.add(key)
        yield name, pct, context, bool(GOVERNMENT.search(name)), None


def is_amendment(hit):
    src = hit["_source"]
    forms = [src.get("form") or ""] + list(src.get("root_forms") or [])
    return any(f.endswith("/A") for f in forms)


def dedupe_year(rows):
    """One row per (supplier, customer, pct) per year, keeping the earliest filing.
    Catches refiled 10-Ks that repeat the same disclosure, while keeping a late
    fiscal-year filing whose numbers actually changed."""
    rows.sort(key=lambda r: r["file_date"])
    out, seen = [], {}  # (supplier, pct) -> customer keys already written
    for r in rows:
        keys = seen.setdefault((r["supplier_cik"], r["pct"]), set())
        if not same_customer(name_key(r["customer"]), keys):
            keys.add(name_key(r["customer"]))
            out.append(r)
    return out


# ============================================================== main

FIELDS = ["supplier_cik", "supplier_name", "file_date", "customer", "pct",
          "is_government", "accession", "context"]


def parse_filing(job):
    """Runs in a worker process: one cached filing -> (kept rows, rejected rows, error)."""
    path, base = job
    try:
        with open(path, encoding="utf-8") as f:
            text = html_to_text(f.read())
    except Exception as e:
        return [], [], repr(e)
    kept, rejected = [], []
    for name, pct, context, is_gov, reason in extract(text):
        row = dict(base, customer=name, pct=pct, is_government=int(is_gov), context=context)
        if reason is None:
            kept.append(row)
        else:
            rejected.append(dict(row, is_government="", reason=reason))
    return kept, rejected, None


REJECT_FIELDS = FIELDS[:-1] + ["reason", "context"]


def part_paths(year):
    return (os.path.join(PARTS_DIR, f"links_{year}.csv"),
            os.path.join(PARTS_DIR, f"rejected_{year}.csv"))


def write_csv(path, fields, rows):
    """Write to a temp file and rename, so a file that exists is always complete."""
    with open(path + ".tmp", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(path + ".tmp", path)


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def seed_parts():
    """First run of this version: split the links.csv / rejected.csv an older run
    left behind into per-year parts, so those years are not scraped again. Only
    years present in links.csv are used: the old version wrote a year to
    links.csv when, and only when, that year had finished."""
    if os.path.isdir(PARTS_DIR) or not os.path.exists(OUT_PATH):
        os.makedirs(PARTS_DIR, exist_ok=True)
        return
    links = read_csv(OUT_PATH)
    rejected = read_csv(REJECT_PATH) if os.path.exists(REJECT_PATH) else []
    os.makedirs(PARTS_DIR)
    for year in sorted({r["file_date"][:4] for r in links}):
        links_path, reject_path = part_paths(year)
        write_csv(reject_path, REJECT_FIELDS, [r for r in rejected if r["file_date"][:4] == year])
        write_csv(links_path, FIELDS, [r for r in links if r["file_date"][:4] == year])
        print(f"{year}: kept from the earlier run")


def run_year(year, parsers):
    hits = search(f"{year}-01-01", f"{year}-12-31")
    hits = [h for h in hits
            if h["_id"].split(":", 1)[1].lower().endswith(TEXT_EXTS) and not is_amendment(h)]
    print(f"{year}: {len(hits)} filings to read")

    with ThreadPoolExecutor(DOWNLOADERS) as pool:
        paths = list(pool.map(download, hits))       # failures already logged
    jobs = []
    for hit, path in zip(hits, paths):
        if path is not None:
            src = hit["_source"]
            jobs.append((path, {"supplier_cik": src["ciks"][0],
                                "supplier_name": src["display_names"][0],
                                "file_date": src["file_date"],
                                "accession": hit["_id"].split(":")[0]}))
    print(f"{year}: {len(jobs)} on disk, extracting")

    kept, rejected = [], []
    # map() returns results in input order, so the output does not depend on timing
    for n, (job, result) in enumerate(zip(jobs, parsers.map(parse_filing, jobs, chunksize=8)), 1):
        k, r, error = result
        if error:
            log(f"could not parse {job[0]}: {error}")
        kept.extend(k)
        rejected.extend(r)
        if n % 250 == 0:
            print(f"  {n}/{len(jobs)} processed, {len(kept)} links so far")
    links = dedupe_year(kept)
    links_path, reject_path = part_paths(year)
    write_csv(reject_path, REJECT_FIELDS, rejected)
    write_csv(links_path, FIELDS, links)             # written last: marks the year done
    print(f"{year}: {len(links)} links written")


def run():
    if not USER_AGENT:
        print('Set SEC_USER_AGENT first (the SEC requires a contact), e.g. in PowerShell:\n'
              '  $env:SEC_USER_AGENT = "Your Name you@example.com"')
        return
    os.makedirs(RAW_DIR, exist_ok=True)
    seed_parts()
    this_year = dt.date.today().year
    with ProcessPoolExecutor(PARSERS) as parsers:
        for year in YEARS:
            done = all(os.path.exists(p) for p in part_paths(year))
            if done and year < this_year:            # the current year keeps growing
                print(f"{year}: already done")
                continue
            run_year(year, parsers)

    links, rejected = [], []
    for year in YEARS:
        links_path, reject_path = part_paths(year)
        if os.path.exists(links_path):
            links.extend(read_csv(links_path))
            rejected.extend(read_csv(reject_path))
    write_csv(OUT_PATH, FIELDS, links)
    write_csv(REJECT_PATH, REJECT_FIELDS, rejected)
    print(f"Wrote {len(links)} links to", os.path.abspath(OUT_PATH))
    print("Wrote", os.path.abspath(REJECT_PATH))
    print("Problems, if any, are in", os.path.abspath(ERROR_PATH))


def selftest():
    """Offline check of the extraction logic. Run: python main.py test"""
    html = """<p>Sales to our largest customers: During fiscal 2025, Wal-Mart Stores,
    Inc.comprised 20% of net sales, Target Corporation represented 11% of net sales
    and RTX Corporation 31% of net sales. During fiscal 2024, RTX Corporation 27% of
    net sales. The United States Government accounted for 15% of net sales.
    Approximately 23% of net sales were to Costco.</p>
    <p>Our Water Transmission Group accounted for 59% of net sales. Sales in Europe
    accounted for 30% of net sales and U.S. 46% of net sales. Timken Co. accounted
    for 3% of net sales to customers.</p>"""
    text = html_to_text(html)
    print("Parser:", HTML_PARSER)
    for name, pct, _, gov, reason in extract(text):
        flag = "KEEP" if reason is None else "drop"
        print(f"  {flag}  {name!r:28} {pct:>5}  gov={int(gov)}  {reason or ''}")
    print("Expected KEEP: Wal-Mart Stores, Inc. / Target Corporation / RTX Corporation 31 /"
          " United States Government (gov=1) / Costco. Everything else drop.")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        selftest()
    else:
        run()