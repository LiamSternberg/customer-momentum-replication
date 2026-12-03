"""Out-of-sample check of Cohen & Frazzini (2008), "Economic Links and Predictable
Returns", using the customer-supplier links in data/links.csv and CRSP returns.

Run:    python verify.py fetch         once: pull what is needed from CRSP via WRDS
        python verify.py fetch-yahoo   once: the free alternative, Yahoo Finance
        python verify.py               the tests, offline, from the cached data
                                       (CRSP if it was fetched, otherwise Yahoo)

Without a WRDS account only the Yahoo route is open, and it is weaker in three
ways that no code can fix: Yahoo only carries firms that are still listed today
(survivorship bias), it has no historical share counts (so portfolios are
equal-weighted only), and foreign customers' returns are in local currency.

The paper's claim: a supplier's stock return is predictable from its major
customers' return in the previous month. Sorting suppliers into quintiles on
last month's customer return and going long the top / short the bottom earned
about 1.55% per month in abnormal returns over 1980-2004 (value-weighted).

"fetch" needs a WRDS account with CRSP (and, to match suppliers by CIK, the
CRSP/Compustat Merged link). It asks for your WRDS username and password, or
reads WRDS_USERNAME and a pgpass file, and WRDS may send a Duo push to approve.
It runs five queries in total, restricted to the firms in links.csv, and caches
the answers in data/crsp/, so nothing is downloaded twice.

What the test does
  1. Matches suppliers to CRSP permnos by SEC CIK (falling back to the ticker
     EDGAR shows), and customers by the hand-made name -> ticker map below,
     using the ticker each firm had on the day the 10-K was filed.
  2. Uses CRSP monthly returns with delisting returns, so firms that were
     acquired or went bankrupt stay in the sample until they leave the tape.
  3. Each month, sorts suppliers (common stock, price >= $5) into quintiles on
     their customers' return that month and holds them the next month, both
     value- and equal-weighted.
  4. Student's t-test on the monthly High-Low return, factor alphas, and
     cross-sectional regressions.

The primary test is value-weighted quintiles with CRSP data and equal-weighted
quintiles with Yahoo data: High minus Low, two-sided t-test at the 5% level.
Everything else is reported as robustness.

Remaining departures from the paper: links are dated by 10-K filing date and
used for 12 months from the filing month (the paper lags fiscal year-end by six
months); customers without a US listing are dropped; and the link data comes
from a text scrape, not the Compustat segment files.
"""
import argparse
import csv
import getpass
import io
import os
import re
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests
import statsmodels.api as sm
from scipy import stats

LINKS_PATH = "data/links.csv"
CRSP_DIR = "data/crsp"
YAHOO_DIR = "data/yahoo"
YAHOO_START, YAHOO_END = "2004-06-01", "2026-11-30"
FACTOR_DIR = "data/factors"
RESULT_DIR = "data/results"

WRDS = {"host": "wrds-pgdata.wharton.upenn.edu", "port": 9737, "dbname": "wrds",
        "sslmode": "require", "connect_timeout": 180}
HEADERS = {"User-Agent": "Mozilla/5.0"}   # for Ken French's site only
CRSP_START = "2004-12-01"
LINK_LIFE = 12        # months a disclosed link stays in use
MIN_PRICE = 5.0       # supplier price at formation, as in the paper
MIN_STOCKS = 15       # months with fewer sortable suppliers are skipped
N_BINS = 5
COMMON = (10, 11)     # CRSP share codes for ordinary common stock (suppliers)
CUSTOMER_KINDS = (1, 3)   # first digit of the share code a customer may have:
                          # 1 = ordinary shares, 3 = ADRs. Funds and ETFs (7) are refused.
# Yahoo occasionally reports a price in the wrong units for one month, which
# shows up as a return of several thousand percent. A monthly return above
# +500% is treated as such an error and dropped. The printed sensitivity run
# shows how many observations this removes and what a tighter or no cut does.
YAHOO_MAX_RET = 5.0

# ============================================================== customer map
# CRSP ticker(s) -> customer names as they appear in links.csv (compared via
# name_key). Where a firm changed ticker, every ticker it used is listed, oldest
# first; the one in force on the filing date picks the permno, so a recycled
# ticker can never match the wrong firm. Subsidiaries and divisions go to the
# listed parent. Private firms, government bodies, joint ventures, firms with no
# US listing (BMW, Samsung, Airbus, SKF, ...), junk captures ("We", segments,
# products) and anything too ambiguous to place are absent, so those links are
# unused. data/results/customer_matches.csv lists the company each name was
# matched to.

