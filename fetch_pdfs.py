#!/usr/bin/env python3
"""
fetch_pdfs.py - bulk-download PDFs of retracted papers by DOI, legally and resumably.

Sources (tried in this order, each one optional):
  1. unpaywall  - free open-access PDF links            (needs: your e-mail)
  2. openalex   - second open-access index              (needs: your e-mail)
  3. elsevier   - Elsevier TDM API, 10.1016/* only      (needs: ELSEVIER_API_KEY [+ ELSEVIER_INSTTOKEN])
                  saved as the PDF if the API sends the complete PDF, else as the full-text XML
                  (for many articles the API sends only the PDF's first page; --elsevier-as xml: XML only)
  4. wiley      - Wiley TDM API, 10.1002/*, 10.1111/* and Hindawi 10.1155/* (needs: WILEY_TDM_TOKEN)
                  Cochrane reviews (10.1002/14651858.*) are skipped: the API refuses them
  5. crossref   - publisher full-text links registered in Crossref for text mining
                  (works for subscribed content only when run from the university network/VPN)

State lives in a SQLite file, so you can stop (Ctrl+C) and restart at any time.

Usage:
  python fetch_pdfs.py import  retraction_watch.csv
  python fetch_pdfs.py run     --email you@uni.de --out /data/retracted_pdfs
  python fetch_pdfs.py report  [--export status.csv]
  python fetch_pdfs.py run     ... --retry-temporary              (retry timeouts / server errors)
  python fetch_pdfs.py verify  --out /data/retracted_pdfs        (check PDFs, writes reports/verify.csv)
  python fetch_pdfs.py summary --out-dir reports --email you@uni.de   (lists for the library)
  python fetch_pdfs.py mark-incomplete --out /data/retracted_pdfs [--dry-run]
  python fetch_pdfs.py run     ... --sources elsevier,wiley --retry-incomplete   (Phase B, keys in .env)
  python fetch_pdfs.py mark-removed --out /data/retracted_pdfs [--dry-run]   (Elsevier: text removed -> article not found)
  python fetch_pdfs.py index   --out /data/retracted_pdfs        (writes index.csv)
  python fetch_pdfs.py rename  --out /data/retracted_pdfs [--dry-run]
  python fetch_pdfs.py import-manual --inbox downloads --out /data/retracted_pdfs [--dry-run]   (PDFs saved by hand)

PDFs are saved as '<ID block>/<RW ID> - <title>.pdf' (title cut to 150 characters),
e.g. '001001-002000/001454 - Circulatory Responses ....pdf'. Elsevier full texts saved as XML end in '.xml'.

Requires: Python 3.9+, `pip install httpx` (and `pip install pypdf cryptography` for 'verify')
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import importlib.util
import os
import random
import re
import socket
import sqlite3
import sys
import time
import unicodedata
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import httpx

# ----------------------------------------------------------------------------- config
# API base URLs (overridable via env vars, mainly for testing)
UNPAYWALL = os.environ.get("UNPAYWALL_BASE", "https://api.unpaywall.org/v2")
OPENALEX = os.environ.get("OPENALEX_BASE", "https://api.openalex.org")
ELSEVIER = os.environ.get("ELSEVIER_BASE", "https://api.elsevier.com")
WILEY = os.environ.get("WILEY_BASE", "https://api.wiley.com")
CROSSREF = os.environ.get("CROSSREF_BASE", "https://api.crossref.org")
TANDF = os.environ.get("TANDF_BASE", "https://www.tandfonline.com")

ALL_SOURCES = ["unpaywall", "openalex", "elsevier", "wiley", "crossref", "tandf"]
# Taylor & Francis text and data mining (agreed with T&F Customer Services, Dec 2026): PDFs from tandfonline.com,
# only from the dedicated IP address they enabled (10 Dec 2026 - 21 Jan 2027), only content the university
# subscribes to or that is open access (T&F decides that), at most one request every 2 s, each article only once.
# The T&F group: Taylor & Francis 10.1080, Dove Medical Press 10.2147, Informa Healthcare 10.3109.
TANDF_PREFIXES = ("10.1080/", "10.2147/", "10.3109/")
TANDF_IP = "141.44.31.35"   # projektdke.cs.uni-magdeburg.de, the VM; the source refuses to run from anywhere else
WILEY_PREFIXES = "10.1002,10.1111,10.1155"   # default DOI prefixes for the Wiley TDM API (--wiley-prefixes)
# never sent to the Wiley TDM API: Cochrane Library reviews are licensed separately and refused (403);
# a run of them in a row would otherwise get the whole API skipped (BLOCK_AFTER)
WILEY_SKIP = ("10.1002/14651858.",)
# sources whose full text is saved as XML instead of PDF (Elsevier often sends the PDF only as its first page)
XML_SOURCES = ("elsevier",)
# Source of an Elsevier paper saved as the complete PDF instead of the XML (--elsevier-as pdf, the default).
# After a full-text XML the PDF is requested too; it replaces the XML only if it is complete: at least as many
# pages as the article's page range in the XML (prism:startingPage / prism:endingPage), or more than one page
# if the XML has no range. Otherwise it is only the first page (Dec 2026 test, with the institutional token:
# 2 of 4 articles complete) and the XML is kept.
ELSEVIER_PDF_SOURCE = "elsevier_pdf"
# an Elsevier XML without one of these has only the abstract (no entitlement for the full text)
ELSEVIER_FULLTEXT_MARKERS = (b"<ce:sections", b"<xocs:rawtext", b"<ce:para")
# an XML full text this short that starts like a notice is only the retraction notice, not the article
# (Phase B test: notices had 44-365 words, the real articles 3,300-17,300)
XML_NOTICE_MAX_WORDS = 1000
NOTICE_HINT = re.compile(r"has been retracted|withdrawn|retraction notice|notice of retraction|"
                         r"has been removed|\bremoved\s*:|\bretrait\s*:", re.I)
# An Elsevier XML "full text" with less text than this is not the article either, e.g. the cover page of a
# "Journal Pre-proof" or a single fragment. Characters, not words: some raw texts have no spaces between words.
XML_MIN_CHARS = 2000
XML_PROBLEMS = {"notice": "XML is only the retraction notice, not the article",
                "short_text": "XML has too little text to be the article (e.g. a pre-proof cover page)"}
# the index/TDM APIs themselves (as opposed to publisher and repository sites)
API_HOSTS = {urlparse(base).hostname for base in (UNPAYWALL, OPENALEX, ELSEVIER, WILEY, CROSSREF)}

# Requests per second allowed per host. Anything not listed uses DEFAULT_RPS.
# Keep publisher sites slow: this is what keeps you from being blocked.
HOST_RPS = {
    "api.unpaywall.org": 8,   # no per-second limit published; 100,000 calls/day
    "api.openalex.org": 8,    # keyless budget; DOI lookups cost $0 (checked 2026-10)
    "api.crossref.org": 3,    # polite pool: 10 req/s but max 3 concurrent requests
    "api.elsevier.com": 2,    # Article Retrieval: 10 req/s, 50,000/week
    "api.wiley.com": 0.1,     # Wiley TDM: max 3/s AND max 60 per 10 min -> 1 every 10 s
    urlparse(TANDF).hostname: 0.5,   # T&F TDM: at most one request every 2 s (promised in our letter)
}
# Hosts where every article is requested only once (T&F TDM terms): no repeat after a timeout, 429 or 5xx,
# and an article tried before is never asked again (see Fetcher.tandf_tried).
ONE_TRY_HOSTS = {urlparse(TANDF).hostname}
DEFAULT_RPS = 0.5  # = one request every 2 s per publisher/repository host

# A host that refuses this many downloads in a row (403/429, bot-challenge or HTML
# page instead of a PDF) without a single success is skipped for the rest of the run.
# Its papers end up as 'failed' and can be retried later with --retry-failed.
BLOCK_AFTER = 8
# On the publisher TDM APIs a 403 usually means "no licence for this article" (e.g. a journal the
# university doesn't subscribe to), and such papers come in runs because they are processed in DOI
# order. Before one of these hosts is skipped, a paper that worked earlier in the run is requested
# once more: if it still works, the refusals were single articles and the run goes on; if not
# (key revoked, VPN off), the host is skipped as before.
TDM_HOSTS = {urlparse(base).hostname for base in (ELSEVIER, WILEY)}
# A host that asks (Retry-After) for a longer pause than this is skipped for the rest of the run
# instead of holding up all its papers.
MAX_RETRY_AFTER = 120
# A file error while handling one paper (e.g. Nextcloud's virtual-files driver not answering in time,
# WinError 426) leaves that paper as it was and the run goes on; this many such errors in a row stop the run.
FS_ERRORS_STOP = 20
# Sources whose files come from the publisher's own TDM API: if such an API sent only the notice, asking it
# again sends the same notice, so --retry-incomplete leaves these papers out when that source is used.
TDM_SOURCES = ("elsevier", "wiley")

MAX_PDF_BYTES = 300 * 1024 * 1024
TIMEOUT = httpx.Timeout(60.0, connect=20.0)
MAX_TITLE_CHARS = 150     # title part of a file name; keeps full Windows paths under 260 characters
MAX_FILENAME_BYTES = 200  # extra cap for non-Latin titles (ext4 allows 255 bytes per name)
FOLDER_SIZE = 1000        # PDFs are grouped in subfolders of 1,000 Retraction Watch IDs each
                          # (default; a database can store another size, 0 = one folder: see folder_size)

# ----------------------------------------------------------------------------- helpers
DOI_RE = re.compile(r"10\.\d{4,9}/\S+", re.I)


def clean_doi(raw: str | None) -> str | None:
    if not raw:
        return None
    m = DOI_RE.search(raw.strip())
    if not m:
        return None
    return m.group(0).rstrip(".,;").lower()


def safe_filename(title: str) -> str:
    """Turn a paper title into a file-system-safe name (without extension)."""
    t = unicodedata.normalize("NFC", title or "untitled")
    t = re.sub(r"<[^>]+>", "", t)                     # stray HTML tags
    t = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', " ", t)   # forbidden on Windows/Linux
    t = re.sub(r"\s+", " ", t).strip(" .")
    if not t:
        t = "untitled"
    if len(t) > MAX_TITLE_CHARS:
        cut = t[:MAX_TITLE_CHARS]
        space = cut.rfind(" ")
        if space >= MAX_TITLE_CHARS - 30:  # end at a word boundary if one is close
            cut = cut[:space]
        t = cut.rstrip(" .,;-")
    b = t.encode("utf-8")
    if len(b) > MAX_FILENAME_BYTES:
        t = b[:MAX_FILENAME_BYTES].decode("utf-8", "ignore").rstrip(" .")
    return t


def first_id(record_ids: str) -> str:
    """Smallest Retraction Watch ID of a paper, zero-padded to 6 digits so files sort by ID."""
    ids = [i.strip() for i in (record_ids or "").split(";") if i.strip()]
    nums = sorted(int(i) for i in ids if i.isdigit())
    return f"{nums[0]:06d}" if nums else (ids[0] if ids else "000000")


def subfolder(rw_id: str, size: int = FOLDER_SIZE) -> str:
    """Folder for a paper: blocks of `size` IDs, e.g. ID 001454 -> '001001-002000'; '' if size is 0 (one folder)."""
    if not size:
        return ""
    if not rw_id.isdigit():
        return "other"
    lo = (int(rw_id) - 1) // size * size + 1
    return f"{lo:06d}-{lo + size - 1:06d}"


def make_filename(record_ids: str, title: str, size: int = FOLDER_SIZE) -> str:
    """Path of the PDF relative to the output folder, without extension:
    '<ID block>/<RW ID> - <title>', e.g. '001001-002000/001454 - Circulatory Responses ...';
    with size 0 just '<RW ID> - <title>' (all files in one folder)."""
    rid = first_id(record_ids)
    folder = subfolder(rid, size)
    return f"{folder}/{rid} - {safe_filename(title)}" if folder else f"{rid} - {safe_filename(title)}"


def looks_like_pdf(first_bytes: bytes) -> bool:
    return b"%PDF" in first_bytes[:1024]


def looks_like_xml(first_bytes: bytes) -> bool:
    head = first_bytes[:1024].lstrip().lower()
    return head.startswith(b"<") and b"<html" not in head and b"<!doctype html" not in head


def xml_text(data: bytes) -> str:
    """Plain text of an Elsevier full-text XML: the raw text, or else the body sections."""
    x = data.decode("utf-8", "replace")
    m = (re.search(r"<xocs:rawtext[^>]*>(.*?)</xocs:rawtext>", x, re.S)
         or re.search(r"<ce:sections>(.*)</ce:sections>", x, re.S))
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(1))).strip() if m else ""


def xml_verdict(data: bytes) -> tuple[str, int]:
    """Is an Elsevier full-text XML really the article? Returns ('ok' | 'notice' | 'short_text', words).
    'notice': short and starts like a retraction / removal notice; 'short_text': too little text (XML_MIN_CHARS)."""
    text = xml_text(data)
    words = len(text.split())
    if words < XML_NOTICE_MAX_WORDS and NOTICE_HINT.search(text[:600]):
        return "notice", words
    if len(text) < XML_MIN_CHARS:
        return "short_text", words
    return "ok", words


# Elsevier replaces a withdrawn or removed article by a notice whose title starts with "WITHDRAWN:" / "REMOVED:"
# (sometimes "Withdrawn: ..."); the article text itself is gone. A retracted article ("RETRACTED: ...") is kept.
REMOVED_TITLE = re.compile(r"\s*(WITHDRAWN|REMOVED)\b", re.I)


def xml_title(data: bytes) -> str:
    """Title (dc:title) of an Elsevier full-text XML, '' if there is none."""
    m = re.search(r"<dc:title[^>]*>(.*?)</dc:title>", data.decode("utf-8", "replace"), re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(1))).strip() if m else ""


def xml_page_count(data: bytes) -> int | None:
    """Number of pages of the article from an Elsevier XML's page range, None if there is no numeric range
    (e.g. only an article number)."""
    first = re.search(rb"<prism:startingPage>\s*(\d+)\s*<", data)
    last = re.search(rb"<prism:endingPage>\s*(\d+)\s*<", data)
    if not (first and last) or int(last.group(1)) < int(first.group(1)):
        return None
    return int(last.group(1)) - int(first.group(1)) + 1


def pdf_page_count(path: Path) -> int | None:
    """Pages of a PDF, None if it can't be read."""
    import logging
    from pypdf import PdfReader
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    try:
        return len(PdfReader(str(path)).pages)
    except Exception:
        return None