CUSTOMER_TICKERS = {
    "WMT": ["Wal-Mart", "Wal Mart", "Walmart", "Wal-Mart Stores", "Walmart Stores", "Sam's Club"],
    "HD": ["Home Depot", "Home Depot Waterworks Supply"],
    "TGT": ["Target"],
    "BA": ["Boeing"],
    "GM": ["GM"],
    "PEP": ["PepsiCo", "Frito-Lay"],
    "F": ["Ford", "Ford Motor"],
    "BRK": ["McLane"],
    "FD M": ["Macy's", "Federated"],
    "CMCSA": ["Comcast"],
    "LMT": ["Lockheed Martin"],
    "HPQ": ["Hewlett-Packard", "Hewlett Packard", "HP"],
    "AAPL": ["Apple"],
    "CAT": ["Caterpillar"],
    "NVS": ["Novartis", "Novartis Pharma AG"],
    "COST": ["Costco", "Costco Wholesale"],
    "GOLF": ["Acushnet"],
    "ELY MODG": ["Callaway Golf"],
    "MOT MSI": ["Motorola"],
    "MCK": ["McKesson", "McKesson Medical Surgical"],
    "AMZN": ["Amazon"],
    "BBY": ["Best Buy"],
    "VZ": ["Verizon", "Verizon Communications", "Verizon Wireless"],
    "GE": ["General Electric", "GE", "GE Transportation"],
    "KNM": ["Konami"],
    "SHW": ["Sherwin-Williams"],
    "AVT": ["Avnet"],
    "MAS": ["Behr Process"],
    "SI": ["Siemens"],
    "EK KODK": ["Kodak", "Eastman Kodak"],
    "TXN": ["Texas Instruments"],
    "NOC": ["Northrop Grumman"],
    "HON": ["Honeywell", "Honeywell International"],
    "ABC COR": ["AmerisourceBergen"],
    "MSFT": ["Microsoft"],
    "KR": ["Kroger"],
    "COF": ["Capital One"],
    "NOK": ["Nokia"],
    "AA ARNC HWM": ["Alcoa"],
    "AMAT": ["Applied Materials"],
    "ARW": ["Arrow Electronics"],
    "ASX": ["ASE"],
    "AZN": ["AstraZeneca"],
    "T": ["AT&T"],
    "SBC T": ["SBC Communications", "Cingular Wireless"],
    "ALV": ["Autoliv"],
    "AZO": ["AutoZone"],
    "BAY": ["Bayer"],
    "BSX": ["Boston Scientific"],
    "CAH": ["Cardinal Health"],
    "CDWC CDW": ["CDW"],
    "CTL LUMN": ["CenturyLink"],
    "CVX": ["Chevron"],
    "CHL": ["China Mobile"],
    "CHA": ["China Telecom"],
    "CHU": ["China Unicom"],
    "CSCO": ["Cisco", "Cisco Systems"],
    "CLX": ["Clorox"],
    "KO": ["Coca-Cola"],
    "CAG": ["ConAgra Foods"],
    "CBRL": ["Cracker Barrel", "CRBL"],
    "CVS": ["CVS Caremark", "CVS Health"],
    "DCX DAI": ["DaimlerChrysler", "Daimler Chrysler"],
    "DA": ["Danone"],
    "DVA": ["DaVita", "DaVita Healthcare Partners"],
    "DIS": ["Disney"],
    "DG": ["Dollar General"],
    "SATS": ["EchoStar"],
    "XOM": ["ExxonMobil"],
    "FCAU STLA": ["FCA", "Stellantis"],
    "FSLR": ["First Solar"],
    "GME": ["GameStop"],
    "GSK": ["GlaxoSmithKline", "GSK", "GSK. GSK"],
    "GOOG GOOGL": ["Google"],
    "GPK": ["Graphic Packaging"],
    "GD": ["Gulfstream"],
    "HDI HOG": ["Harley Davidson"],
    "HSIC": ["Henry Schein", "Schein"],
    "IBM": ["IBM"],
    "IFF": ["IFF", "International Flavor"],
    "IFX": ["Infineon Technologies AG"],
    "INTC": ["Intel"],
    "IP": ["International Paper"],
    "JBHT": ["J.B. Hunt Transportation Services"],
    "JCI": ["Johnson Controls"],
    "KMB": ["Kimberly-Clark"],
    "KLAC": ["KLA Tencor"],
    "KSS": ["Kohl's"],
    "KPN": ["KPN Telecom B.V."],
    "LZB": ["La-Z-Boy", "La-Z-Boy Incorporated"],
    "LRCX": ["Lam Research"],
    "LW": ["Lamb Weston Holdings"],
    "LPL": ["LG Display"],
    "LLY": ["Lilly"],
    "LTD LB BBWI": ["Limited Brands"],
    "LOW": ["Lowe's"],
    "MDT": ["Medtronic", "Medtronic Xomed"],
    "MU": ["Micron Technology"],
    "GPC": ["Motion Industries", "NAPA"],
    "NTAP": ["NetApp"],
    "ODP": ["Office Depot"],
    "OI": ["Owens-Illinois"],
    "PCAR": ["Paccar"],
    "PRGO": ["Perrigo"],
    "PHG": ["Philips Medical Systems", "Philips Medical Systems Nederland B.V."],
    "POOL": ["Pool"],
    "PG": ["P&G. P&G", "Gamble"],
    "QCOM": ["Qualcomm"],
    "SNY": ["Sanofi"],
    "SLB": ["Schlumberger"],
    "SNDR": ["Schneider National"],
    "STM": ["STMicroelectronics", "ST Microelectronics", "STMicroelectronics N.V."],
    "SMCI": ["Supermicro Computer"],
    "SYMC NLOK GEN": ["Symantec"],
    "SYY": ["Sysco"],
    "TMUS": ["T-Mobile"],
    "TEVA": ["Teva Pharmaceutical Industries"],
    "TKR": ["Timken"],
    "TJX": ["TJX Companies"],
    "UNFI": ["United Natural Foods", "UNFI"],
    "UTX RTX": ["United Technologies", "Raytheon Technologies", "RTX"],
    "WDC": ["Western Digital", "HGST"],
    "WHR": ["Whirlpool"],
    "YUM": ["KFC"],
    "AMRC": ["Ameresco"],
    "DNOW": ["DNOW"],
    "ONEW": ["OneWater Marine"],
    "COKE": ["Coca-Cola Consolidated"],
    "CNMD": ["ConMed Linvatec", "Linvatec"],
    "CMI": ["Cummins"],
    "ISRG": ["Intuitive Surgical SARL"],
    "LHX": ["L3Harris"],
    "NTNX": ["Nutanix"],
    "PFE": ["Pfizer"],
    "QVCA QRTEA": ["QVC"],
    "SO": ["Southern"],
    "MPC": ["Speedway"],
    "BPOP": ["Banco Popular"],
    "DELL": ["Dell"],
}

# Since acquired, taken private or bankrupt: on CRSP until they left, absent
# from Yahoo.
DELISTED_CUSTOMERS = {
    "RTN": ["Raytheon"],
    "WFMI WFM": ["Whole Foods Market"],
    "TWC": ["Time Warner Cable"],
    "ALU": ["Alcatel-Lucent"],
    "LU": ["Lucent Technologies International"],
    "XIDE": ["Exide Technologies"],
    "NAV": ["Navistar", "International Truck"],
    "RSH": ["RadioShack"],
    "TECD": ["Tech Data"],
    "OATS": ["Wild Oats Markets"],
    "JCP": ["J.C. Penney", "JC Penney", "JCPenney"],
    "BGC": ["General Cable"],
    "COL": ["Rockwell Collins"],
    "GR": ["Goodrich", "Goodrich Landing Gear"],
    "ARG": ["Airgas"],
    "AXE": ["Anixter International"],
    "ATK": ["ATK"],
    "ATML": ["Atmel"],
    "BWLD": ["Buffalo Wild Wings"],
    "COV": ["Covidien"],
    "DF": ["Dean Foods"],
    "FDO": ["Family Dollar"],
    "FINL": ["Finish Line"],
    "GTW": ["Gateway"],
    "DNA": ["Genentech"],
    "GMCR": ["GMCR", "Green Mountain Coffee Roasters"],
    "HDS": ["HD Supply"],
    "IM": ["Ingram Micro"],
    "JNPR": ["Juniper"],
    "LLL": ["L-3 Communications"],
    "MFRM": ["Mattress Firm"],
    "MXIM": ["Maxim Integrated Products"],
    "MXO": ["Maxtor"],
    "MAY": ["May Department Stores"],
    "JWN": ["Nordstrom"],
    "NT": ["Nortel"],
    "OMX": ["OfficeMax"],
    "QLGC": ["QLogic"],
    "SWY": ["Safeway"],
    "SNDK": ["SanDisk"],
    "SHLD": ["Sears"],
    "SUNW JAVA": ["Sun Microsystems"],
    "STP": ["Suntech Power Holdings Co."],
    "TRW": ["TRW Automotive"],
    "VRTV": ["Veritiv"],
    "WAG WBA": ["Walgreen", "Walgreens"],
    "WWAV": ["WhiteWave Foods"],
    "WIN": ["Windstream"],
    "EC": ["Engelhard"],
    "CHIR": ["Chiron"],
    "WYE": ["Wyeth Pharmaceuticals"],
    "FEIC": ["FEI"],
    "HET": ["Harrah's"],
}

# Customers with no US listing: not on CRSP, but Yahoo has their home listing
# (returns in local currency). Keys are Yahoo symbols.
FOREIGN_CUSTOMERS = {
    "BMW.DE": ["BMW"],
    "BA.L": ["BAE Systems", "BAE Systems Australia"],
    "AIR.PA": ["Airbus S.A.S."],
    "ALO.PA": ["Alstom"],
    "BAS.DE": ["BASF"],
    "BBD-B.TO": ["Bombardier"],
    "ATD.TO": ["Couche-Tard"],
    "ELUX-B.ST": ["Electrolux"],
    "2317.TW": ["Hon Hai"],
    "2356.TW": ["Inventec"],
    "IPN.PA": ["Ipsen", "Ipsen Pharma SAS"],
    "8001.T": ["Itochu"],
    "KOG.OL": ["Kongsberg"],
    "047810.KS": ["Korea Aerospace Industries"],
    "0992.HK": ["Lenovo"],
    "ROG.SW": ["Roche"],
    "005930.KS": ["Samsung", "Samsung Electronics", "Samsung Electonics", "Samsung Display"],
    "SKF-B.ST": ["SKF"],
    "4005.T": ["Sumitomo Chemical"],
    "VOW3.DE": ["Volkswagen", "VW", "Volkswagen AG"],
    "6752.T": ["Panasonic"],
    "6367.T": ["Daikin Industries"],
}

# Yahoo symbol for a map key, where it is not simply the key's newest ticker.
# None: Yahoo has nothing usable for that firm.
YAHOO_SYMBOL = {
    "BRK": "BRK-B", "KNM": "9766.T", "SI": "SIE.DE", "BAY": "BAYN.DE",
    "CHL": "0941.HK", "CHA": "0728.HK", "CHU": "0762.HK", "DA": "BN.PA", "DCX DAI": "MBG.DE",
    "IFX": "IFX.DE", "KPN": "KPN.AS", "QVCA QRTEA": None,
    "SATS": None,     # Yahoo's SATS is now a different company (Strive, Inc.)
}

# Removed after reading the filing sentence behind every match used in the test
# (data/results/customer_match_audit.csv). "Volvo" is not in the map at all: in
# these filings it can mean AB Volvo (trucks) or Volvo Cars, a different firm.
# (supplier name as EDGAR prints it, customer name) -> reason
EXCLUDED_LINKS = {
    ("NETLIST INC", "IBM"): "sales were to Kingston, which builds for IBM",
    ("NETLIST INC", "Dell"): "sales were to contract manufacturers building for Dell",
}

SUFFIX_WORDS = {"inc", "corp", "corporation", "co", "company", "ltd", "llc", "lp", "plc", "the"}


def name_key(name):
    """Same comparison key main.py uses: lowercase, no punctuation or suffixes."""
    words = re.sub(r"[^a-z0-9 ]", " ", name.lower()).split()
    return " ".join(w for w in words if w not in SUFFIX_WORDS)


KEY_TO_TICKERS = {name_key(n): t.split()
                  for d in (CUSTOMER_TICKERS, DELISTED_CUSTOMERS, FOREIGN_CUSTOMERS)
                  for t, names in d.items() for n in names}


def yahoo_symbol(tickers):
    """The one Yahoo symbol for a customer's ticker list, or None. Only the
    firm's current symbol is used: an old ticker may belong to someone else now."""
    key = " ".join(tickers)
    if key in YAHOO_SYMBOL:
        return YAHOO_SYMBOL[key]
    if not tickers or key in DELISTED_CUSTOMERS:
        return None
    return tickers[-1]


def customer_tickers(name, context, file_date):
    """Candidate CRSP tickers for a customer name in one link row ([] if unmapped)."""
    key = name_key(name)
    ctx = context.lower()
    # Fragments of a longer name: only trust them when the context confirms it.
    if key == "mart":
        return ["WMT"] if re.search(r"wal\W{0,3}mart", ctx) else []
    if key == "club":
        return ["WMT"] if re.search(r"sam.{0,2}s\s+club", ctx) else []
    # Chrysler changed parents: Daimler to Aug 2007, private, then Fiat from 2014.
    if key == "chrysler":
        if file_date < "2007-09":
            return ["DCX", "DAI"]
        return ["FCAU", "STLA"] if file_date >= "2014-11" else []
    return KEY_TO_TICKERS.get(key, [])


def edgar_ticker(display_name, yahoo=False):
    """EDGAR display names look like 'CABOT CORP  (CBT)  (CIK 0000016040)'.
    CRSP drops the share-class suffix (BRK-B is BRK); Yahoo keeps it."""
    m = re.search(r"\(([A-Z0-9.\-]+)(?:,[^)]*)?\)\s+\(CIK", display_name)
    if not m:
        return None
    return m.group(1).replace(".", "-") if yahoo else re.split(r"[-.]", m.group(1))[0]


# ============================================================== matching to CRSP