def file_ext(source: str | None) -> str:
    """Extension of a downloaded full text: '.xml' for XML_SOURCES, otherwise '.pdf'."""
    return ".xml" if source in XML_SOURCES else ".pdf"


# ----------------------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    doi        TEXT PRIMARY KEY,
    record_ids TEXT,              -- Retraction Watch IDs sharing this DOI
    title      TEXT,
    filename   TEXT UNIQUE,
    status     TEXT DEFAULT 'pending',   -- pending | done | no_access | failed | incomplete | article_not_found
    source     TEXT,
    pdf_url    TEXT,
    error      TEXT,
    attempts   INTEGER DEFAULT 0,
    updated    REAL
);
CREATE INDEX IF NOT EXISTS idx_status ON papers(status);
CREATE TABLE IF NOT EXISTS no_doi (record_id TEXT PRIMARY KEY, title TEXT, raw_doi TEXT);
-- result of 'verify' for each downloaded PDF (cleared when the PDF is downloaded again)
CREATE TABLE IF NOT EXISTS checks (doi TEXT PRIMARY KEY, verdict TEXT, note TEXT, pages INTEGER, checked REAL);
-- settings of this collection, e.g. folder_size (see folder_size())
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
"""


def open_db(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    # until Nov 2026 'no_access' was called 'not_found' - too close to 'article_not_found'.
    # Only write if needed: an open write transaction would lock the database for other commands.
    if con.execute("SELECT 1 FROM papers WHERE status='not_found' LIMIT 1").fetchone():
        with con:
            n = con.execute("UPDATE papers SET status='no_access' WHERE status='not_found'").rowcount
        print(f"database: renamed status 'not_found' to 'no_access' for {n} papers (same meaning)", file=sys.stderr)
    return con


def folder_size(con, wanted: int | None = None) -> int:
    """Subfolder size of this collection: `wanted` if given (from --folder-size), else the size stored in the
    database, else FOLDER_SIZE. 0 = all files in one folder (e.g. the 4,236 control papers)."""
    if wanted is not None:
        if wanted < 0:
            sys.exit("--folder-size must be 0 (one folder) or a positive number")
        return wanted
    row = con.execute("SELECT value FROM settings WHERE key='folder_size'").fetchone()
    return int(row[0]) if row else FOLDER_SIZE


def store_folder_size(con, size: int):
    con.execute("INSERT OR REPLACE INTO settings VALUES ('folder_size', ?)", (str(size),))


def cmd_import(args):
    con = open_db(args.db)
    size = folder_size(con, getattr(args, "folder_size", None))
    with open(args.csv, newline="", encoding="utf-8-sig", errors="replace") as f:
        rows = list(csv.DictReader(f))
    cols = rows[0].keys() if rows else []
    doi_col = args.doi_col or next(c for c in cols if "doi" in c.lower())
    title_col = args.title_col or next(c for c in cols if c.lower() == "title")
    id_col = args.id_col or next((c for c in cols if c.lower() in ("id", "record id", "record_id")), None)

    by_doi: dict[str, dict] = {}
    no_doi = []
    for i, r in enumerate(rows):
        rid = (r.get(id_col) if id_col else None) or str(i + 1)
        doi = clean_doi(r.get(doi_col))
        if not doi:
            no_doi.append((rid, r.get(title_col, ""), r.get(doi_col, "")))
            continue
        e = by_doi.setdefault(doi, {"ids": [], "title": r.get(title_col, "")})
        e["ids"].append(rid)

    # file names start with the paper's (smallest) Retraction Watch ID, so they are unique
    used = {fn.lower() for (fn,) in con.execute("SELECT filename FROM papers")}
    known = {d for (d,) in con.execute("SELECT doi FROM papers")}
    new = 0
    for doi, e in by_doi.items():
        if doi in known:
            continue
        base = make_filename(";".join(e["ids"]), e["title"], size)
        fn, n = base, 2
        while fn.lower() in used:  # only possible with a malformed ID column
            fn, n = f"{base} ({n})", n + 1
        used.add(fn.lower())
        con.execute(
            "INSERT INTO papers(doi, record_ids, title, filename, updated) VALUES (?,?,?,?,?)",
            (doi, ";".join(e["ids"]), e["title"], fn, time.time()),
        )
        new += 1
    con.executemany("INSERT OR IGNORE INTO no_doi VALUES (?,?,?)", no_doi)
    if getattr(args, "folder_size", None) is not None:
        store_folder_size(con, size)
    con.commit()
    print(f"rows in CSV:        {len(rows)}")
    print(f"unique DOIs:        {len(by_doi)}  (new in DB: {new})")
    print(f"rows without DOI:   {len(no_doi)}  (stored in table 'no_doi')")


# ----------------------------------------------------------------------------- rate limiting
class HostLimiter:
    """Simple per-host spacing: at most `rps` request starts per second per host."""

    def __init__(self):
        self.locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.next_ok: dict[str, float] = defaultdict(float)
        self.penalty: dict[str, float] = defaultdict(float)
        self.refusals: dict[str, int] = defaultdict(int)   # consecutive refusals
        self.blocked: dict[str, str] = {}                   # host -> last refusal reason
        self.warned: set[str] = set()

    def is_blocked(self, url: str) -> bool:
        return (urlparse(url).hostname or "") in self.blocked

    def block(self, url: str, reason: str):
        """Stop contacting this host for the rest of the run."""
        host = urlparse(url).hostname or ""
        if host not in self.blocked:
            self.blocked[host] = reason
            print(f"! host {host}: {reason} - skipping it for the rest of this run", file=sys.stderr, flush=True)

    def refused(self, url: str, reason: str):
        """Download refused (403/429/bot check/HTML instead of PDF). Block host after BLOCK_AFTER in a row."""
        host = urlparse(url).hostname or ""
        self.refusals[host] += 1
        if self.refusals[host] >= BLOCK_AFTER and host not in self.blocked:
            self.blocked[host] = reason
            print(f"! host {host} refused {BLOCK_AFTER} downloads in a row ({reason}) "
                  f"- skipping it for the rest of this run", file=sys.stderr, flush=True)

    async def wait(self, url: str):
        host = urlparse(url).hostname or ""
        interval = 1.0 / HOST_RPS.get(host, DEFAULT_RPS) + self.penalty[host]
        async with self.locks[host]:
            now = time.monotonic()
            delay = self.next_ok[host] - now
            if delay > 0:
                await asyncio.sleep(delay)
            self.next_ok[host] = max(now, self.next_ok[host]) + interval

    def slow_down(self, url: str, seconds: float):
        """Host pushed back (429/403/5xx): pause it and widen its spacing."""
        host = urlparse(url).hostname or ""
        self.penalty[host] = min(self.penalty[host] * 2 + 0.5, 10)
        self.next_ok[host] = max(self.next_ok[host], time.monotonic() + seconds)
        if self.penalty[host] >= 10 and host not in self.warned:
            self.warned.add(host)
            print(f"! host {host} keeps pushing back (429/403/5xx) - slowed to 1 request "
                  f"every {1.0 / HOST_RPS.get(host, DEFAULT_RPS) + 10:.0f} s", file=sys.stderr, flush=True)

    def ok(self, url: str):
        """Successful response: let the extra spacing decay again."""
        host = urlparse(url).hostname or ""
        if self.penalty[host]:
            self.penalty[host] = self.penalty[host] * 0.7 if self.penalty[host] > 0.05 else 0.0


# ----------------------------------------------------------------------------- downloader
class StopRun(Exception):
    """An index/TDM API (a host in API_HOSTS) asked for a long pause, e.g. a daily quota.
    The run stops cleanly; papers not processed yet keep their status for the next run."""


class HostBlocked(Exception):
    """The host was skipped because it kept refusing downloads (see BLOCK_AFTER)."""


class Fetcher:
    def __init__(self, args, con):
        self.a = args
        self.con = con
        self.out = Path(args.out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.limiter = HostLimiter()
        self.sources = [s.strip() for s in args.sources.split(",") if s.strip()]
        self.els_key = os.environ.get("ELSEVIER_API_KEY")
        self.els_inst = os.environ.get("ELSEVIER_INSTTOKEN")
        self.wiley_tok = os.environ.get("WILEY_TDM_TOKEN")
        # T&F: only from the IP address T&F enabled (TANDF_IP); papers T&F was asked for before are not asked again
        self.tandf = "tandf" in self.sources and self.tandf_ip_ok(getattr(args, "tandf_ip_check", True))
        self.tandf_tried = {d for (d,) in con.execute(
            "SELECT doi FROM papers WHERE source='tandf' OR error LIKE '%tandf: %'")
            if self.tandf_was_asked(con, d)} if self.tandf else set()
        # Elsevier: also ask for the PDF and keep it instead of the XML if it is complete (ELSEVIER_PDF_SOURCE)
        self.elsevier_pdf = getattr(args, "elsevier_as", "xml") == "pdf"
        if self.elsevier_pdf and importlib.util.find_spec("pypdf") is None:
            print("  ! pypdf is not installed: Elsevier full texts are saved as XML only (pip install pypdf)")
            self.elsevier_pdf = False
        # DOI prefixes sent to the Wiley TDM API (Hindawi 10.1155 confirmed to work, Oct 2026)
        self.wiley_prefixes = tuple(p.strip().rstrip("/") + "/" for p in
                                    getattr(args, "wiley_prefixes", WILEY_PREFIXES).split(",") if p.strip())
        self.ua = f"RetractedPapersResearch/1.0 (mailto:{args.email})"
        self.stats = defaultdict(int)
        self.t0 = time.time()
        self.stop_reason = ""  # set when an API asks for a long pause (StopRun)
        self.last_ok: dict[str, tuple[str, dict]] = {}  # TDM host -> (url, headers) of a paper that worked
        self.access_noted: set[str] = set()
        self.fs_errors = 0  # file errors in a row (see FS_ERRORS_STOP)

    # -- HTTP with retries -------------------------------------------------
    async def send(self, client, url, headers, stream, max_hops=10):
        """GET that follows redirects itself, so every hop goes through the per-host
        rate limiter (a doi.org/repository link often redirects to a publisher host).
        Extra headers (API keys) are only sent to the host they were meant for."""
        first_host = urlparse(url).hostname
        for _ in range(max_hops):
            if self.limiter.is_blocked(url):
                raise HostBlocked(urlparse(url).hostname)
            await self.limiter.wait(url)
            if self.limiter.is_blocked(url):  # blocked while we were waiting for our turn
                raise HostBlocked(urlparse(url).hostname)
            h = headers if urlparse(url).hostname == first_host else \
                {k: v for k, v in (headers or {}).items() if k.lower() == "accept"}
            resp = await client.send(client.build_request("GET", url, headers=h), stream=stream)
            if resp.is_redirect and resp.headers.get("location"):
                url = str(resp.url.join(resp.headers["location"]))
                await resp.aclose()
                continue
            return resp
        raise httpx.TooManyRedirects(f"more than {max_hops} redirects", request=resp.request)

    async def request(self, client, url, *, headers=None, stream=False, tries=3):
        if urlparse(url).hostname in ONE_TRY_HOSTS:
            tries = 1   # each article only once (T&F terms)
        for attempt in range(tries):
            try:
                resp = await self.send(client, url, headers, stream)
            except (httpx.TransportError, httpx.TimeoutException):
                if attempt == tries - 1:
                    raise
                await asyncio.sleep(2 ** attempt + random.random())
                continue
            final = str(resp.url)  # penalise/reward the host that actually answered
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < tries - 1:
                ra = resp.headers.get("Retry-After", "")
                wait = float(ra) if ra.isdigit() else 5 * (attempt + 1)
                if wait > MAX_RETRY_AFTER:
                    reason = f"HTTP {resp.status_code}, asked to wait {int(wait)} s"
                    if (urlparse(final).hostname or "") in API_HOSTS:
                        # one of our index/TDM APIs (probably a quota): skipping it would mark every
                        # remaining paper as failed without a real lookup, so stop the run instead
                        await resp.aclose()
                        raise StopRun(f"{urlparse(final).hostname}: {reason} - probably a rate limit or "
                                      f"quota; run the same command again later")
                    # a publisher/repository site, e.g. "503, Retry-After: 3600": waiting would stall
                    # every paper on it, so leave it alone for this run (papers stay 'failed', retryable)
                    self.limiter.block(final, reason)
                    return resp
                self.limiter.slow_down(final, wait)
                await resp.aclose()
                continue  # the limiter now holds this host back for `wait` seconds
            host = urlparse(final).hostname or ""
            if host in API_HOSTS and resp.status_code == 401:
                await resp.aclose()
                raise StopRun(f"{host}: HTTP 401 - the API key was rejected; check the key in .env, "
                              f"then run the same command again")
            if host in API_HOSTS and resp.status_code == 429:  # still limited after all retries: quota
                await resp.aclose()
                raise StopRun(f"{host}: HTTP 429 after {tries} tries - rate limit or quota used up; "
                              f"run the same command again later")
            if resp.status_code < 400:
                self.limiter.ok(final)
                if urlparse(url).hostname != host:   # e.g. the Wiley API redirects every PDF to another host
                    self.limiter.ok(url)
            return resp
        return resp

    async def get_json(self, client, url, headers=None):
        r = await self.request(client, url, headers=headers)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    # -- candidate URL discovery -------------------------------------------
    async def candidates(self, client, doi, lookup_errors: list):
        """Yield (source, url, extra_headers) in priority order.
        Failed index lookups are appended to `lookup_errors`."""
        # some old (SICI) DOIs are stored with '<' / '>' already escaped as %3c / %3e - unescape first,
        # otherwise the '%' itself is escaped again (%253c) and the API does not find the article
        q = quote(unquote(doi), safe="")
        for src in self.sources:
            try:
                if src == "unpaywall":
                    j = await self.get_json(client, f"{UNPAYWALL}/{q}?email={quote(self.a.email)}")
                    if j:
                        locs = [j.get("best_oa_location")] + (j.get("oa_locations") or [])
                        seen = set()
                        for loc in filter(None, locs):
                            for key in ("url_for_pdf",):
                                u = loc.get(key)
                                if u and u not in seen:
                                    seen.add(u)
                                    yield "unpaywall", u, None
                elif src == "openalex":
                    j = await self.get_json(client, f"{OPENALEX}/works/doi:{doi}?mailto={quote(self.a.email)}")
                    if j:
                        locs = [j.get("best_oa_location")] + (j.get("locations") or [])
                        seen = set()
                        for loc in filter(None, locs):
                            u = loc.get("pdf_url")
                            if u and u not in seen:
                                seen.add(u)
                                yield "openalex", u, None
                elif src == "elsevier" and self.els_key and doi.startswith("10.1016/"):
                    # full text as XML first (it tells notices apart and gives the page range); the PDF is
                    # asked for afterwards and kept only if it is complete (see elsevier_full_pdf)
                    yield "elsevier", f"{ELSEVIER}/content/article/doi/{doi}?view=FULL", self.tdm_headers(src)
                elif src == "wiley" and self.wiley_handles(doi):
                    yield "wiley", f"{WILEY}/onlinelibrary/tdm/v1/articles/{q}", self.tdm_headers(src)
                elif src == "tandf" and self.tandf_handles(doi):
                    yield "tandf", f"{TANDF}/doi/pdf/{quote(unquote(doi), safe='/')}?download=true", None
                elif src == "crossref":
                    j = await self.get_json(client, f"{CROSSREF}/works/{q}?mailto={quote(self.a.email)}")
                    for link in ((j or {}).get("message", {}).get("link") or []):
                        if "pdf" in (link.get("content-type") or "") and link.get("URL"):
                            yield "crossref", link["URL"], None
            except StopRun:
                raise
            except Exception as e:  # a broken index lookup must not kill the paper
                self.stats[f"lookup_error_{src}"] += 1
                lookup_errors.append(f"{src}: lookup failed: {type(e).__name__}: {e}"[:300])
                if self.a.verbose:
                    print(f"  ! {src} lookup failed for {doi}: {e}", file=sys.stderr)

    # -- download one PDF (or Elsevier XML) ----------------------------------
    async def download(self, client, url, headers, dest: Path):
        xml = dest.suffix == ".xml"
        tmp = dest.with_name(dest.name + ".part")
        h = {"Accept": "application/pdf,*/*;q=0.8"}
        h.update(headers or {})
        try:
            r = await self.request(client, url, headers=h, stream=True)
        except HostBlocked as e:
            return f"skipped: {e} blocked for this run ({self.limiter.blocked.get(str(e))})"
        final = str(r.url)
        via = "" if urlparse(final).hostname == urlparse(url).hostname else f" via {urlparse(final).hostname}"
        try:
            if r.status_code != 200:
                if r.status_code in (403, 429):
                    self.limiter.slow_down(final, 10)
                if r.headers.get("cf-mitigated") == "challenge":
                    err = f"HTTP {r.status_code} (Cloudflare bot challenge)"
                else:
                    err = f"HTTP {r.status_code}"
                tandf_host = (urlparse(final).hostname or "") in ONE_TRY_HOSTS
                if tandf_host and r.headers.get("cf-mitigated") == "challenge":
                    # T&F's bot check: the TDM IP is not recognised (not on the VM, or the TDM period is over).
                    # Never try to get past it: stop asking T&F in this run.
                    self.limiter.block(final, "Cloudflare bot challenge - is this the VM with the T&F TDM "
                                              f"address {TANDF_IP}, and is the TDM period still running?")
                elif tandf_host and r.status_code in (401, 403):
                    pass   # this article is not in the university's subscription: no reason to stop
                elif r.status_code in (401, 403, 429):
                    host = urlparse(final).hostname or ""
                    if (r.status_code == 403 and self.limiter.refusals[host] + 1 >= BLOCK_AFTER
                            and await self.access_still_works(client, host)):
                        self.limiter.refusals[host] = 0
                    else:
                        self.limiter.refused(final, err)
                return err + via
            size, first = 0, b""
            dest.parent.mkdir(parents=True, exist_ok=True)  # ID-block subfolder
            with open(tmp, "wb") as f:
                async for chunk in r.aiter_bytes(65536):
                    if not first:
                        first = chunk
                        if xml and not looks_like_xml(first):
                            self.limiter.refused(final, "HTML page instead of XML")
                            return "not XML (got HTML/login page?)" + via
                        if not xml and not looks_like_pdf(first):
                            if (urlparse(final).hostname or "") not in ONE_TRY_HOSTS:
                                self.limiter.refused(final, "HTML page instead of PDF")
                            else:   # T&F answers an article outside the subscription with a web page
                                self.stats["tandf_no_pdf"] += 1
                            return "not a PDF (got HTML/login page?)" + via
                    size += len(chunk)
                    if size > MAX_PDF_BYTES:
                        return "too large"
                    f.write(chunk)
            if size < 1000:
                return "file too small"
            if xml and not any(m in tmp.read_bytes() for m in ELSEVIER_FULLTEXT_MARKERS):
                return "XML has no full text, only the abstract (not entitled?)"
            os.replace(tmp, dest)
            asked = urlparse(url).hostname or ""   # the API; `final` may be the host it redirected to
            for host in {asked, urlparse(final).hostname or ""}:
                self.limiter.refusals[host] = 0
            if asked in TDM_HOSTS:
                self.last_ok[asked] = (url, h)
            return None
        finally:
            await r.aclose()
            if tmp.exists():
                tmp.unlink()

    def tdm_headers(self, src) -> dict:
        if src == "elsevier":
            h = {"X-ELS-APIKey": self.els_key, "Accept": "text/xml"}
            if self.els_inst:
                h["X-ELS-Insttoken"] = self.els_inst
            return h
        return {"Wiley-TDM-Client-Token": self.wiley_tok}

    def earlier_success(self, host):
        """(url, headers) of a paper this API delivered in an earlier run. A restarted run retries the old
        failures (mostly 403: no licence) first, so its first BLOCK_AFTER papers may all be refused."""
        for src in TDM_SOURCES + (ELSEVIER_PDF_SOURCE,):
            for (url,) in self.con.execute("SELECT pdf_url FROM papers WHERE status='done' AND source=? "
                                           "ORDER BY updated DESC LIMIT 20", (src,)):
                if url and urlparse(url).hostname == host:
                    return url, self.tdm_headers("elsevier" if src == ELSEVIER_PDF_SOURCE else src)
        return None

    async def elsevier_full_pdf(self, client, doi, filename, xml_path: Path) -> str | None:
        """An Elsevier full-text XML was just saved: ask the API for the PDF as well. If the PDF is complete
        (see ELSEVIER_PDF_SOURCE), it replaces the XML and its URL is returned; otherwise it is only the first
        page and is not kept, the XML stays, and None is returned."""
        url = f"{ELSEVIER}/content/article/doi/{doi}"
        pdf_path = self.out / f"{filename}.pdf"
        try:
            err = await self.download(client, url, {**self.tdm_headers("elsevier"), "Accept": "application/pdf"},
                                      pdf_path)
        except StopRun:
            raise
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        if err:
            self.stats["elsevier_pdf_error"] += 1
            return None
        expected = xml_page_count(xml_path.read_bytes())
        pages = pdf_page_count(pdf_path)
        if pages and (pages >= expected if expected else pages > 1):
            xml_path.unlink()            # downloaded a moment ago in this run; the complete PDF replaces it
            return url
        pdf_path.unlink()                # only the first page: not kept
        self.stats["elsevier_pdf_first_page_only"] += 1
        return None

    async def access_still_works(self, client, host) -> bool:
        """A TDM API refused BLOCK_AFTER papers in a row: request a paper that worked earlier in this run
        (or, if none has yet, in an earlier run). True = access as such still works, the refusals were
        articles without a licence."""
        known = (self.last_ok.get(host) or self.earlier_success(host)) if host in TDM_HOSTS else None
        if not known:
            return False
        url, headers = known
        try:
            r = await self.request(client, url, headers=headers, stream=True)
        except (HostBlocked, httpx.HTTPError):
            return False
        await r.aclose()
        if r.status_code != 200:
            return False
        if host not in self.access_noted:
            self.access_noted.add(host)
            print(f"  {host} refused {BLOCK_AFTER} papers in a row, but a paper that worked before still "
                  f"works: no licence for those articles, going on", file=sys.stderr, flush=True)
        return True

    async def process(self, client, doi, filename, old_status="pending"):
        dest = self.out / f"{filename}.pdf"
        if dest.exists() and dest.stat().st_size > 1000:
            self.save(doi, "done", "already_on_disk", None, None)
            return
        xml_dest = self.out / f"{filename}.xml"
        if xml_dest.exists() and xml_dest.stat().st_size > 1000:   # Elsevier full text from an earlier run
            self.save(doi, "done", XML_SOURCES[0], None, None)
            return
        errors, tried, lookup_errors = [], set(), []
        notice = None  # (source, url, verdict) of an XML that turned out not to be the article (see xml_verdict)
        async for src, url, headers in self.candidates(client, doi, lookup_errors):
            if url in tried:
                continue
            tried.add(url)
            target = self.out / f"{filename}{file_ext(src)}"
            try:
                err = await self.download(client, url, headers, target)
            except StopRun:
                raise
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
            verdict = xml_verdict(target.read_bytes())[0] if err is None and src in XML_SOURCES else "ok"
            if verdict != "ok":
                err = XML_PROBLEMS[verdict]
                if old_status == "incomplete" or notice:
                    target.unlink()   # we already have a notice for this paper; this new file adds nothing
                else:                 # keep it like a notice PDF: '<RW ID> [notice] - <title>.xml' / '[short]'
                    os.replace(target, self.out / f"{marked_name(filename, verdict)}{file_ext(src)}")
                    notice = (src, url, verdict)
            if err is None:
                if src == "elsevier" and self.elsevier_pdf:
                    pdf_url = await self.elsevier_full_pdf(client, doi, filename, target)
                    if pdf_url:
                        src, url = ELSEVIER_PDF_SOURCE, pdf_url
                self.save(doi, "done", src, url, None)
                self.stats[f"done_{src}"] += 1
                return
            errors.append(f"{src}: {err} <{url[:120]}>")
        errors += lookup_errors
        if notice:
            self.save_notice(doi, *notice, " | ".join(errors)[:2000])
            self.stats["notice_only"] += 1
        elif old_status == "incomplete":
            # we still have the notice / first page: keep that status, just note why this try failed
            self.save(doi, "incomplete", None, None,
                      (" | ".join(errors) or "no PDF link found in any source")[:2000])
            self.stats["still_incomplete"] += 1
        elif not tried and not lookup_errors:
            self.save(doi, "no_access", None, None, "no PDF link found in any source")
            self.stats["no_access"] += 1
        else:
            # a failed index lookup means "unknown", not "no access" -> keep it retryable
            self.save(doi, "failed", None, None, " | ".join(errors)[:2000])
            self.stats["failed"] += 1

    def save(self, doi, status, source, url, error):
        if status == "incomplete":  # keep source/pdf_url of the notice we already have
            self.con.execute("UPDATE papers SET error=?, attempts=attempts+1, updated=? WHERE doi=?",
                             (error, time.time(), doi))
            self.con.commit()
            return
        self.con.execute(
            "UPDATE papers SET status=?, source=?, pdf_url=?, error=?, attempts=attempts+1, updated=? WHERE doi=?",
            (status, source, url, error, time.time(), doi),
        )
        if status == "done" and source != "already_on_disk":  # new file -> old check result is stale
            self.con.execute("DELETE FROM checks WHERE doi=?", (doi,))
        self.con.commit()

    def save_notice(self, doi, source, url, verdict, error):
        """The publisher's full text is only the retraction notice (or too short to be the article): the paper
        becomes 'incomplete' (like a notice PDF after 'mark-incomplete'), so the real article is still counted as missing."""
        self.con.execute("UPDATE papers SET status='incomplete', source=?, pdf_url=?, error=?, "
                         "attempts=attempts+1, updated=? WHERE doi=?", (source, url, error, time.time(), doi))
        self.con.execute("INSERT OR REPLACE INTO checks VALUES (?,?,?,?,?)",
                         (doi, verdict, f"{source}: {XML_PROBLEMS[verdict]}", 0, time.time()))
        self.con.commit()

    def progress(self, n_done, n_total):
        el = time.time() - self.t0
        rate = n_done / el if el else 0
        eta = (n_total - n_done) / rate / 3600 if rate else 0
        ok = sum(v for k, v in self.stats.items() if k.startswith("done_"))
        print(f"[{n_done}/{n_total}] ok={ok} no_access={self.stats['no_access']} "
              f"failed={self.stats['failed']}  {rate*60:.0f}/min  ETA {eta:.1f} h", flush=True)

    def can_handle(self, doi: str) -> bool:
        """Could any selected source give a PDF for this DOI? Papers that no source can handle
        (e.g. Phase B without a key, or a non-Elsevier DOI with --sources elsevier) are not touched,
        so their status and the reason from earlier runs are kept."""
        for src in self.sources:
            if src in ("unpaywall", "openalex", "crossref"):
                return True
            if src == "elsevier" and self.els_key and doi.startswith("10.1016/"):
                return True
            if src == "wiley" and self.wiley_handles(doi):
                return True
            if src == "tandf" and self.tandf_handles(doi):
                return True
        return False

    def tandf_handles(self, doi: str) -> bool:
        return self.tandf and doi.startswith(TANDF_PREFIXES) and doi not in self.tandf_tried

    @staticmethod
    def tandf_was_asked(con, doi) -> bool:
        """Was T&F really asked for this paper before (not just skipped because the host was blocked)?"""
        src, err = con.execute("SELECT source, error FROM papers WHERE doi=?", (doi,)).fetchone()
        return src == "tandf" or bool(re.search(r"tandf: (?!skipped)", err or ""))

    @staticmethod
    def tandf_ip_ok(check: bool) -> bool:
        """T&F enabled text and data mining only for TANDF_IP. Find this computer's own address towards
        tandfonline.com (a UDP 'connect' sends nothing) and refuse the source anywhere else."""
        if not check:
            return True
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((urlparse(TANDF).hostname, 443))
                mine = s.getsockname()[0]
        except OSError as e:
            mine = f"unknown ({e})"
        if mine == TANDF_IP:
            return True
        print(f"  ! source 'tandf' is skipped: this computer's address is {mine}; T&F allows text and data "
              f"mining only from {TANDF_IP} (the VM projektdke.cs.uni-magdeburg.de)")
        return False

    def wiley_handles(self, doi: str) -> bool:
        return bool(self.wiley_tok) and doi.startswith(self.wiley_prefixes) and not doi.startswith(WILEY_SKIP)

    async def run(self):
        retry_failed = self.a.retry_failed or self.a.retry_temporary
        statuses = ["pending"] + (["failed"] if retry_failed else []) \
                   + (["no_access"] if self.a.retry_no_access else []) \
                   + (["incomplete"] if getattr(self.a, "retry_incomplete", False) else [])
        sql =f"SELECT doi, filename, status, error, source FROM papers WHERE status IN ({','.join('?'*len(statuses))})"
        params = list(statuses)
        if self.a.prefix:
            sql += " AND doi LIKE ?"
            params.append(self.a.prefix.lower() + "%")
        rows = self.con.execute(sql + " ORDER BY doi", params).fetchall()
        if self.a.retry_temporary and not self.a.retry_failed:
            # only failures that may go away by themselves (timeouts, 5xx ...), not blocked sites
            rows = [r for r in rows if r[2] != "failed" or classify(r[2], r[3]) in TEMPORARY_REASONS]
        def notice_from_this_api(r):
            return r[2] == "incomplete" and r[4] in TDM_SOURCES and r[4] in self.sources
        same_api = [r for r in rows if notice_from_this_api(r)]
        if same_api:
            print(f"{len(same_api)} incomplete paper(s) left untouched: their notice came from the same "
                  f"publisher API ({', '.join(sorted({r[4] for r in same_api}))}), asking again gives the same file")
            rows = [r for r in rows if not notice_from_this_api(r)]
        todo = [(doi, fn, status) for doi, fn, status, *_ in rows if self.can_handle(doi)]
        if len(todo) < len(rows):
            asked = sum(1 for r in rows if r[0] in self.tandf_tried)
            print(f"{len(rows) - len(todo)} paper(s) left untouched: none of the sources "
                  f"({', '.join(self.sources)}) can handle them with the keys that are set"
                  + (f" ({asked} of them: T&F was asked before, each article only once)" if asked else ""))
        if self.a.limit:
            random.seed(0)
            random.shuffle(todo)
            todo = todo[: self.a.limit]
        # interleave publishers so per-host rate limits don't serialize the queue
        groups = defaultdict(list)
        for item in todo:
            groups[item[0].split("/")[0]].append(item)
        queue: asyncio.Queue = asyncio.Queue()
        while any(groups.values()):
            for k in list(groups):
                if groups[k]:
                    queue.put_nowait(groups[k].pop())
        total = queue.qsize()
        print(f"{total} DOIs to process with sources: {', '.join(self.sources)}")
        keys = {"elsevier": [("ELSEVIER_API_KEY", self.els_key), ("ELSEVIER_INSTTOKEN", self.els_inst)],
                "wiley": [("WILEY_TDM_TOKEN", self.wiley_tok)]}
        for src in self.sources:
            for name, value in keys.get(src, []):   # never print the keys themselves
                print(f"  {name}: {'set' if value else 'NOT SET'}")
            if src == "elsevier" and not self.els_key or src == "wiley" and not self.wiley_tok:
                print(f"  ! source '{src}' is skipped: its key is missing (put it in .env)")
            if src == "wiley" and self.wiley_tok:
                print(f"  Wiley TDM API is used for DOI prefixes: {', '.join(p.rstrip('/') for p in self.wiley_prefixes)}")
            if src == "elsevier" and self.els_key:
                print("  Elsevier: " + ("complete PDF if the API sends it, else the full-text XML"
                                        if self.elsevier_pdf else "full-text XML only"))
            if src == "tandf" and self.tandf:
                print(f"  Taylor & Francis: PDFs for {', '.join(p.rstrip('/') for p in TANDF_PREFIXES)}, one request "
                      f"every {1 / HOST_RPS[urlparse(TANDF).hostname]:.0f} s, each article once"
                      + (f"; {len(self.tandf_tried)} asked before, not asked again" if self.tandf_tried else ""))
        done = 0

        limits = httpx.Limits(max_connections=self.a.concurrency * 2, max_keepalive_connections=self.a.concurrency)
        async with httpx.AsyncClient(timeout=TIMEOUT, limits=limits,
                                     headers={"User-Agent": self.ua}) as client:
            async def worker():
                nonlocal done
                while not self.stop_reason:
                    try:
                        doi, fn, old_status = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    try:
                        await self.process(client, doi, fn, old_status)
                        self.fs_errors = 0
                    except StopRun as e:  # this paper is not saved, so it keeps its old status
                        self.stop_reason = self.stop_reason or str(e)
                        return
                    except OSError as e:  # e.g. the cloud folder timed out: this paper keeps its old status
                        self.fs_errors += 1
                        self.stats["file_error"] += 1
                        print(f"  ! {doi}: file error, paper left as it was: {e}", file=sys.stderr, flush=True)
                        if self.fs_errors >= FS_ERRORS_STOP:
                            self.stop_reason = self.stop_reason or (
                                f"{FS_ERRORS_STOP} file errors in a row - is the PDF folder reachable? (last: {e})")
                            return
                    done += 1
                    if done % self.a.progress_every == 0 or done == total:
                        self.progress(done, total)

            await asyncio.gather(*(worker() for _ in range(self.a.concurrency)))
        print("finished:", dict(self.stats))
        for host, reason in self.limiter.blocked.items():
            print(f"blocked host (skipped for the rest of the run): {host} - {reason}")
        if self.stop_reason:
            print(f"STOPPED EARLY after {done} of {total} DOIs - {self.stop_reason}. "
                  f"The remaining papers are untouched.",
                  flush=True)


def cmd_run(args):
    if "@" not in args.email:
        sys.exit("--email is required (Unpaywall/OpenAlex/Crossref ask for it)")
    con = open_db(args.db)
    if not con.execute("SELECT COUNT(*) FROM papers").fetchone()[0]:
        # a wrong --db path would otherwise create an empty DB and overwrite index.csv with nothing
        sys.exit(f"{os.path.abspath(args.db)} contains no papers - run 'import' first or check --db")
    check_pdf_folder(con, Path(args.out), args)
    fetcher = Fetcher(args, con)
    try:
        asyncio.run(fetcher.run())
    except KeyboardInterrupt:
        print("\nstopped - progress is saved, just run the same command again to resume")
    write_index(con, Path(args.out))
    if fetcher.stop_reason:
        sys.exit(3)  # non-zero, so a launcher log shows that the run did not finish


# ----------------------------------------------------------------------------- index / rename
INDEX_COLUMNS = ["rw_id", "all_rw_ids", "doi", "doi_prefix", "title", "folder", "filename",
                 "status", "pdf_check", "source", "pdf_url", "error"]


def write_index(con, out: Path):
    """Write <out>/index.csv: one row per paper (incl. rows without DOI), sorted by RW ID.
    'folder', 'filename' and 'pdf_check' (result of 'verify') are only filled for downloaded papers.
    UTF-8 with BOM so Excel shows non-ASCII titles correctly."""
    rows = []
    for doi, ids, title, fn, status, check, source, url, err in con.execute(
            "SELECT p.doi, record_ids, title, filename, status, c.verdict, source, pdf_url, error "
            "FROM papers p LEFT JOIN checks c ON c.doi = p.doi"):
        if status in MARKED_STATUSES:  # the file on disk is the marked notice / first page
            fn = marked_name(fn, check)
        folder, _, name = fn.rpartition("/")
        done = status == "done" or status in MARKED_STATUSES
        rows.append([first_id(ids), ids, doi, doi.split("/")[0], title, folder if done else "",
                     f"{name}{file_ext(source)}" if done else "", status, (check or "") if done else "",
                     source, url, (err or "")[:300]])
    for rid, title, raw in con.execute("SELECT record_id, title, raw_doi FROM no_doi"):
        rows.append([first_id(rid), rid, raw, "", title, "", "", "no_doi", "", "", "", "no usable DOI in the CSV"])
    rows.sort(key=lambda r: r[0])
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / "index.csv.part"
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(INDEX_COLUMNS)
        w.writerows(rows)
    os.replace(tmp, out / "index.csv")
    print(f"index written: {out / 'index.csv'} ({len(rows)} rows)")


def cmd_index(args):
    con = open_db(args.db)
    if not con.execute("SELECT COUNT(*) FROM papers").fetchone()[0]:
        sys.exit(f"{os.path.abspath(args.db)} contains no papers - check --db (index.csv not touched)")
    write_index(con, Path(args.out))


# ----------------------------------------------------------------------------- summary for the library
# How the still-missing papers of the big publishers can be obtained legally. The Elsevier and Wiley APIs
# were used in Phase B (29-31 Oct 2026); what is still missing there was refused, not found or only a notice.
ROUTES = {
    "10.1155": "Wiley TDM API done (Oct 2026); the rest: not found at Wiley or only the notice - library",
    "10.1002": "Wiley TDM API done (Oct 2026); the rest: no licence, not found, only the notice, Cochrane reviews - library",
    "10.1111": "Wiley TDM API done (Oct 2026); the rest: no licence, not found or only the notice - library",
    "10.1016": "Elsevier API done (Oct 2026, full text as XML); the rest: no licence or only the notice - library",
    "10.1109": "IEEE - no public TDM PDF API; library arrangement",
    "10.1007": "Springer Nature TDM - library", "10.1186": "Springer Nature TDM - library",
    "10.1038": "Springer Nature TDM - library",
    "10.1080": "Taylor & Francis - asked about TDM (Oct 2026); otherwise library",
    "10.2147": "Dove Medical Press (Taylor & Francis) - asked about TDM (Oct 2026); otherwise library",
    "10.1088": "IOP Publishing - offered to deliver PDF/XML (Oct 2026), waits for our answer",
    "10.1177": "SAGE - library", "10.3233": "IOS Press - library",
}
REASONS = ["closed access (no open-access copy)", "blocked by bot protection (Cloudflare)",
           "refused by site (HTTP 401/403/429)", "HTML page instead of PDF",
           "network error / timeout (worth retrying)", "TLS certificate error on site",
           "broken link (HTTP 404/410)", "index lookup error (worth retrying)", "other",
           "article not found (removed by the publisher, only the notice exists)",
           "PDF is only a retraction notice or first page"]   # keep this one last: REASONS[-1]
REMOVED_REASON = REASONS[9]
# 'verify' verdicts meaning the downloaded PDF is not the full article
INCOMPLETE_VERDICTS = ("notice", "short", "short_text")
# 'mark-incomplete' keeps such a file under a marked name, e.g. '001454 [notice] - Title.pdf';
# 'mark-removed' renames the notice of an article the publisher removed to '001454 [removed] - Title.xml'
MARK_LABELS = {"notice": "notice", "short": "first page", "short_text": "short", "removed": "removed"}
# statuses whose file on disk has a marked name (see marked_name)
MARKED_STATUSES = ("incomplete", "article_not_found")


def marked_name(filename: str, verdict: str | None) -> str:
    """File name (without .pdf) under which an incomplete PDF is kept: the status goes right
    after the RW ID, e.g. '001001-002000/001454 - Title' -> '001001-002000/001454 [notice] - Title'."""
    if verdict not in MARK_LABELS:
        return filename
    folder, slash, name = filename.rpartition("/")
    rid, sep, title = name.partition(" - ")
    marked = f"{rid} [{MARK_LABELS[verdict]}]{sep}{title}" if sep else f"{name} [{MARK_LABELS[verdict]}]"
    return f"{folder}{slash}{marked}"
# failures that may go away by themselves - retried with --retry-temporary
TEMPORARY_REASONS = {REASONS[4], REASONS[7], REASONS[8]}


def classify(status: str, error: str | None) -> str:
    """One main reason per missing paper (most informative first)."""
    if status == "no_access":
        return REASONS[0]
    if status == "article_not_found":
        return REMOVED_REASON
    e = error or ""
    if "Cloudflare" in e:
        return REASONS[1]
    if re.search(r"HTTP (401|403|429)", e):
        return REASONS[2]
    if "HTML page instead of PDF" in e or "not a PDF" in e:
        return REASONS[3]
    if re.search(r"Timeout|ReadError|getaddrinfo|All connection attempts|RemoteProtocolError|ConnectError: +<", e):
        return REASONS[4]
    if "CERTIFICATE" in e or "SSL" in e or "TLS" in e:
        return REASONS[5]
    if re.search(r"HTTP (404|410)", e):
        return REASONS[6]
    if "lookup failed" in e:
        return REASONS[7]
    return REASONS[8]


def publisher_names(con, prefixes, email):
    """Publisher name per DOI prefix from Crossref (/prefixes/<p>), cached in the DB."""
    con.execute("CREATE TABLE IF NOT EXISTS publishers (prefix TEXT PRIMARY KEY, name TEXT)")
    names = dict(con.execute("SELECT prefix, name FROM publishers"))
    todo = [p for p in prefixes if p not in names]
    if todo:
        print(f"looking up {len(todo)} publisher names at Crossref ...")
    with httpx.Client(timeout=TIMEOUT, headers={"User-Agent": f"RetractedPapersResearch/1.0 (mailto:{email})"}) as c:
        for i, p in enumerate(todo):
            time.sleep(1.0 / HOST_RPS["api.crossref.org"])
            try:
                r = c.get(f"{CROSSREF}/prefixes/{p}", params={"mailto": email})
                name = r.json()["message"]["name"] if r.status_code == 200 else ""
            except Exception:
                continue  # not cached -> tried again next time
            names[p] = name
            con.execute("INSERT OR REPLACE INTO publishers VALUES (?,?)", (p, name))
            if i % 50 == 49:
                con.commit()
    con.commit()
    return names


def cmd_summary(args):
    con = open_db(args.db)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rows = con.execute("SELECT p.doi, record_ids, title, status, error, c.verdict "
                       "FROM papers p LEFT JOIN checks c ON c.doi = p.doi").fetchall()
    per = defaultdict(lambda: defaultdict(int))
    missing = []
    for doi, ids, title, status, err, check in rows:
        p = doi.split("/")[0]
        per[p]["total"] += 1
        if status == "done" and check not in INCOMPLETE_VERDICTS:
            per[p]["done"] += 1
            continue
        if status in ("done", "incomplete"):  # we only have a notice / first page
            status, reason = "pdf_incomplete", REASONS[-1]
        else:
            reason = classify(status, err) if status != "pending" else "not processed yet"
        per[p][reason] += 1
        missing.append((p, doi, first_id(ids), ids, title, status, reason))
    names = {} if args.no_names else publisher_names(con, sorted(per), args.email)
    order = sorted(per, key=lambda p: -(per[p]["total"] - per[p]["done"]))
    rank = {p: i for i, p in enumerate(order)}

    with open(out / "publisher_summary.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["doi_prefix", "publisher", "papers", "full_text_pdfs", "missing", "missing_%",
                    "suggested_route"] + REASONS)
        for p in order:
            d = per[p]
            miss = d["total"] - d["done"]
            w.writerow([p, names.get(p, ""), d["total"], d["done"], miss, f"{100 * miss / d['total']:.0f}",
                        ROUTES.get(p, "")] + [d[r] for r in REASONS])

    missing.sort(key=lambda m: (rank[m[0]], m[1]))
    with open(out / "missing_by_publisher.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["publisher", "doi_prefix", "doi", "rw_id", "all_rw_ids", "title", "status", "reason"])
        for p, doi, rid, ids, title, status, reason in missing:
            w.writerow([names.get(p, ""), p, doi, rid, ids, title, status, reason])

    # console summary
    total, done = len(rows), sum(per[p]["done"] for p in per)
    incomplete = sum(per[p][REASONS[-1]] for p in per)
    print(f"\npapers with DOI: {total}   full-text PDFs: {done} ({100 * done / total:.1f}%)   missing: {total - done}"
          + (f"  (incl. {incomplete} PDFs that are only a notice / first page)" if incomplete else ""))
    print("\nmain reasons for missing PDFs:")
    reasons = defaultdict(int)
    for m in missing:
        reasons[m[6]] += 1
    for r, n in sorted(reasons.items(), key=lambda x: -x[1]):
        print(f"  {n:6}  {r}")
    print(f"\nmissing by publisher (top {args.top}):")
    for p in order[:args.top]:
        d = per[p]
        print(f"  {p:<9} {names.get(p, '')[:38]:<38} {d['total'] - d['done']:6} of {d['total']:6} missing")
    print(f"\nwritten: {out / 'publisher_summary.csv'}\n         {out / 'missing_by_publisher.csv'} ({len(missing)} rows)")


# ----------------------------------------------------------------------------- verify downloaded PDFs
VERIFY_PAGES = 3          # pages read from the start of each PDF
LONG_PDF_PAGES = 60       # longer than this: probably a whole issue / supplement
STOPWORDS = set("with from that this their between among into using based study analysis effect effects "
                "role during after under over versus which through".split())
VERDICT_ORDER = ["unreadable", "mismatch", "notice", "short", "short_text", "check", "no_text", "ok"]
# wording of retraction notices / notes (a "RETRACTED" watermark on a real article does not match)
NOTICE_RE = re.compile(r"\bretraction\b|\bhas been retracted\b|\bwas retracted\b|\bis retracted\b|"
                       r"\bhas been withdrawn\b|\bwas withdrawn\b|\bis withdrawn\b|\bwithdrawal\b|"
                       r"\bretracts\b|\beditor s note\b")


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = re.sub(r"-\s*\n\s*", "", text)          # words hyphenated across lines
    return re.sub(r"[^a-z0-9]+", " ", text)


def verify_pdf(path: str, title: str, doi: str) -> dict:
    """Check one PDF: readable? text layer? title words and DOI on the first pages?"""
    import logging
    from pypdf import PdfReader
    logging.getLogger("pypdf").setLevel(logging.ERROR)  # font warnings are not our problem
    r = {"pages": 0, "title_match": "", "doi_in_pdf": "", "verdict": "", "note": ""}
    try:
        reader = PdfReader(path)
        r["pages"] = len(reader.pages)
        raw = "\n".join((reader.pages[i].extract_text() or "") for i in range(min(VERIFY_PAGES, r["pages"])))
    except Exception as e:
        r.update(verdict="unreadable", note=f"{type(e).__name__}: {e}"[:150])
        return r
    text = _norm(raw)
    words = [w for w in _norm(title).split() if len(w) >= 4 and w not in STOPWORDS] or _norm(title).split()
    have = set(text.split())
    score = sum(w in have for w in words) / max(1, len(words))
    doi_hit = doi.lower() in re.sub(r"\s+", "", raw.lower())
    r["title_match"], r["doi_in_pdf"] = f"{score:.2f}", "yes" if doi_hit else "no"
    notes = []
    if len(text.strip()) < 200:
        r["verdict"] = "no_text"
        notes.append("no text layer (scanned?) - check by hand")
    elif doi_hit or score >= 0.8:
        r["verdict"] = "ok"
    elif score >= 0.5:
        r["verdict"] = "check"
        notes.append("title only partly found")
    else:
        r["verdict"] = "mismatch"
        notes.append("title and DOI not found - probably a different document")
    if r["pages"] > LONG_PDF_PAGES:
        notes.append(f"{r['pages']} pages - whole issue or supplement?")
    if r["pages"] <= 2 and r["verdict"] in ("ok", "check", "mismatch"):
        # a notice repeats the original title and DOI, so the checks above cannot tell it apart
        if NOTICE_RE.search(text):
            r["verdict"] = "notice"
            notes[:] = ["1-2 pages that read like a retraction notice - probably not the article itself"]
        elif r["verdict"] != "mismatch":
            r["verdict"] = "short"
            notes.append("only 1-2 pages - a short article, or just the first page / abstract")
    r["note"] = "; ".join(notes)
    return r


# ----------------------------------------------------------------------------- PDF folder guard
FOLDER_CHECK_MIN = 20      # only check once at least this many PDFs are expected
FOLDER_CHECK_SHARE = 0.9   # refuse to work if fewer than 90% of the expected PDFs are on disk


def check_pdf_folder(con, out: Path, args):
    """Refuse to work on a PDF folder that is (temporarily) missing most of its files.

    A sync folder with 'virtual files' (Nextcloud, OneDrive) can look empty when its client is not
    running. Then 'run' would download everything again, 'rename' would update the database for files
    it cannot see, and 'verify' / 'mark-incomplete' would report nonsense. --skip-folder-check overrides."""
    if getattr(args, "skip_folder_check", False):
        return
    expected = [(marked_name(fn, v) if status in MARKED_STATUSES else fn) + file_ext(src)
                for fn, status, v, src in con.execute(
                    "SELECT filename, status, c.verdict, p.source FROM papers p LEFT JOIN checks c ON c.doi = p.doi "
                    f"WHERE p.status IN ('done', {','.join('?' * len(MARKED_STATUSES))})", MARKED_STATUSES)]
    if len(expected) < FOLDER_CHECK_MIN:
        return
    present = sum(1 for fn in expected if (out / fn).exists())
    if present < FOLDER_CHECK_SHARE * len(expected):
        sys.exit(f"STOPPED: only {present} of {len(expected)} PDFs that the database expects are in {out}.\n"
                 f"Is this the right --out folder? If it is a Nextcloud/OneDrive folder with 'virtual files', "
                 f"start the sync client first - without it Windows cannot show the files.\n"
                 f"Nothing was changed. If the folder really is meant to be empty or new, add --skip-folder-check.")


MANUAL_CHECK = "manual check"   # a 'checks' note starting with this is a person's decision


def papers_to_verify(con) -> list:
    """Downloaded PDFs to check. Left out: XML full texts (see xml_to_verify) and
    PDFs a person has already looked at (check note 'manual check ...'), so 'verify' never
    overwrites their decision. A new download of the paper clears the note (see Fetcher.save)."""
    return con.execute(
        "SELECT p.doi, record_ids, title, filename FROM papers p LEFT JOIN checks c ON c.doi = p.doi "
        f"WHERE p.status='done' AND COALESCE(p.source, '') NOT IN ({','.join('?' * len(XML_SOURCES))}) "
        "AND COALESCE(c.note, '') NOT LIKE ?", [*XML_SOURCES, MANUAL_CHECK + "%"]).fetchall()


def xml_to_verify(con) -> list:
    """Downloaded XML full texts to check with xml_verdict (same columns as papers_to_verify)."""
    return con.execute(
        "SELECT p.doi, record_ids, title, filename FROM papers p LEFT JOIN checks c ON c.doi = p.doi "
        f"WHERE p.status='done' AND p.source IN ({','.join('?' * len(XML_SOURCES))}) "
        "AND COALESCE(c.note, '') NOT LIKE ?", [*XML_SOURCES, MANUAL_CHECK + "%"]).fetchall()


def verify_xml(path: Path) -> dict:
    """Check result for an XML full text, in the same form as verify_pdf."""
    r = {"pages": 0, "title_match": "", "doi_in_pdf": ""}
    if not path.exists():
        return {**r, "verdict": "unreadable", "note": "file not found"}
    verdict, words = xml_verdict(path.read_bytes())
    return {**r, "verdict": verdict, "note": f"XML full text, {words} words"}


def cmd_verify(args):
    """Check every downloaded PDF against its title and DOI, and every XML full text for its length
    (xml_verdict); write <out-dir>/verify.csv. Files with a manual decision are not checked again."""
    import importlib.util
    if importlib.util.find_spec("pypdf") is None:
        sys.exit("verify needs pypdf:  pip install pypdf cryptography")
    from concurrent.futures import ProcessPoolExecutor
    con = open_db(args.db)
    out, rep = Path(args.out), Path(args.out_dir)
    check_pdf_folder(con, out, args)
    rep.mkdir(parents=True, exist_ok=True)
    papers, xmls = papers_to_verify(con), xml_to_verify(con)
    skipped = con.execute("SELECT COUNT(*) FROM papers WHERE status='done'").fetchone()[0] - len(papers) - len(xmls)
    if args.limit:
        papers, xmls = papers[:args.limit], xmls[:args.limit]
    print(f"checking {len(papers)} PDFs with {args.workers} processes and {len(xmls)} XML full texts "
          f"({skipped} skipped: decided by hand) ...", flush=True)
    results = []
    with ProcessPoolExecutor(args.workers) as pool:
        jobs = [(p, pool.submit(verify_pdf, str(out / f"{p[3]}.pdf"), p[2] or "", p[0])) for p in papers]
        for i, (p, job) in enumerate(jobs, 1):
            try:
                r = job.result()
            except Exception as e:  # e.g. a worker crashed on a malformed PDF
                r = {"pages": 0, "title_match": "", "doi_in_pdf": "", "verdict": "unreadable",
                     "note": f"{type(e).__name__}: {e}"[:150]}
            results.append((p, r))
            if i % 500 == 0:
                print(f"  {i}/{len(papers)}", flush=True)
    results += [(p, verify_xml(out / f"{p[3]}.xml")) for p in xmls]
    xml_dois = {p[0] for p in xmls}
    results.sort(key=lambda x: (VERDICT_ORDER.index(x[1]["verdict"]), first_id(x[0][1])))
    with con:  # keep the verdicts, so index.csv and summary can use them
        con.executemany("INSERT OR REPLACE INTO checks VALUES (?,?,?,?,?)",
                        [(p[0], r["verdict"], r["note"], r["pages"], time.time()) for p, r in results])
    with open(rep / "verify.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["verdict", "note", "rw_id", "doi", "title", "folder", "filename", "pages",
                     "title_match", "doi_in_pdf", "size_kb"])
        for (doi, ids, title, fn), r in results:
            folder, _, name = fn.rpartition("/")
            ext = ".xml" if doi in xml_dois else ".pdf"
            path = out / f"{fn}{ext}"
            size = path.stat().st_size // 1024 if path.exists() else ""
            w.writerow([r["verdict"], r["note"], first_id(ids), doi, title, folder, f"{name}{ext}",
                        r["pages"], r["title_match"], r["doi_in_pdf"], size])
    counts = defaultdict(int)
    for _, r in results:
        counts[r["verdict"]] += 1
    print("\nresult:")
    for v in VERDICT_ORDER:
        print(f"  {v:<11} {counts[v]}")
    long_ = sum(1 for _, r in results if "whole issue" in r["note"])
    print(f"  (note: {long_} very long PDFs - whole issue or supplement?)")
    # Windows/sync clients sometimes rename a file to its old 8.3 short name, e.g. '049929~1.PDF'
    short_names = [p for p in out.rglob("*") if p.is_file() and re.search(r"~\d+\.pdf$", p.name, re.I)]
    if short_names:
        print(f"  ! {len(short_names)} file(s) with a Windows short name (renamed by the sync client?) - "
              f"give them their real name again, see index.csv:")
        for p in short_names[:20]:
            print(f"    {p.relative_to(out)}")
    print(f"written: {rep / 'verify.csv'}")
    if not args.limit:
        write_index(con, out)  # adds the verdicts as column 'pdf_check'


def cmd_mark_incomplete(args):
    """Keep files that 'verify' found to be only a notice / first page / too short under a marked name
    ('<RW ID> [notice] - <title>.pdf', '[first page]', '[short]' for XML) and set their papers to status 'incomplete',
    so a later run with --retry-incomplete can fetch the real article. Never deletes anything."""
    con = open_db(args.db)
    out = Path(args.out)
    check_pdf_folder(con, out, args)
    rows = con.execute("SELECT p.doi, p.filename, c.verdict, p.source FROM papers p JOIN checks c ON c.doi = p.doi "
                       f"WHERE p.status='done' AND c.verdict IN ({','.join('?' * len(INCOMPLETE_VERDICTS))})",
                       INCOMPLETE_VERDICTS).fetchall()
    plan = [(doi, out / f"{fn}{file_ext(src)}", out / f"{marked_name(fn, v)}{file_ext(src)}", v)
            for doi, fn, v, src in rows]
    missing = [p for p in plan if not p[1].exists()]
    clash = [p for p in plan if p[2].exists()]
    plan = [p for p in plan if p not in missing and p not in clash]
    counts = defaultdict(int)
    for p in plan:
        counts[p[3]] += 1
    print(f"{len(plan)} files to mark: " + ", ".join(f"{n} as [{MARK_LABELS[v]}]" for v, n in counts.items()))
    for _, src, dst, _ in plan[:5]:
        print(f"  {src.parent.name}/{src.name[:70]}\n   -> {dst.parent.name}/{dst.name[:70]}")
    if plan:
        print(f"  longest new path: {max(len(str(p[2])) for p in plan)} characters")
    if missing or clash:
        print(f"skipped: {len(missing)} files not found on disk, {len(clash)} marked file already exists "
              f"(e.g. {(missing or clash)[0][1].name})")
    if args.dry_run:
        print("dry run - nothing changed")
        return
    done = []
    try:
        for doi, src, dst, _ in plan:
            os.rename(src, dst)
            done.append((src, dst))
    except OSError as e:  # undo, so files and database stay consistent
        for src, dst in reversed(done):
            os.rename(dst, src)
        sys.exit(f"rename failed ({e}) - undone, nothing changed")
    with con:
        con.executemany("UPDATE papers SET status='incomplete', updated=? WHERE doi=?",
                        [(time.time(), doi) for doi, *_ in plan])
    print(f"marked {len(done)} files; their papers now have status 'incomplete' "
          f"(fetch the real article later with: run ... --retry-incomplete)")
    write_index(con, out)


def cmd_mark_removed(args):
    """Papers whose Elsevier XML is only the notice of a WITHDRAWN / REMOVED article (title starts with that word):
    the publisher has removed the article text, so the paper becomes 'article_not_found' and its notice is kept
    as '<RW ID> [removed] - <title>.xml'. Retracted articles ("RETRACTED: ...") are not touched. Never deletes."""
    con = open_db(args.db)
    out = Path(args.out)
    check_pdf_folder(con, out, args)
    rows = con.execute("SELECT p.doi, p.filename, c.verdict, p.source, c.pages FROM papers p "
                       "LEFT JOIN checks c ON c.doi = p.doi "
                       f"WHERE p.status='incomplete' AND p.source IN ({','.join('?' * len(XML_SOURCES))})",
                       XML_SOURCES).fetchall()
    plan, missing, clash = [], [], []
    for doi, fn, v, src, pages in rows:
        path = out / f"{marked_name(fn, v)}{file_ext(src)}"
        if not path.exists():
            missing.append(path)
            continue
        title = xml_title(path.read_bytes())
        if REMOVED_TITLE.match(title):
            dst = out / f"{marked_name(fn, 'removed')}{file_ext(src)}"
            (clash if dst.exists() else plan).append((doi, path, dst, title, pages))
    words = defaultdict(int)
    for p in plan:
        words[REMOVED_TITLE.match(p[3]).group(1).upper()] += 1
    print(f"{len(rows)} incomplete papers with a notice XML; {len(plan)} of them were removed by the publisher ("
          + ", ".join(f"{n} {w}" for w, n in sorted(words.items())) + ") -> status 'article_not_found', tag [removed]")
    for _, src, dst, title, _ in plan[:5]:
        print(f"  {src.parent.name}/{src.name[:70]}\n   -> {dst.parent.name}/{dst.name[:70]}\n      title: {title[:70]}")
    if missing or clash:
        print(f"skipped: {len(missing)} notice files not found on disk, {len(clash)} [removed] file already exists "
              f"(e.g. {(missing or [c[1] for c in clash])[0].name})")
    if args.dry_run:
        print("dry run - nothing changed")
        return
    done = []
    try:
        for _, src, dst, _, _ in plan:
            os.rename(src, dst)
            done.append((src, dst))
    except OSError as e:  # undo, so files and database stay consistent
        for src, dst in reversed(done):
            os.rename(dst, src)
        sys.exit(f"rename failed ({e}) - undone, nothing changed")
    now = time.time()
    with con:
        con.executemany("UPDATE papers SET status='article_not_found', updated=? WHERE doi=?",
                        [(now, doi) for doi, *_ in plan])
        con.executemany("INSERT OR REPLACE INTO checks VALUES (?,?,?,?,?)",
                        [(doi, "removed", f"removed by the publisher, notice title: {title[:200]}", pages or 0, now)
                         for doi, _, _, title, pages in plan])
    print(f"marked {len(done)} papers as 'article_not_found' (files renamed to '... [removed] - ...')")
    write_index(con, out)


# ----------------------------------------------------------------------------- PDFs downloaded by hand
# 'import-manual' files PDFs that a person downloaded in the browser (any file name) into the collection.
MANUAL_SOURCE = "manual"
# papers a manually downloaded PDF can belong to: everything without a full text, incl. the ones with only a notice
MANUAL_CANDIDATES = ("failed", "no_access", "incomplete", "pending")
# ... and the papers whose full text is only an XML (Elsevier): the supervisor needs PDFs (16 Dec 2026). When their
# PDF is imported, the XML is moved, never deleted, to <out>/_xml/<same name>.xml.
XML_KEPT_DIR = "_xml"
TITLE_MATCH_MIN = 0.8      # share of the title's words that must be on the first pages
TITLE_MATCH_GAP = 0.15     # ... and this much more than for the second-best paper, else it is unclear
TITLE_MIN_WORDS = 4        # a title with fewer distinctive words is too generic to match a PDF without its DOI
IMPORT_LOG = "import_log.csv"
CHECK_DIR = "_check"       # inside the inbox: files that need a look by hand


def _title_words(title: str) -> set:
    return {w for w in _norm(title).split() if len(w) >= 4 and w not in STOPWORDS} or set(_norm(title).split())


def match_manual_pdf(raw: str, candidates: dict, words: dict) -> tuple[str | None, str]:
    """Which paper is this PDF? raw = text of its first pages; candidates = {doi: title} of the papers still
    without a full text; words = {doi: title words}. Returns (doi, how) or (None, reason).
    1. A candidate's DOI on the first pages (the longest one, so 10.1/x.11 wins over 10.1/x.1).
    2. Otherwise the title: TITLE_MATCH_MIN of its words found, and clearly better than any other paper."""
    # without spaces a DOI broken over two lines is whole again; but then nothing marks where it ends, so every
    # place where a DOI starts is checked against the candidates (e.g. a notice's own DOI comes before the article's)
    compact = re.sub(r"\s+", "", raw.lower())
    found = set()
    for m in re.finditer(r"10\.\d{4,9}/", compact):
        s = compact[m.start():m.start() + 200]
        for k in range(len(s), m.end() - m.start(), -1):   # longest candidate DOI that starts here
            if s[:k] in candidates:
                found.add(s[:k])
                break
    if len(found) == 1:
        return found.pop(), "DOI"
    have = set(_norm(raw).split())
    # several DOIs (e.g. in the references): the title decides between them. Without a DOI, only titles with
    # enough distinctive words can decide ("Analysis of a System" would fit almost any PDF).
    pool = found or [d for d in candidates if len(words[d]) >= TITLE_MIN_WORDS]
    scores = sorted(((sum(w in have for w in words[d]) / max(1, len(words[d])), d) for d in pool), reverse=True)
    if not scores or scores[0][0] < TITLE_MATCH_MIN:
        return None, "no DOI or title of a missing paper found on the first pages"
    if len(scores) > 1 and scores[1][0] > scores[0][0] - TITLE_MATCH_GAP:
        return None, f"unclear: fits {scores[0][1]} and {scores[1][1]} about equally"
    return scores[0][1], f"title ({scores[0][0]:.2f})"


def cmd_import_manual(args):
    """File PDFs downloaded by hand (into one inbox folder, any file name) into the collection: find each PDF's
    paper by DOI or title, check it like 'verify', move a full text to '<ID block>/<RW ID> - <title>.pdf' and set the
    paper to 'done' (source 'manual'). Papers with only an XML full text take a PDF too; their XML is moved to
    '_xml/'. Notices, unclear files and duplicates go to <inbox>/_check; every file is listed in
    <inbox>/import_log.csv. Never deletes anything; --dry-run only prints the plan."""
    import importlib.util
    import logging
    import shutil
    if importlib.util.find_spec("pypdf") is None:
        sys.exit("import-manual needs pypdf:  pip install pypdf cryptography")
    from pypdf import PdfReader
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    con = open_db(args.db)
    out, inbox = Path(args.out), Path(args.inbox)
    if not inbox.is_dir():
        sys.exit(f"inbox folder not found: {inbox}")
    check_pdf_folder(con, out, args)
    rows = con.execute(f"SELECT doi, record_ids, title, filename, status FROM papers "
                       f"WHERE status IN ({','.join('?' * len(MANUAL_CANDIDATES))}) "
                       f"OR (status='done' AND source IN ({','.join('?' * len(XML_SOURCES))}))",
                       MANUAL_CANDIDATES + XML_SOURCES).fetchall()
    info = {doi: (ids, title or "", fn, st) for doi, ids, title, fn, st in rows}
    candidates = {doi: v[1] for doi, v in info.items()}
    words = {doi: _title_words(t) for doi, t in candidates.items()}
    files = sorted(p for p in inbox.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")
    others = [p.name for p in inbox.iterdir() if p.is_file() and p.suffix.lower() != ".pdf" and p.name != IMPORT_LOG]
    n_xml = sum(1 for v in info.values() if v[3] == "done")
    print(f"{len(files)} PDFs in {inbox}; {len(candidates)} papers without a PDF to match against "
          f"({n_xml} of them have only an XML)")
    plan, taken = [], {}
    for p in files:
        try:
            reader = PdfReader(str(p))
            raw = "\n".join((reader.pages[i].extract_text() or "") for i in range(min(VERIFY_PAGES, len(reader.pages))))
        except Exception as e:
            plan.append((p, None, "unreadable", f"{type(e).__name__}: {e}"[:150], None))
            continue
        doi, how = match_manual_pdf(raw, candidates, words)
        if not doi:
            plan.append((p, None, "no_match", how, None))
            continue
        ids, title, fn, st = info[doi]
        if doi in taken:
            plan.append((p, doi, "duplicate", f"same paper as {taken[doi].name}", None))
            continue
        r = verify_pdf(str(p), title, doi)
        if r["verdict"] in ("notice", "mismatch", "unreadable", "no_text"):
            plan.append((p, doi, r["verdict"], f"matched by {how}; {r['note']}", None))
            continue
        dst = out / f"{fn}.pdf"
        if dst.exists():
            plan.append((p, doi, "target_exists", f"matched by {how}; {dst.name} already exists", None))
            continue
        taken[doi] = p
        plan.append((p, doi, "import", f"matched by {how}; check: {r['verdict']}"
                     + (f" ({r['note']})" if r["note"] else ""), (dst, r)))
    counts = defaultdict(int)
    for _, _, result, _, _ in plan:
        counts[result] += 1
    print("result: " + (", ".join(f"{n} {k}" for k, n in sorted(counts.items(), key=lambda x: -x[1])) or "nothing to do"))
    for p, doi, result, note, _ in plan[:15]:
        print(f"  {result:<13} {p.name[:50]:<50} {first_id(info[doi][0]) if doi else '':<7} {note[:70]}")
    if others:
        print(f"left alone (not PDFs, e.g. unfinished downloads): {len(others)}, e.g. {others[0]}")
    if args.dry_run:
        print("dry run - nothing changed")
        return
    if not plan:
        return
    check = inbox / CHECK_DIR
    now, moved, log = time.time(), 0, []
    for p, doi, result, note, target in plan:
        rid = first_id(info[doi][0]) if doi else ""
        try:
            if result == "import":
                dst, r = target
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), str(dst))
                xml = out / f"{info[doi][2]}.xml"
                if info[doi][3] == "done" and xml.exists():   # the PDF replaces the XML full text; the XML is kept
                    kept = out / XML_KEPT_DIR / f"{info[doi][2]}.xml"
                    kept.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        os.replace(xml, kept)
                    except OSError:
                        shutil.move(str(dst), str(p))   # put the PDF back: file and database stay consistent
                        raise
                    note += f"; XML moved to {kept.relative_to(out)}"
                with con:   # one paper at a time: file and database stay consistent even if a later move fails
                    con.execute("UPDATE papers SET status='done', source=?, pdf_url=NULL, error=NULL, "
                                "attempts=attempts+1, updated=? WHERE doi=?", (MANUAL_SOURCE, now, doi))
                    con.execute("INSERT OR REPLACE INTO checks VALUES (?,?,?,?,?)",
                                (doi, r["verdict"], f"manual download: {r['note']}".rstrip(": "), r["pages"], now))
                moved += 1
                where = str(dst.relative_to(out))
            else:
                sub = check / result
                sub.mkdir(parents=True, exist_ok=True)
                dst = sub / (f"{rid} - {p.name}" if rid else p.name)
                n = 2
                while dst.exists():
                    dst = sub / f"{dst.stem} ({n}){dst.suffix}"
                    n += 1
                shutil.move(str(p), str(dst))
                where = str(dst.relative_to(inbox))
        except OSError as e:
            result, where, note = "error", "", f"{type(e).__name__}: {e}"[:150]
        log.append([time.strftime("%Y-%m-%d %H:%M"), p.name, result, rid, doi or "", where, note])
    new = not (inbox / IMPORT_LOG).exists()
    with open(inbox / IMPORT_LOG, "a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "file", "result", "rw_id", "doi", "moved_to", "note"])
        w.writerows(log)
    print(f"imported {moved} full texts (status 'done', source '{MANUAL_SOURCE}'); "
          f"{len(log) - moved} files moved to {check} for a look by hand; log: {inbox / IMPORT_LOG}")
    write_index(con, out)


def load_env(path: str | None) -> list[str]:
    """Read KEY=VALUE lines from a .env file into os.environ (existing variables win).
    Returns the names that were set - the values are never printed."""
    candidates = [Path(path)] if path else [Path.cwd() / ".env", Path(__file__).resolve().parent / ".env"]
    for p in candidates:
        if p.is_file():
            names = []
            for line in p.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = (x.strip() for x in line.removeprefix("export ").split("=", 1))
                value = value.strip('"').strip("'")
                if key and value and key not in os.environ:
                    os.environ[key] = value
                    names.append(key)
            print(f"loaded {len(names)} setting(s) from {p}: {', '.join(names) or '-'}", file=sys.stderr)
            return names
    if path:
        sys.exit(f"--env file not found: {path}")
    return []


def cmd_rename(args):
    """Switch every paper to the current naming scheme ('<ID block>/<RW ID> - <title>') and
    rename/move PDFs already downloaded. Never deletes anything; --dry-run only prints the plan.
    --folder-size changes the subfolders (0 = one folder) and is stored in the database, so later
    commands keep that layout."""
    con = open_db(args.db)
    out = Path(args.out)
    check_pdf_folder(con, out, args)
    wanted = getattr(args, "folder_size", None)
    size = folder_size(con, wanted)
    print(f"layout: {'all files in one folder' if not size else f'subfolders of {size:,} IDs'}")
    plan = [(doi, old, make_filename(ids, title, size), status)
            for doi, ids, title, old, status in
            con.execute("SELECT doi, record_ids, title, filename, status FROM papers")]
    changes = [p for p in plan if p[1] != p[2]]
    new_names = [p[2].lower() for p in plan]
    if len(set(new_names)) != len(new_names):
        sys.exit("new file names are not unique - aborting, nothing changed")
    # file names here include the extension: the PDF, any marked notice / first page, and an Elsevier XML
    files = [(doi, marked_name(old, v) + ext, marked_name(new, v) + ext) for doi, old, new, st in changes
             for v in [None] + list(MARK_LABELS) for ext in (".pdf", ".xml")
             if (out / f"{marked_name(old, v)}{ext}").exists()]
    print(f"{len(changes)} of {len(plan)} names change; {len(files)} files on disk to rename")
    for _, old, new in files[:10]:
        print(f"  {old[:64]}\n   -> {new[:74]}")
    clash = [new for _, _, new in files if (out / new).exists()]
    if clash:
        sys.exit(f"{len(clash)} target files already exist (e.g. {clash[0]}) - aborting, nothing changed")
    if args.dry_run:
        print("dry run - nothing changed")
        return
    done = []
    try:
        for _, old, new in files:
            (out / new).parent.mkdir(parents=True, exist_ok=True)
            os.rename(out / old, out / new)
            done.append((old, new))
    except OSError as e:  # undo, so files and database stay consistent
        for old, new in reversed(done):
            os.rename(out / new, out / old)
        sys.exit(f"rename failed ({e}) - undone, nothing changed")
    for _, old, _ in files:  # remove folders that the move left empty (never non-empty ones)
        parent = (out / old).parent
        if parent != out and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    with con:  # one transaction; temporary names avoid UNIQUE clashes while swapping
        con.executemany("UPDATE papers SET filename='~tmp~'||doi WHERE doi=?", [(d,) for d, *_ in changes])
        con.executemany("UPDATE papers SET filename=? WHERE doi=?", [(new, d) for d, _, new, _ in changes])
        if wanted is not None:
            store_folder_size(con, size)
    print(f"updated {len(changes)} names in the database, renamed {len(done)} files")
    write_index(con, out)


def cmd_report(args):
    con = open_db(args.db)
    print("status:")
    for s, n in con.execute("SELECT status, COUNT(*) FROM papers GROUP BY 1 ORDER BY 2 DESC"):
        print(f"  {s:<10} {n}")
    print("downloaded via:")
    for s, n in con.execute("SELECT source, COUNT(*) FROM papers WHERE status='done' GROUP BY 1 ORDER BY 2 DESC"):
        print(f"  {s or '-':<16} {n}")
    print("missing PDFs by DOI prefix (publisher), top 15:")
    q = """SELECT substr(doi,1,instr(doi,'/')-1) p, COUNT(*) FROM papers
           WHERE status!='done' GROUP BY p ORDER BY 2 DESC LIMIT 15"""
    for p, n in con.execute(q):
        print(f"  {p:<12} {n}")
    print("rows without a DOI:", con.execute("SELECT COUNT(*) FROM no_doi").fetchone()[0])
    if args.export:
        with open(args.export, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["doi", "record_ids", "title", "filename", "status", "source", "pdf_url", "error"])
            w.writerows((doi, ids, title, fn + file_ext(src), st, src, url, err) for doi, ids, title, fn, st, src, url, err
                        in con.execute("SELECT doi, record_ids, title, filename, status, source, pdf_url, error FROM papers"))
        print("exported to", args.export)


def make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default="papers.sqlite", help="state database (default: papers.sqlite)")
    p.add_argument("--env", help="file with API keys (default: .env in the current folder or next to the script)")
    p.add_argument("--skip-folder-check", action="store_true",
                   help="work even if most PDFs the database expects are missing from --out (e.g. a new, empty folder)")
    sub = p.add_subparsers(dest="cmd", required=True)

    i = sub.add_parser("import", help="load the Retraction Watch CSV into the state DB")
    i.add_argument("csv")
    i.add_argument("--doi-col"); i.add_argument("--title-col"); i.add_argument("--id-col")
    i.add_argument("--folder-size", type=int, help=f"IDs per subfolder (default {FOLDER_SIZE:,}; 0 = all files in "
                   "one folder); stored in the database")
    i.set_defaults(func=cmd_import)

    r = sub.add_parser("run", help="download PDFs (resumable)")
    r.add_argument("--email", required=True, help="your e-mail, sent to the APIs as contact")
    r.add_argument("--out", required=True, help="folder for the PDFs (e.g. an rclone-mounted cloud folder)")
    r.add_argument("--sources", default="unpaywall,openalex,elsevier,wiley",
                   help=f"comma list, order = priority. Available: {','.join(ALL_SOURCES)}")
    r.add_argument("--concurrency", type=int, default=16)
    r.add_argument("--limit", type=int, help="only process N random DOIs (for a test run)")
    r.add_argument("--prefix", help="only DOIs starting with this, e.g. 10.1155")
    r.add_argument("--retry-failed", action="store_true", help="retry all failed papers")
    r.add_argument("--retry-temporary", action="store_true",
                   help="retry only failures that may be temporary (timeouts, network errors, HTTP 5xx), "
                        "not papers on sites that blocked us")
    r.add_argument("--retry-no-access", "--retry-not-found", dest="retry_no_access", action="store_true",
                   help="try again for papers no source had a link for (status no_access; "
                        "--retry-not-found is the old name)")
    r.add_argument("--retry-incomplete", action="store_true",
                   help="try again for papers whose PDF is only a notice / first page (see mark-incomplete)")
    r.add_argument("--wiley-prefixes", default=WILEY_PREFIXES,
                   help=f"DOI prefixes sent to the Wiley TDM API (default: {WILEY_PREFIXES}; "
                        f"never: {', '.join(WILEY_SKIP)} Cochrane)")
    r.add_argument("--no-tandf-ip-check", dest="tandf_ip_check", action="store_false",
                   help=f"don't check that this computer has the T&F TDM address {TANDF_IP} (only for tests)")
    r.add_argument("--elsevier-as", choices=["pdf", "xml"], default="pdf",
                   help="pdf (default): keep the complete PDF if the Elsevier API sends it, else the full-text XML; "
                        "xml: full-text XML only (one request per paper instead of two)")
    r.add_argument("--progress-every", type=int, default=50)
    r.add_argument("-v", "--verbose", action="store_true")
    r.set_defaults(func=cmd_run)

    s = sub.add_parser("report", help="show progress / export status CSV")
    s.add_argument("--export", help="write per-paper status to this CSV")
    s.set_defaults(func=cmd_report)

    v = sub.add_parser("verify", help="check downloaded PDFs against their title and DOI (needs pypdf)")
    v.add_argument("--out", required=True, help="the PDF folder")
    v.add_argument("--out-dir", default="reports", help="folder for verify.csv (default: reports)")
    v.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    v.add_argument("--limit", type=int, help="only check the first N PDFs (for a test)")
    v.set_defaults(func=cmd_verify)

    x = sub.add_parser("index", help="write index.csv (all papers, sorted by RW ID) into the PDF folder")
    x.add_argument("--out", required=True, help="the PDF folder")
    x.set_defaults(func=cmd_index)

    m = sub.add_parser("summary", help="per-publisher summary + CSV of missing DOIs (for the library)")
    m.add_argument("--out-dir", default="reports", help="folder for the CSV files (default: reports)")
    m.add_argument("--email", default="", help="contact e-mail for the Crossref publisher-name lookup")
    m.add_argument("--no-names", action="store_true", help="skip looking up publisher names at Crossref")
    m.add_argument("--top", type=int, default=20)
    m.set_defaults(func=cmd_summary)

    k = sub.add_parser("mark-incomplete", help="keep notice / first-page-only PDFs as '<ID> [notice] - <title>.pdf' and "
                                               "mark their papers for a new try (never deletes)")
    k.add_argument("--out", required=True, help="the PDF folder")
    k.add_argument("--dry-run", action="store_true", help="only show what would change")
    k.set_defaults(func=cmd_mark_incomplete)

    d = sub.add_parser("mark-removed", help="Elsevier notices of WITHDRAWN / REMOVED articles: status 'article_not_found', "
                                            "file '<ID> [removed] - <title>.xml' (never deletes)")
    d.add_argument("--out", required=True, help="the PDF folder")
    d.add_argument("--dry-run", action="store_true", help="only show what would change")
    d.set_defaults(func=cmd_mark_removed)

    j = sub.add_parser("import-manual", help="file PDFs downloaded by hand (one inbox folder, any file name) into the "
                                             "collection, matched by DOI or title (needs pypdf; never deletes)")
    j.add_argument("--inbox", required=True, help="folder with the downloaded PDFs")
    j.add_argument("--out", required=True, help="the PDF folder (collection)")
    j.add_argument("--dry-run", action="store_true", help="only show what would happen")
    j.set_defaults(func=cmd_import_manual)

    n = sub.add_parser("rename", help="rename/move existing PDFs to the current naming scheme (never deletes)")
    n.add_argument("--out", required=True, help="the PDF folder")
    n.add_argument("--dry-run", action="store_true", help="only show what would change")
    n.add_argument("--folder-size", type=int, help=f"IDs per subfolder (default: the size stored in the database, "
                   f"else {FOLDER_SIZE:,}; 0 = all files in one folder); stored in the database")
    n.set_defaults(func=cmd_rename)

    return p


def main():
    args = make_parser().parse_args()
    load_env(args.env)   # API keys from .env - never hard-coded, never committed
    args.func(args)


if __name__ == "__main__":
    main()