class Matcher:
    """Looks up permnos as of a date, from CRSP name history and the CIK link."""

    def __init__(self, names, ciklink):
        self.by_ticker = {}
        for r in names.dropna(subset=["ticker"]).sort_values("permno").itertuples():
            self.by_ticker.setdefault(r.ticker, []).append(
                (r.namedt, r.nameendt, r.permno, r.comnam, r.shrcd))
        self.refused = set()
        self.by_cik = {}
        for r in ciklink.itertuples():
            self.by_cik.setdefault(r.cik, []).append((r.linkdt, r.linkenddt, r.permno))

    def ticker(self, tickers, date, kinds=None):
        """(permno, company name) of the first ticker in force on that date.
        kinds: allowed first digits of the share code; others are refused and
        remembered in self.refused."""
        for t in tickers:
            for start, end, permno, comnam, shrcd in self.by_ticker.get(t, []):
                if start <= date <= end:
                    if kinds and not (shrcd // 10 in kinds):
                        self.refused.add((t, comnam))
                        continue
                    return permno, comnam
        return None, None

    def cik(self, cik, date):
        for start, end, permno in self.by_cik.get(cik, []):
            if start <= date <= end:
                return permno
        return None


def match_links(links, matcher, verbose=True, yahoo=False):
    """Add supplier and customer permnos to the link rows."""
    links = links.copy()
    links["date"] = pd.to_datetime(links["file_date"])
    sup, how = [], []
    for cik, name, date in zip(links["supplier_cik"], links["supplier_name"], links["date"]):
        permno = matcher.cik(cik.zfill(10), date)
        via = "cik"
        if permno is None:
            tick = edgar_ticker(name, yahoo)
            permno, _ = matcher.ticker([tick], date) if tick else (None, None)
            via = "ticker"
        sup.append(permno)
        how.append(via if permno is not None else "")
    cust, cust_name, mapped = [], [], []
    for name, context, date, fd, sup_name in zip(links["customer"], links["context"], links["date"],
                                                 links["file_date"], links["supplier_name"]):
        tickers = customer_tickers(name, context, fd)
        if (sup_name.split("  (")[0], name) in EXCLUDED_LINKS:
            tickers = []
        if yahoo:
            tickers = [t for t in [yahoo_symbol(tickers)] if t]
        permno, comnam = matcher.ticker(tickers, date, kinds=CUSTOMER_KINDS)
        cust.append(permno)
        cust_name.append(comnam)
        mapped.append(" ".join(tickers))
    links["sup"] = pd.array(sup, dtype="Int64")
    links["sup_via"] = how
    links["cust"] = pd.array(cust, dtype="Int64")
    links["cust_crsp_name"], links["cust_tickers"] = cust_name, mapped
    links.loc[(links["sup"] == links["cust"]).fillna(False), "cust"] = pd.NA   # not its own customer
    if verbose:
        n_sup = links.drop_duplicates("supplier_cik")
        print("=== Coverage of links.csv")
        print(f"link rows                                 {len(links):6d}")
        src = "Yahoo" if yahoo else "CRSP"
        print(f"  supplier matched to {src:<5}               {links['sup'].notna().sum():6d}"
              f"   (by CIK {(links['sup_via'] == 'cik').sum()}, by ticker {(links['sup_via'] == 'ticker').sum()};"
              f" {n_sup['sup'].notna().sum()} of {len(n_sup)} suppliers)")
        print(f"  customer in the name map                {(links['cust_tickers'] != '').sum():6d}")
        print(f"  customer matched to {src:<5}               {links['cust'].notna().sum():6d}")
        print(f"  both                                    {links.dropna(subset=['sup', 'cust']).shape[0]:6d}")
        if matcher.refused:
            print("!! customer matches REFUSED because the security is not a share or ADR: "
                  + ", ".join(f"{t} ({n})" for t, n in sorted(matcher.refused)))
        by_ticker = links[links["sup_via"] == "ticker"]
        if not yahoo and len(by_ticker):
            what = ("NO CIK LINK DATA: every supplier is" if not matcher.by_cik
                    else f"{by_ticker['supplier_cik'].nunique()} suppliers ({len(by_ticker)} rows) are")
            print(f"!! {what} matched by TICKER ALONE (the ticker EDGAR shows today, checked"
                  " against CRSP on the filing date). This is weaker than a CIK match.")
        miss = links[(links["cust_tickers"] != "") & links["cust"].isna()]
        if len(miss):
            top = miss.groupby("cust_tickers").size().sort_values(ascending=False).head(15)
            print(f"  mapped but not on {src} (rows): "
                  + ", ".join(f"{t} {n}" for t, n in top.items()))
    return links


# ============================================================== WRDS / CRSP


def crsp_path(crsp_dir, name):
    return os.path.join(crsp_dir, name + ".csv")


def wrds_connect():
    import psycopg2
    user = os.environ.get("WRDS_USERNAME") or input("WRDS username: ").strip()
    print("connecting to WRDS (WRDS may send a Duo push to approve) ...")
    try:
        return psycopg2.connect(user=user, **WRDS)          # password from a pgpass file
    except psycopg2.OperationalError as e:
        if "password" not in str(e).lower():
            raise
    return psycopg2.connect(user=user, password=getpass.getpass("WRDS password: "), **WRDS)


def query(conn, sql, params=None):
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            cols = [d[0] for d in cur.description]
            return pd.DataFrame(cur.fetchall(), columns=cols)
    except Exception:
        conn.rollback()                 # leave the connection usable for a fallback
        raise


def read_links():
    with open(LINKS_PATH, encoding="utf-8") as f:
        return pd.DataFrame(csv.DictReader(f))


def fetch(crsp_dir):
    """Pull the CRSP data the test needs: five queries, cached as CSV."""
    os.makedirs(crsp_dir, exist_ok=True)
    links = read_links()
    conn = wrds_connect()

    # 1. Name history for every security: small, and needed to match by ticker.
    names = query(conn, """select permno, namedt, nameendt, ticker, comnam, shrcd, exchcd
                           from crsp.msenames""")
    names.to_csv(crsp_path(crsp_dir, "names"), index=False)
    print(f"names: {len(names)} rows")

    # 2. SEC CIK -> permno for the suppliers, through the CRSP/Compustat link.
    ciks = sorted({c.zfill(10) for c in links["supplier_cik"]})
    try:
        ciklink = query(conn, """
            select c.cik, l.lpermno as permno, l.linkdt, l.linkenddt
            from comp.company c join crsp.ccmxpf_linktable l on l.gvkey = c.gvkey
            where l.linktype in ('LU', 'LC') and l.linkprim in ('P', 'C')
              and l.lpermno is not null and c.cik = any(%s)""", (ciks,))
        print(f"CIK link: {len(ciklink)} rows for {ciklink['cik'].nunique()} of {len(ciks)} supplier CIKs")
    except Exception as e:
        print(f"!! no CRSP/Compustat link available ({str(e).strip().splitlines()[0]});"
              " suppliers will be matched by ticker only")
        ciklink = pd.DataFrame(columns=["cik", "permno", "linkdt", "linkenddt"])
    ciklink.to_csv(crsp_path(crsp_dir, "ciklink"), index=False)

    # 3-5. Returns, prices, shares and delisting returns, only for matched firms.
    names, ciklink = load_names(crsp_dir)
    matched = match_links(links, Matcher(names, ciklink), verbose=False)
    permnos = sorted({int(p) for p in pd.concat([matched["sup"], matched["cust"]]).dropna()})
    print(f"pulling monthly data for {len(permnos)} permnos ...")
    try:
        msf = query(conn, """select permno, date, ret, prc, shrout from crsp.msf
                             where permno = any(%s) and date >= %s""", (permnos, CRSP_START))
        delist = query(conn, """select permno, dlstdt, dlret, dlstcd from crsp.msedelist
                                where permno = any(%s) and dlstdt >= %s""", (permnos, CRSP_START))
    except Exception as e:
        # Newer WRDS subscriptions only carry the CIZ-format file, where the
        # monthly return already includes the delisting return.
        print(f"!! legacy crsp.msf not available ({str(e).strip().splitlines()[0]}); trying crsp.msf_v2")
        msf = query(conn, """select permno, mthcaldt as date, mthret as ret, mthprc as prc, shrout
                             from crsp.msf_v2
                             where permno = any(%s) and mthcaldt >= %s""", (permnos, CRSP_START))
        delist = pd.DataFrame(columns=["permno", "dlstdt", "dlret", "dlstcd"])
    msf.to_csv(crsp_path(crsp_dir, "msf"), index=False)
    delist.to_csv(crsp_path(crsp_dir, "delist"), index=False)
    conn.close()
    print(f"msf: {len(msf)} rows, {msf['date'].min()} to {msf['date'].max()};  delistings: {len(delist)}")
    print("saved to", os.path.abspath(crsp_dir), "- now run:  python verify.py")
    return 0


def yahoo_chart(symbol):
    """Monthly bars for one symbol: (rows, company name). rows is None if the
    download failed, [] if Yahoo has no data for it in the window."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
    params = {"period1": int(pd.Timestamp(YAHOO_START).timestamp()),
              "period2": int(pd.Timestamp(YAHOO_END).timestamp()),
              "interval": "1mo", "events": "split"}
    for attempt in range(4):
        try:
            r = requests.get(url, headers=HEADERS, params=params, timeout=30)
        except requests.RequestException:
            time.sleep(3)
            continue
        if r.status_code in (400, 404):     # unknown, or delisted: no data in the window
            return [], ("", "")
        if r.ok:
            res = r.json()["chart"]["result"][0]
            if "timestamp" not in res:
                return [], ("", "")
            months = pd.to_datetime(res["timestamp"], unit="s").to_period("M")
            close = res["indicators"]["quote"][0]["close"]
            adj = res["indicators"]["adjclose"][0]["adjclose"]
            splits = [(pd.Timestamp(v["date"], unit="s").to_period("M"),
                       v["numerator"] / v["denominator"])
                      for v in res.get("events", {}).get("splits", {}).values()]
            rows = []
            for m, c, a in zip(months, close, adj):
                if c is None or a is None:
                    continue
                # Yahoo's close is adjusted for later splits; undo that to get
                # the price people actually paid, which the $5 filter needs.
                later = np.prod([ratio for when, ratio in splits if when > m])
                rows.append((m, a, c * later))
            name = res["meta"].get("longName") or res["meta"].get("shortName") or symbol
            return rows, (name, res["meta"].get("instrumentType", ""))
        time.sleep(5 * (attempt + 1))       # 429 or 5xx: back off
    return None, ("", "")


def fetch_yahoo(out_dir):
    """Build the same four files "fetch" builds, from Yahoo Finance instead of CRSP."""
    os.makedirs(out_dir, exist_ok=True)
    links = read_links()
    symbols = {edgar_ticker(n, yahoo=True) for n in links["supplier_name"]}
    symbols |= {yahoo_symbol(customer_tickers(n, c, d))
                for n, c, d in zip(links["customer"], links["context"], links["file_date"])}
    symbols = sorted(s for s in symbols if s)
    print(f"downloading {len(symbols)} symbols from Yahoo ...")
    with ThreadPoolExecutor(4) as pool:     # gentle: Yahoo publishes no limit
        results = list(pool.map(yahoo_chart, symbols))
    names, msf, failed = [], [], []
    for permno, (symbol, (rows, (longname, kind))) in enumerate(zip(symbols, results), 1):
        if rows is None:
            failed.append(symbol)
            continue
        if not rows:
            continue
        if kind != "EQUITY":
            print(f"!! {symbol} ({longname}) is a Yahoo '{kind}', not a share: it will be refused")
        # Share code in CRSP's convention: 11 = ordinary share, 73 = fund/ETF.
        names.append((permno, "1990-01-01", "2099-12-31", symbol, longname,
                      11 if kind == "EQUITY" else 73, 0))
        df = pd.DataFrame(rows, columns=["m", "adj", "prc"]).drop_duplicates("m", keep="last").set_index("m")
        df = df.reindex(pd.period_range(df.index.min(), df.index.max(), freq="M"))  # a gap stays a gap
        df["ret"] = df["adj"].pct_change(fill_method=None)
        for m, row in df.dropna(subset=["prc"]).iterrows():
            msf.append((permno, m.end_time.date(), row["ret"], row["prc"], ""))
    if failed:
        print("!! could not download (run again to retry):", " ".join(failed))
    pd.DataFrame(names, columns=["permno", "namedt", "nameendt", "ticker", "comnam", "shrcd", "exchcd"]
                 ).to_csv(crsp_path(out_dir, "names"), index=False)
    pd.DataFrame(msf, columns=["permno", "date", "ret", "prc", "shrout"]).to_csv(crsp_path(out_dir, "msf"), index=False)
    pd.DataFrame(columns=["permno", "dlstdt", "dlret", "dlstcd"]).to_csv(crsp_path(out_dir, "delist"), index=False)
    pd.DataFrame(columns=["cik", "permno", "linkdt", "linkenddt"]).to_csv(crsp_path(out_dir, "ciklink"), index=False)
    print(f"{len(names)} of {len(symbols)} symbols have data; saved to {os.path.abspath(out_dir)}")
    return 0


def load_names(crsp_dir):
    names = pd.read_csv(crsp_path(crsp_dir, "names"), parse_dates=["namedt", "nameendt"],
                        dtype={"ticker": str}, keep_default_na=False, na_values=[""])
    names["permno"] = names["permno"].astype(int)
    ciklink = pd.read_csv(crsp_path(crsp_dir, "ciklink"), dtype={"cik": str},
                          parse_dates=["linkdt", "linkenddt"])
    ciklink["linkenddt"] = ciklink["linkenddt"].fillna(pd.Timestamp("2099-12-31"))   # still active
    ciklink["linkdt"] = ciklink["linkdt"].fillna(pd.Timestamp("1900-01-01"))
    ciklink["cik"] = ciklink["cik"].astype(str).str.zfill(10)
    ciklink["permno"] = ciklink["permno"].astype(int)
    return names, ciklink


def month_no(dates):
    """Months as integers (year * 12 + month - 1), so t + 1 is next month."""
    dates = pd.to_datetime(dates)
    return dates.dt.year * 12 + dates.dt.month - 1


def to_period(month_numbers):
    m = np.asarray(month_numbers)
    return pd.PeriodIndex.from_fields(year=m // 12, month=m % 12 + 1, freq="M")


def load_returns(crsp_dir):
    """Monthly return (delisting return included), price and market cap per permno."""
    msf = pd.read_csv(crsp_path(crsp_dir, "msf"))
    msf["m"] = month_no(msf["date"])
    delist = pd.read_csv(crsp_path(crsp_dir, "delist"))
    delist["m"] = month_no(delist["dlstdt"])
    for c in ("dlret", "dlstcd"):
        delist[c] = pd.to_numeric(delist.get(c), errors="coerce").astype(float)
    delist = delist.drop_duplicates(["permno", "m"])
    # A delisting with no delisting return is NOT quietly treated as a 0% return.
    # Performance-related delistings (codes 500-599) get -30%, the standard
    # correction from Shumway (1997); the rest (mostly mergers) are set to 0%.
    # Either way it is announced.
    missing = delist["dlret"].isna()
    poor = missing & delist["dlstcd"].between(500, 599)
    delist.loc[poor, "dlret"] = -0.30
    delist.loc[missing & ~poor, "dlret"] = 0.0
    if missing.any():
        print(f"!! {int(missing.sum())} of {len(delist)} delistings have NO delisting return on CRSP: "
              f"{int(poor.sum())} performance-related set to -30%, {int((missing & ~poor).sum())} others set to 0%")
    # Outer join: a stock can delist in a month with no ordinary return row.
    df = msf.merge(delist[["permno", "m", "dlret"]], on=["permno", "m"], how="outer")
    for c in ("ret", "dlret", "prc", "shrout"):     # an empty file loads as text
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    both_missing = df["ret"].isna() & df["dlret"].isna()
    df["ret"] = (1 + df["ret"].fillna(0)) * (1 + df["dlret"].fillna(0)) - 1
    df.loc[both_missing, "ret"] = np.nan
    df["prc"] = df["prc"].abs()                    # CRSP marks bid/ask midpoints with a minus sign
    df["me"] = df["prc"] * df["shrout"] / 1000     # market cap, $ millions
    df["permno"] = df["permno"].astype(int)
    return df[["permno", "m", "ret", "prc", "me"]].drop_duplicates(["permno", "m"])


def french(name):
    """A monthly table from Ken French's data library, in decimals."""
    path = os.path.join(FACTOR_DIR, name + ".csv")
    if not os.path.exists(path):
        url = f"https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/{name}_CSV.zip"
        r = requests.get(url, headers=HEADERS, timeout=60)
        r.raise_for_status()
        z = zipfile.ZipFile(io.BytesIO(r.content))
        with open(path, "wb") as f:
            f.write(z.read(z.namelist()[0]))
    rows, cols = [], None
    with open(path, encoding="latin-1") as f:
        for line in f:
            parts = [p.strip() for p in line.strip().split(",")]
            if cols is None:
                if len(parts) > 1 and parts[0] == "":
                    cols = parts[1:]
                continue
            if re.fullmatch(r"\d{6}", parts[0]):
                rows.append([parts[0]] + [float(x) for x in parts[1:]])
            elif rows:
                break                      # the annual table follows the monthly one
    df = pd.DataFrame(rows, columns=["month"] + cols)
    df.index = pd.PeriodIndex(df.pop("month"), freq="M")
    return df.replace([-99.99, -999], np.nan) / 100


# ============================================================== panel


def build_panel(crsp_dir, yahoo=False, max_ret=YAHOO_MAX_RET, verbose=True):
    names, ciklink = load_names(crsp_dir)
    links = match_links(read_links(), Matcher(names, ciklink), verbose=verbose, yahoo=yahoo)
    rets = load_returns(crsp_dir)
    if yahoo and max_ret is not None:
        bad = rets["ret"] > max_ret
        if verbose:
            print(f"!! {int(bad.sum())} of {int(rets['ret'].notna().sum())} monthly Yahoo returns exceed "
                  f"+{max_ret:.0%} and are dropped as data errors")
        rets.loc[bad, "ret"] = np.nan
    if verbose:
        print(f"returns: {to_period([rets['m'].min()])[0]} to {to_period([rets['m'].max()])[0]}")

    used = links.dropna(subset=["sup", "cust"])
    used[["supplier_name", "file_date", "customer", "cust_tickers", "cust_crsp_name", "pct", "context"]].to_csv(
        os.path.join(RESULT_DIR, "links_used.csv"), index=False)
    audit = (links[links["cust_tickers"] != ""]
             .groupby(["customer", "cust_tickers", "cust_crsp_name"], dropna=False)
             .size().rename("rows").reset_index().sort_values("rows", ascending=False))
    audit.to_csv(os.path.join(RESULT_DIR, "customer_matches.csv"), index=False)

    use = links.dropna(subset=["sup", "cust"]).copy()
    use["sup"], use["cust"] = use["sup"].astype(int), use["cust"].astype(int)
    use["fm"] = month_no(use["date"])
    use = use[["sup", "cust", "fm"]].drop_duplicates()

    # Each filing is in force for LINK_LIFE months from the month it is filed;
    # when two overlap, the newer one replaces the older.
    filings = use[["sup", "fm"]].drop_duplicates()
    live = filings.merge(pd.DataFrame({"k": range(LINK_LIFE)}), how="cross")
    live["t"] = live["fm"] + live["k"]
    live = live.sort_values("fm").drop_duplicates(["sup", "t"], keep="last")[["sup", "t", "fm"]]

    # Customer return in month t: equal-weighted over the supplier's customers.
    pairs = live.merge(use, on=["sup", "fm"])
    pairs = pairs.merge(rets[["permno", "m", "ret"]].rename(
        columns={"permno": "cust", "m": "t", "ret": "cret"}), on=["cust", "t"])
    pairs = pairs.dropna(subset=["cret"])
    panel = pairs.groupby(["sup", "t"]).agg(cust_ret=("cret", "mean"),
                                            n_customers=("cret", "size")).reset_index()

    # The supplier's own month-t return, price and size, and its month t+1 return.
    now = rets.rename(columns={"permno": "sup", "m": "t", "ret": "own_ret_lag",
                               "prc": "price_lag", "me": "me_lag"})
    nxt = rets[["permno", "m", "ret"]].rename(columns={"permno": "sup"})
    nxt["t"] = nxt.pop("m") - 1
    panel = panel.merge(now, on=["sup", "t"]).merge(nxt, on=["sup", "t"])
    panel = panel.dropna(subset=["ret", "price_lag"])
    if not yahoo:                                  # Yahoo has no market caps
        panel = panel[panel["me_lag"] > 0]

    common = set(names.loc[names["shrcd"].isin(COMMON), "permno"])
    panel = panel[panel["sup"].isin(common)].copy()
    panel["month"] = to_period(panel["t"] + 1)     # the month the return is earned
    latest = names.sort_values("nameendt").drop_duplicates("permno", keep="last")
    panel["supplier"] = panel["sup"].map(latest.set_index("permno")["comnam"])
    cols = ["month", "sup", "supplier", "n_customers", "cust_ret", "own_ret_lag",
            "price_lag", "me_lag", "ret"]
    return panel[cols].sort_values(["month", "sup"]).reset_index(drop=True)


# ============================================================== tests


def assign_bins(x, n):
    """Quantile bins 1..n; tied signals (suppliers sharing a customer) share a bin."""
    pct = x.rank(method="average", pct=True)
    return np.ceil(pct * n).clip(1, n).astype(int)


def portfolios(panel, weight, n_bins=N_BINS, min_price=MIN_PRICE, min_stocks=MIN_STOCKS):
    """Monthly returns of the signal-sorted portfolios. weight: 'vw' or 'ew'."""
    p = panel[panel["price_lag"] >= min_price].copy()
    counts = p.groupby("month")["sup"].transform("size")
    p = p[counts >= min_stocks]
    p["bin"] = p.groupby("month")["cust_ret"].transform(lambda x: assign_bins(x, n_bins))
    p["w"] = p["me_lag"] if weight == "vw" else 1.0
    p["wr"] = p["w"] * p["ret"]
    g = p.groupby(["month", "bin"])
    port = (g["wr"].sum() / g["w"].sum()).unstack("bin")
    port = port.dropna(subset=[1, n_bins])
    port["LS"] = port[n_bins] - port[1]
    return port, p.groupby("month").size().reindex(port.index)


def ols(y, X):
    return sm.OLS(y, sm.add_constant(X), missing="drop").fit(cov_type="HC1")


def report(label, port, n_stocks, factors, n_bins=N_BINS):
    print(f"\n=== {label}")
    if len(port) < 24:
        print(f"only {len(port)} months: too few to report")
        return
    print(f"months {port.index.min()} to {port.index.max()}: {len(port)}   "
          f"suppliers per month: mean {n_stocks.mean():.0f}, min {n_stocks.min()}")
    f = factors.reindex(port.index)
    cols = list(range(1, n_bins + 1)) + ["LS"]
    specs = [("raw return", None), ("CAPM alpha", ["Mkt-RF"]),
             ("3-factor alpha", ["Mkt-RF", "SMB", "HML"]),
             ("4-factor alpha", ["Mkt-RF", "SMB", "HML", "Mom"])]
    head = "".join(f"{'Q' + str(c) if c != 'LS' else 'High-Low':>10}" for c in cols)
    print(f"{'% per month':<16}{head}")
    for name, facs in specs:
        est, ts = [], []
        for c in cols:
            y = port[c] if (c == "LS" or facs is None) else port[c] - f["RF"]
            if facs is None:
                m = y.dropna()
                est.append(m.mean())
                ts.append(m.mean() / (m.std(ddof=1) / np.sqrt(len(m))))
            else:
                fit = ols(y, f[facs])
                est.append(fit.params["const"])
                ts.append(fit.tvalues["const"])
        print(f"{name:<16}" + "".join(f"{100 * e:10.2f}" for e in est))
        print(f"{'':<16}" + "".join(f"{'(' + format(t, '.2f') + ')':>10}" for t in ts))


def nw_lags(n):
    """Newey-West (1994) rule of thumb for the number of lags."""
    return int(np.floor(4 * (n / 100) ** (2 / 9)))


def estimate(y, X=None):
    """Mean of y (or its intercept on X) with three t-statistics: classical,
    heteroskedasticity-robust, and Newey-West (robust to autocorrelation too)."""
    d = pd.concat([y.rename("y"), X], axis=1).dropna() if X is not None else y.rename("y").dropna().to_frame()
    exog = sm.add_constant(d.drop(columns="y")) if X is not None else np.ones((len(d), 1))
    model = sm.OLS(d["y"].to_numpy(), np.asarray(exog))
    lags = nw_lags(len(d))
    return (model.fit().params[0], model.fit().tvalues[0], model.fit(cov_type="HC1").tvalues[0],
            model.fit(cov_type="HAC", cov_kwds={"maxlags": lags}).tvalues[0], lags, len(d))


def headline(name, ls, factors):
    """High-Low: raw mean and factor alphas, each with plain and Newey-West t."""
    f = factors.reindex(ls.index)
    rows = [("raw return", None), ("CAPM alpha", ["Mkt-RF"]),
            ("3-factor alpha", ["Mkt-RF", "SMB", "HML"]),
            ("4-factor alpha", ["Mkt-RF", "SMB", "HML", "Mom"])]
    print(f"\n=== Headline: High-Low, {name} quintiles")
    print(f"{'':<16}{'% per month':>12}{'t (plain)':>11}{'t (robust)':>12}{'t (Newey-West)':>16}")
    for label, facs in rows:
        est, t, t_hc, t_nw, lags, n = estimate(ls, f[facs] if facs else None)
        print(f"{label:<16}{100 * est:12.2f}{t:11.2f}{t_hc:12.2f}{t_nw:16.2f}")
    print(f"{n} months; Newey-West with {lags} lags. The paper's 1.55% per month is an ABNORMAL return")
    print("(factor-adjusted, value-weighted, 1980-2004): compare it with the alpha rows, not the raw row.")


def t_test(label, ls):
    """One-sample Student's t-test of H0: mean monthly High-Low return = 0."""
    ls = ls.dropna()
    t, p = stats.ttest_1samp(ls, 0.0)
    print(f"  {label:<16} mean {100 * ls.mean():5.2f}% per month   t = {t:5.2f}   df = {len(ls) - 1}"
          f"   p = {p:.4f} (two-sided)")
    return ls.mean(), t, p


def fama_macbeth(panel, min_price=MIN_PRICE):
    p = panel[panel["price_lag"] >= min_price].dropna(subset=["own_ret_lag"])
    rows = []
    for month, g in p.groupby("month"):
        if len(g) < MIN_STOCKS or g["cust_ret"].nunique() < 5:
            continue
        fit = sm.OLS(g["ret"], sm.add_constant(g[["cust_ret", "own_ret_lag"]])).fit()
        rows.append(fit.params)
    coefs = pd.DataFrame(rows)
    print(f"\n=== Fama-MacBeth: supplier return(t+1) on customer return(t) and own return(t)"
          f"   [{len(coefs)} monthly regressions]")
    for c in ["cust_ret", "own_ret_lag"]:
        m, t, _, t_nw, lags, _ = estimate(coefs[c].reset_index(drop=True))
        print(f"  {c:<12} coefficient {m:7.3f}   t = {t:5.2f}   Newey-West t = {t_nw:5.2f} ({lags} lags)")


def pooled(panel, min_price=MIN_PRICE):
    """Pooled regression with month fixed effects, standard errors clustered by month."""
    p = panel[panel["price_lag"] >= min_price].dropna(subset=["own_ret_lag"]).copy()
    for c in ["ret", "cust_ret", "own_ret_lag"]:
        p[c + "_dm"] = p[c] - p.groupby("month")[c].transform("mean")
    fit = sm.OLS(p["ret_dm"], p[["cust_ret_dm", "own_ret_lag_dm"]]).fit(
        cov_type="cluster", cov_kwds={"groups": p["month"].astype(str)})
    print(f"\n=== Pooled regression, month fixed effects, clustered by month   [{len(p)} supplier-months]")
    for c in ["cust_ret_dm", "own_ret_lag_dm"]:
        print(f"  {c[:-3]:<12} coefficient {fit.params[c]:7.3f}   t = {fit.tvalues[c]:5.2f}")


def analyse(crsp_dir, yahoo):
    if not os.path.exists(crsp_path(crsp_dir, "msf")):
        print(f"No data in {crsp_dir}. Run first:  python verify.py fetch   (or fetch-yahoo)")
        return 1
    for d in (FACTOR_DIR, RESULT_DIR):
        os.makedirs(d, exist_ok=True)
    print("Data source:", "Yahoo Finance (survivors only, equal-weighted only)" if yahoo else "CRSP")
    panel = build_panel(crsp_dir, yahoo)
    panel.to_csv(os.path.join(RESULT_DIR, "panel.csv"), index=False)
    print(f"\npanel: {len(panel)} supplier-months, {panel['sup'].nunique()} suppliers, "
          f"{panel['month'].min()} to {panel['month'].max()}")

    factors = french("F-F_Research_Data_Factors").join(french("F-F_Momentum_Factor"))
    factors.columns = [c.strip() for c in factors.columns]

    ew, n = portfolios(panel, "ew")
    out = ew.add_prefix("ew_")
    if not yahoo:
        vw, _ = portfolios(panel, "vw")
        out = vw.add_prefix("vw_").join(out)
    out.to_csv(os.path.join(RESULT_DIR, "portfolio_returns.csv"))
    main_port, main_w = (ew, "ew") if yahoo else (vw, "vw")
    main_name = "equal-weighted" if yahoo else "value-weighted"
    if len(main_port) < 24:
        print(f"only {len(main_port)} months have {MIN_STOCKS}+ suppliers: too few to test")
        return 1

    print("\n=== Student's t-test: is the mean monthly High-Low return zero?")
    mean, t, p = t_test(main_name, main_port["LS"])
    if not yahoo:
        t_test("equal-weighted", ew["LS"])
    if p < 0.05 and t > 0:
        verdict = "positive and significant at the 5% level: consistent with the paper"
    elif p < 0.05:
        verdict = "significant but NEGATIVE: the opposite of the paper"
    else:
        verdict = "NOT significant at the 5% level: this sample does not confirm the paper"
    print(f"  Raw High-Low, {main_name} quintiles: {verdict}.")
    headline(main_name, main_port["LS"], factors)

    if not yahoo:
        report("Customer momentum, VALUE-weighted quintiles, supplier price >= $5", vw, n, factors)
    report("Customer momentum, EQUAL-weighted quintiles, supplier price >= $5", ew, n, factors)

    print(f"\n--- Robustness ({main_name}). For context only; not alternative tests.")
    port, n3 = portfolios(panel, main_w, n_bins=3)
    report("Terciles", port, n3, factors, n_bins=3)
    port, n3w = portfolios(panel, main_w, n_bins=3, min_stocks=9)
    report("Terciles, months with >= 9 suppliers (longer sample)", port, n3w, factors, n_bins=3)
    port, n0 = portfolios(panel, main_w, min_price=0)
    report("Quintiles, no price filter", port, n0, factors)
    half = main_port.index[len(main_port) // 2]
    report(f"First half (before {half})", main_port[main_port.index < half], n[n.index < half], factors)
    report(f"Second half (from {half})", main_port[main_port.index >= half], n[n.index >= half], factors)

    fama_macbeth(panel)
    pooled(panel)

    if yahoo:
        print("\n=== Sensitivity to the Yahoo data-error cut (equal-weighted quintile High-Low)")
        for cut in (2.0, YAHOO_MAX_RET, None):
            alt = build_panel(crsp_dir, yahoo, max_ret=cut, verbose=False)
            ls = portfolios(alt, "ew")[0]["LS"].dropna()
            est, t, _, t_nw, _, n_m = estimate(ls)
            label = "no cut" if cut is None else f"drop returns > +{cut:.0%}"
            print(f"  {label:<24} mean {100 * est:5.2f}% per month   t = {t:5.2f}   "
                  f"Newey-West t = {t_nw:5.2f}   ({n_m} months)")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Customer-momentum test on links.csv.")
    ap.add_argument("command", nargs="?", default="test", choices=["test", "fetch", "fetch-yahoo"])
    ap.add_argument("--source", choices=["crsp", "yahoo"],
                    help="which cached data to test on (default: CRSP if fetched, else Yahoo)")
    ap.add_argument("--data-dir", help="override the folder the cached data lives in")
    args = ap.parse_args()
    if args.command == "fetch":
        return fetch(args.data_dir or CRSP_DIR)
    if args.command == "fetch-yahoo":
        return fetch_yahoo(args.data_dir or YAHOO_DIR)
    source = args.source
    if source is None:
        source = "crsp" if os.path.exists(crsp_path(CRSP_DIR, "msf")) else "yahoo"
        if source == "yahoo":
            print("!" * 78)
            print("!! NO CRSP DATA in", CRSP_DIR, "- FALLING BACK TO YAHOO FINANCE.")
            print("!! Yahoo has only firms still listed today and no market caps, so this is a")
            print("!! survivor-only, equal-weighted test. Pass --source yahoo to choose it on purpose.")
            print("!" * 78)
    yahoo = source == "yahoo"
    return analyse(args.data_dir or (YAHOO_DIR if yahoo else CRSP_DIR), yahoo)


if __name__ == "__main__":
    sys.exit(main())
