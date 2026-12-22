"""Offline tests for fetch_pdfs.py - no internet needed, nothing outside a temp folder is touched.

Run:  python tests/test_fetch_pdfs.py        (or: python -m pytest tests)

A small local HTTP server plays Unpaywall and some publisher sites:
  - a site behind a Cloudflare challenge (reached through a redirect from another host),
  - a site that answers "503, Retry-After: 3600",
  - an index API that answers "429, Retry-After: 3600" (quota),
  - a site that serves real PDFs.
"""
import asyncio
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import types
from collections import Counter
from pathlib import Path
from urllib.parse import unquote

# ---------------------------------------------------------------- local server (start before import)
HITS = Counter()
LEAKED = []
API_QUOTA_AFTER = {"n": 10**9}   # the fake Unpaywall answers 429 + Retry-After after this many lookups
LOOKUPS = {"n": 0}
ELS_SERVED = {"n": 0, "max": 10**9}   # the fake Elsevier refuses everything (403) after this many full texts
PDF_BYTES = b"%PDF-1.4\n" + b"x" * 5000
_ELS = b'<?xml version="1.0"?><full-text-retrieval-response><coredata>' + b"x" * 2000 + b"</coredata>%s"
ELS_FULL_TEXT = _ELS % (b"<originalText><ce:sections><ce:para>Body " + b"word " * 500 +
                        b"</ce:para></ce:sections></originalText></full-text-retrieval-response>")
ELS_PAGES = ELS_FULL_TEXT.replace(b"<coredata>", b"<coredata><prism:startingPage>10</prism:startingPage>"
                                                  b"<prism:endingPage>12</prism:endingPage>")
ELS_PDF_REQUESTS = []                 # paths the fake Elsevier was asked for as a PDF
TANDF_HITS = Counter()                # DOI -> how often the fake T&F site was asked for it
ELS_ABSTRACT_ONLY = _ELS % b"</full-text-retrieval-response>"
ELS_NOTICE = _ELS % (b"<originalText><ce:sections><ce:para>This article has been retracted: please see Elsevier Policy "
                     b"on Article Withdrawal. The editor no longer has confidence in the data.</ce:para></ce:sections>"
                     b"</originalText></full-text-retrieval-response>")
ELS_REMOVED = _ELS % (b"<originalText><xocs:doc><xocs:rawtext>REMOVED: A title Some Author, Some University. This article "
                      b"has been removed at the request of the editor.</xocs:rawtext></xocs:doc></originalText></full-text-retrieval-response>")
ELS_SHORT = _ELS % (b"<originalText><xocs:doc><xocs:rawtext>Journal Pre-proof A title Some Author PII: S0000 DOI: 10.1016/x "
                    b"To appear in: A Journal</xocs:rawtext></xocs:doc></originalText></full-text-retrieval-response>")


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body=b"", headers=()):
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        host = self.headers["Host"].split(":")[0]
        path = self.path.split("?")[0]
        kind = path.split("/")[1]
        HITS[(host, kind)] += 1
        if "X-ELS-APIKey" in self.headers and host != "localhost":
            LEAKED.append(path)
        if kind == "upw":                       # fake Unpaywall: DOI 10.9999/<kind>-<n>
            LOOKUPS["n"] += 1
            if LOOKUPS["n"] > API_QUOTA_AFTER["n"]:
                return self.send(429, b"quota", [("Retry-After", "3600")])
            doi = unquote(path[len("/upw/"):])                 # e.g. "10.9999/good-3"
            kind_, n = doi.split("/", 1)[1].split("-")
            url = {"cf": f"http://localhost:{PORT}/redir/cf",   # localhost -> 127.0.0.1 (Cloudflare)
                   "slow": f"http://127.0.0.1:{PORT}/slow/x",
                   "good": f"http://localhost:{PORT}/good/{n}"}[kind_]
            body = json.dumps({"best_oa_location": {"url_for_pdf": url}, "oa_locations": []}).encode()
            return self.send(200, body, [("Content-Type", "application/json")])
        if kind == "redir":
            return self.send(302, headers=[("Location", f"http://127.0.0.1:{PORT}/cf/x")])
        if kind == "cf":
            return self.send(403, b"<html>Just a moment...</html>", [("cf-mitigated", "challenge")])
        if kind == "slow":
            return self.send(503, b"busy", [("Retry-After", "3600")])
        if kind == "good":
            return self.send(200, PDF_BYTES, [("Content-Type", "application/pdf")])
        if kind == "els":                       # fake Elsevier Article Retrieval API (full text as XML)
            key = self.headers.get("X-ELS-APIKey")
            if key == "good" and ("noacc" in path or ELS_SERVED["n"] >= ELS_SERVED["max"]):
                return self.send(403, b"<service-error>AUTHENTICATION_ERROR</service-error>")   # no licence
            if key == "good" and "application/pdf" in self.headers.get("Accept", ""):
                ELS_PDF_REQUESTS.append(path)   # like the real API: complete PDF, or ('fp' in the DOI) the first page only
                pages = 1 if "fp" in path else 3
                body = _pdf([[f"Page {n}"] + ["Lorem ipsum dolor sit amet, consectetur adipiscing elit."] * 20
                             for n in range(pages)])
                return self.send(200, body, [("Content-Type", "application/pdf")])
            if key == "good":
                ELS_SERVED["n"] += 1
                if "pg" in path:                # XML with a page range of 3 pages
                    return self.send(200, ELS_PAGES, [("Content-Type", "text/xml")])
                body = (ELS_ABSTRACT_ONLY if "abs" in path else ELS_NOTICE if "ntc" in path
                        else ELS_SHORT if "shrt" in path else ELS_FULL_TEXT)
                return self.send(200, body, [("Content-Type", "text/xml")])
            if key == "quota":
                return self.send(429, b"quota exceeded")
            return self.send(401, b"invalid api key")
        if kind == "tandf":                     # fake tandfonline.com: /tandf/doi/pdf/<DOI>?download=true
            doi = unquote(path[len("/tandf/doi/pdf/"):])
            TANDF_HITS[doi] += 1
            if "nosub" in doi:                  # not subscribed: a web page with the access options
                return self.send(200, b"<html><body>Access options ...</body></html>", [("Content-Type", "text/html")])
            if "forb" in doi:
                return self.send(403, b"forbidden")
            if "busy" in doi:
                return self.send(503, b"busy", [("Retry-After", "1")])
            if "cf" in doi:
                return self.send(403, b"<html>Just a moment...</html>", [("cf-mitigated", "challenge")])
            return self.send(200, PDF_BYTES, [("Content-Type", "application/pdf")])
        if kind == "wiley":                     # fake Wiley TDM API
            if "%25" in self.path:              # a '%' escaped twice: no such article
                return self.send(404)
            if "14651858" in path or "nolic" in path:   # Cochrane reviews / articles without a licence
                return self.send(403, b"not entitled")
            if "redir" in path and self.headers.get("Wiley-TDM-Client-Token") == "good":
                return self.send(302, headers=[("Location", f"http://127.0.0.1:{PORT}/good/w")])   # like the real API
            if self.headers.get("Wiley-TDM-Client-Token") == "good":
                return self.send(200, PDF_BYTES, [("Content-Type", "application/pdf")])
            return self.send(403, b"not entitled")
        self.send(404)


SERVER = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
PORT = SERVER.server_address[1]
threading.Thread(target=SERVER.serve_forever, daemon=True).start()
os.environ["UNPAYWALL_BASE"] = f"http://localhost:{PORT}/upw"
os.environ["ELSEVIER_BASE"] = f"http://localhost:{PORT}/els"
os.environ["WILEY_BASE"] = f"http://localhost:{PORT}/wiley"
for _k in ("ELSEVIER_API_KEY", "ELSEVIER_INSTTOKEN", "WILEY_TDM_TOKEN"):   # never use real keys in tests
    os.environ.pop(_k, None)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fetch_pdfs as F  # noqa: E402

F.HOST_RPS.update({"localhost": 100, "127.0.0.1": 100})   # fast tests; the logic is unchanged
TMP = Path(tempfile.mkdtemp(prefix="fetch_pdfs_test_"))


def make_db(name, dois):
    con = F.open_db(str(TMP / f"{name}.sqlite"))
    for i, doi in enumerate(dois, 1):
        con.execute("INSERT INTO papers(doi, record_ids, title, filename) VALUES (?,?,?,?)",
                    (doi, str(i), f"Title {i}", F.make_filename(str(i), f"Title {i}")))
    con.commit()
    return con


def run_fetcher(con, name, concurrency=4, **overrides):
    opts = dict(out=str(TMP / name), sources="unpaywall", email="test@example.org", verbose=False,
                retry_failed=False, retry_temporary=False, retry_no_access=False, retry_incomplete=False,
                wiley_prefixes=F.WILEY_PREFIXES, prefix=None, limit=None, concurrency=concurrency,
                progress_every=1000)
    opts.update(overrides)
    args = types.SimpleNamespace(**opts)
    fetcher = F.Fetcher(args, con)
    t = time.time()
    asyncio.run(fetcher.run())
    return fetcher, time.time() - t


# ---------------------------------------------------------------- tests
def test_naming():
    assert F.subfolder("001454") == "001001-002000"
    assert F.subfolder("000001") == "000001-001000" and F.subfolder("001000") == "000001-001000"
    name = F.make_filename("34298;1454", "Effects of X: a study / " + "very long title " * 20)
    folder, file = name.split("/")
    assert folder == "001001-002000" and file.startswith("001454 - Effects of X a study")
    assert len(file) - len("001454 - ") <= F.MAX_TITLE_CHARS
    assert not any(c in file for c in ':/?*"<>|')


def test_classify():
    assert F.classify("no_access", None) == F.REASONS[0]
    assert F.classify("failed", "unpaywall: HTTP 403 (Cloudflare bot challenge) <u>") == F.REASONS[1]
    assert F.classify("failed", "unpaywall: ConnectTimeout:  <u>") in F.TEMPORARY_REASONS
    assert F.classify("failed", "unpaywall: HTTP 503 <u>") in F.TEMPORARY_REASONS
    assert F.classify("failed", "unpaywall: HTTP 404 <u>") not in F.TEMPORARY_REASONS


def test_old_status_not_found_becomes_no_access():
    """A database from before Nov 2026 says 'not_found': opening it renames that to 'no_access'; the old flag works."""
    con = make_db("old_status", ["10.9999/good-1", "10.9999/good-2"])
    con.execute("UPDATE papers SET status='not_found'")
    con.commit()
    con.close()
    con = F.open_db(str(TMP / "old_status.sqlite"))
    assert dict(con.execute("SELECT status, COUNT(*) FROM papers GROUP BY 1")) == {"no_access": 2}
    for flag in ("--retry-no-access", "--retry-not-found"):                # the old name still works
        assert F.make_parser().parse_args(["run", "--email", "x", "--out", "y", flag]).retry_no_access
    run_fetcher(con, "old_status", retry_no_access=True)            # selected again and downloaded
    assert dict(con.execute("SELECT status, COUNT(*) FROM papers GROUP BY 1")) == {"done": 2}


def test_blocked_host_subfolders_and_no_key_leak():
    HITS.clear()
    dois = [f"10.9999/cf-{n}" for n in range(12)] + [f"10.9999/good-{n}" for n in range(4)]
    con = make_db("blocking", dois)
    fetcher, secs = run_fetcher(con, "blocking", concurrency=1)
    assert HITS[("127.0.0.1", "cf")] == F.BLOCK_AFTER, HITS            # exactly 8 requests, then skipped
    st = Counter(s for (s,) in con.execute("SELECT status FROM papers"))
    assert st == {"failed": 12, "done": 4}, st
    for (fn,) in con.execute("SELECT filename FROM papers WHERE status='done'"):
        assert (TMP / "blocking" / f"{fn}.pdf").exists()                 # saved inside its ID-block folder
        assert "/" in fn
    # an API key must not follow a redirect to another host
    async def leak():
        import httpx
        async with httpx.AsyncClient() as c:
            await F.Fetcher(fetcher.a, con).request(
                c, f"http://localhost:{PORT}/redir/x", headers={"X-ELS-APIKey": "SECRET"})
    asyncio.run(leak())
    assert LEAKED == [], LEAKED


def test_long_retry_after_on_a_site_skips_that_site():
    HITS.clear()
    con = make_db("slow", [f"10.9999/slow-{n}" for n in range(6)] + [f"10.9999/good-{n}" for n in range(3)])
    # realistic spacing for the site (real default: 1 request / 2 s), so the "wait 3600 s" answer
    # arrives before the next request is due; at 100 req/s two parallel requests could race
    F.HOST_RPS["127.0.0.1"] = 4
    try:
        fetcher, secs = run_fetcher(con, "slow")
    finally:
        F.HOST_RPS["127.0.0.1"] = 100
    assert secs < 30, f"run took {secs:.0f} s - it waited for Retry-After"
    assert HITS[("127.0.0.1", "slow")] == 1, HITS                       # asked once, then left alone
    assert not fetcher.stop_reason
    st = Counter(s for (s,) in con.execute("SELECT status FROM papers"))
    assert st == {"failed": 6, "done": 3}, st


def test_long_retry_after_on_an_api_stops_the_run():
    HITS.clear()
    LOOKUPS["n"], API_QUOTA_AFTER["n"] = 0, 3
    try:
        con = make_db("quota", [f"10.9999/good-{n}" for n in range(20)])
        fetcher, secs = run_fetcher(con, "quota", concurrency=1)
    finally:
        API_QUOTA_AFTER["n"] = 10**9
    assert secs < 30, f"run took {secs:.0f} s"
    assert "asked to wait 3600" in fetcher.stop_reason
    st = Counter(s for (s,) in con.execute("SELECT status FROM papers"))
    assert st == {"done": 3, "pending": 17}, st                          # rest untouched, not 'failed'


class env:
    """Temporarily set environment variables (API keys) for one test."""
    def __init__(self, **kv):
        self.kv = kv
    def __enter__(self):
        self.old = {k: os.environ.get(k) for k in self.kv}
        os.environ.update(self.kv)
    def __exit__(self, *exc):
        for k, v in self.old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def test_load_env_file():
    p = TMP / "test.env"
    p.write_text('# comment\nexport ELSEVIER_API_KEY="abc123"\nWILEY_TDM_TOKEN = \'tok\'\nEMPTY=\nPRESET=from_file\n',
                 encoding="utf-8")
    with env(PRESET="from_shell"):
        try:
            names = F.load_env(str(p))
            assert set(names) == {"ELSEVIER_API_KEY", "WILEY_TDM_TOKEN"}, names
            assert os.environ["ELSEVIER_API_KEY"] == "abc123" and os.environ["WILEY_TDM_TOKEN"] == "tok"
            assert os.environ["PRESET"] == "from_shell"                  # existing variables win
        finally:
            os.environ.pop("ELSEVIER_API_KEY", None)
            os.environ.pop("WILEY_TDM_TOKEN", None)


def test_wiley_prefixes_and_elsevier_xml():
    HITS.clear()
    sici = "10.1002/(sici)1-2(1996)3:4%3c5::aid-x6%3e7.0.co;2-l"            # stored with '<' '>' escaped
    dois = ["10.1016/els-1", "10.1016/abs-2", "10.1155/hin-1", "10.1002/wil-1", "10.1002/14651858.cd000001", sici]
    with env(ELSEVIER_API_KEY="good", WILEY_TDM_TOKEN="good"):
        con = make_db("tdm_default", dois)
        run_fetcher(con, "tdm_default", sources="elsevier,wiley")
        st = dict(con.execute("SELECT doi, status FROM papers"))
        assert st == {"10.1016/els-1": "done", "10.1016/abs-2": "failed", "10.1155/hin-1": "done",
                      "10.1002/wil-1": "done", "10.1002/14651858.cd000001": "pending", sici: "done"}, st
        assert HITS[("localhost", "wiley")] == 3, HITS                    # Cochrane is never sent to Wiley
        fn1, src1 = con.execute("SELECT filename, source FROM papers WHERE doi='10.1016/els-1'").fetchone()
        assert src1 == "elsevier" and (TMP / "tdm_default" / f"{fn1}.xml").exists()      # Elsevier: XML, no PDF
        assert not (TMP / "tdm_default" / f"{fn1}.pdf").exists()
        err = con.execute("SELECT error FROM papers WHERE doi='10.1016/abs-2'").fetchone()[0]
        assert "only the abstract" in err, err
        fn2 = con.execute("SELECT filename FROM papers WHERE doi='10.1016/abs-2'").fetchone()[0]
        assert not list((TMP / "tdm_default").rglob(f"{fn2.split('/')[1]}*")), "abstract-only XML was kept"
        F.write_index(con, TMP / "tdm_default")
        assert "000001 - Title 1.xml" in (TMP / "tdm_default" / "index.csv").read_text(encoding="utf-8-sig")
        con = make_db("tdm_no_hindawi", dois[:4])                          # Hindawi can be switched off
        run_fetcher(con, "tdm_no_hindawi", sources="elsevier,wiley", wiley_prefixes="10.1002,10.1111")
        st = dict(con.execute("SELECT doi, status FROM papers"))
        assert st["10.1155/hin-1"] == "pending", st


def test_elsevier_complete_pdf_replaces_xml():
    """--elsevier-as pdf: the PDF is kept instead of the XML only if it is complete (page range from the XML,
    or more than one page without a range); a first-page-only PDF is not kept; a notice gets no PDF request."""
    import importlib.util
    if importlib.util.find_spec("pypdf") is None:
        print("  (skipped: pypdf not installed)")
        return
    assert F.xml_page_count(ELS_PAGES) == 3 and F.xml_page_count(ELS_FULL_TEXT) is None
    assert F.xml_page_count(b"<prism:startingPage>e12</prism:startingPage><prism:endingPage>e19<") is None
    dois = ["10.1016/pg-1", "10.1016/pgfp-2", "10.1016/els-3", "10.1016/fp-4", "10.1016/ntc-5"]
    expected = {"10.1016/pg-1": ("done", "elsevier_pdf", ".pdf"),       # 3 pages of 3
                "10.1016/pgfp-2": ("done", "elsevier", ".xml"),         # 1 page of 3: first page only
                "10.1016/els-3": ("done", "elsevier_pdf", ".pdf"),      # no range, 3 pages
                "10.1016/fp-4": ("done", "elsevier", ".xml"),           # no range, 1 page
                "10.1016/ntc-5": ("incomplete", "elsevier", None)}      # notice: no PDF asked for
    with env(ELSEVIER_API_KEY="good"):
        ELS_PDF_REQUESTS.clear()
        con = make_db("els_pdf", dois)
        fetcher, _ = run_fetcher(con, "els_pdf", sources="elsevier", elsevier_as="pdf")
        assert fetcher.stats["elsevier_pdf_first_page_only"] == 2 and not fetcher.stats["elsevier_pdf_error"], fetcher.stats
        out = TMP / "els_pdf"
        for doi, (status, source, ext) in expected.items():
            st, src, fn, url = con.execute("SELECT status, source, filename, pdf_url FROM papers WHERE doi=?",
                                           (doi,)).fetchone()
            assert (st, src) == (status, source), (doi, st, src)
            if ext:
                other = ".xml" if ext == ".pdf" else ".pdf"
                assert (out / f"{fn}{ext}").exists() and not (out / f"{fn}{other}").exists(), doi
                assert ("view=FULL" in url) == (ext == ".xml"), (doi, url)
        assert sorted(p.split("/")[-1] for p in ELS_PDF_REQUESTS) == ["els-3", "fp-4", "pg-1", "pgfp-2"], ELS_PDF_REQUESTS
        assert not list(out.rglob("*.part")), "unfinished download left behind"
        F.write_index(con, out)
        index = (out / "index.csv").read_text(encoding="utf-8-sig")
        assert "000001 - Title 1.pdf" in index and "000002 - Title 2.xml" in index, index
        # a second run: the files are on disk, nothing is asked again
        ELS_PDF_REQUESTS.clear()
        run_fetcher(con, "els_pdf", sources="elsevier", elsevier_as="pdf", retry_failed=True)
        assert not ELS_PDF_REQUESTS
        # --elsevier-as xml (and the default in code without the option): XML only, no PDF requests
        con = make_db("els_xml_only", dois[:3])
        run_fetcher(con, "els_xml_only", sources="elsevier", elsevier_as="xml")
        assert not ELS_PDF_REQUESTS
        assert {s for (s,) in con.execute("SELECT source FROM papers")} == {"elsevier"}


def test_tdm_api_not_skipped_for_articles_without_licence():
    HITS.clear()
    dois = ["10.1016/a-good-1"] + [f"10.1016/b-noacc-{n:02}" for n in range(12)] + ["10.1016/c-good-2"]
    with env(ELSEVIER_API_KEY="good"):
        # 12 articles without a licence in a row, but access as such works: Elsevier is not skipped
        con = make_db("els_noacc", dois)
        run_fetcher(con, "els_noacc", sources="elsevier", concurrency=1)
        st = Counter(s for (s,) in con.execute("SELECT status FROM papers"))
        assert st == {"done": 2, "failed": 12}, st
        errs = {e for (e,) in con.execute("SELECT error FROM papers WHERE status='failed'")}
        assert all("HTTP 403" in e and "skipped" not in e for e in errs), errs
        assert HITS[("localhost", "els")] == 1 + 12 + 1 + 1, HITS       # one extra request: the access check
        # access is gone after the first paper (e.g. VPN off): the check fails and Elsevier is skipped
        HITS.clear()
        ELS_SERVED.update(n=0, max=1)
        try:
            con = make_db("els_gone", dois)
            run_fetcher(con, "els_gone", sources="elsevier", concurrency=1)
        finally:
            ELS_SERVED["max"] = 10**9
        st = Counter(s for (s,) in con.execute("SELECT status FROM papers"))
        assert st == {"done": 1, "failed": 13}, st
        assert HITS[("localhost", "els")] == 1 + F.BLOCK_AFTER + 1, HITS
        err = con.execute("SELECT error FROM papers WHERE doi='10.1016/a-good-1'").fetchone()[0]   # last (DOI order is descending)
        assert "skipped" in err, err



def test_restart_starting_with_refusals_checks_access_with_an_earlier_paper():
    # a restarted run retries the old 403 failures first: nothing has worked yet in this run when 8 are refused
    dois = ["10.1002/a-good-1"] + [f"10.1002/z-nolic-{n:02}" for n in range(10)]
    for token, expected in (("good", {"done": 1, "failed": 10}), ("bad", {"failed": 11})):
        HITS.clear()
        con = make_db(f"wiley_restart_{token}", dois + ["10.1002/earlier-0"])
        con.execute("UPDATE papers SET status='done', source='wiley', pdf_url=? WHERE doi='10.1002/earlier-0'",
                    (f"{F.WILEY}/onlinelibrary/tdm/v1/articles/10.1002%2Fearlier-0",))   # from an earlier run
        con.commit()
        with env(WILEY_TDM_TOKEN=token):
            run_fetcher(con, f"wiley_restart_{token}", sources="wiley", concurrency=1)
        st = Counter(s for (s,) in con.execute("SELECT status FROM papers WHERE doi != '10.1002/earlier-0'"))
        assert st == expected, (token, st)      # good token: access works, Wiley is not skipped
        err = con.execute("SELECT error FROM papers WHERE doi='10.1002/a-good-1'").fetchone()[0] or ""
        assert ("skipped" in err) == (token == "bad"), err   # bad token (e.g. VPN off): skipped as before

def test_elsevier_notice_xml_is_kept_as_notice():
    out = TMP / "els_notice"
    con = make_db("els_notice", ["10.1016/ntc-1", "10.1016/ntc-2", "10.1016/els-3"])
    fn2 = con.execute("SELECT filename FROM papers WHERE doi='10.1016/ntc-2'").fetchone()[0]
    (out / fn2).parent.mkdir(parents=True, exist_ok=True)                 # paper 2 already has a notice PDF
    (out / f"{F.marked_name(fn2, 'notice')}.pdf").write_bytes(PDF_BYTES)
    con.execute("UPDATE papers SET status='incomplete', source='unpaywall' WHERE doi='10.1016/ntc-2'")
    con.execute("INSERT INTO checks VALUES ('10.1016/ntc-2','notice','',1,0)")
    con.commit()
    with env(ELSEVIER_API_KEY="good"):
        run_fetcher(con, "els_notice", sources="elsevier", retry_incomplete=True)
    st = dict(con.execute("SELECT doi, status FROM papers"))
    assert st == {"10.1016/ntc-1": "incomplete", "10.1016/ntc-2": "incomplete", "10.1016/els-3": "done"}, st
    fn1 = con.execute("SELECT filename FROM papers WHERE doi='10.1016/ntc-1'").fetchone()[0]
    assert (out / f"{F.marked_name(fn1, 'notice')}.xml").exists() and not (out / f"{fn1}.xml").exists()
    assert con.execute("SELECT verdict FROM checks WHERE doi='10.1016/ntc-1'").fetchone()[0] == "notice"
    # paper 2 keeps its notice PDF and its source; the second notice (XML) is not kept
    assert con.execute("SELECT source FROM papers WHERE doi='10.1016/ntc-2'").fetchone()[0] == "unpaywall"
    assert not list(out.rglob("000002*.xml")) and (out / f"{F.marked_name(fn2, 'notice')}.pdf").exists()
    F.write_index(con, out)
    index = (out / "index.csv").read_text(encoding="utf-8-sig")
    assert "000001 [notice] - Title 1.xml" in index and "000002 [notice] - Title 2.pdf" in index
    assert F.xml_verdict(ELS_FULL_TEXT)[0] == "ok"
    assert F.xml_verdict(ELS_NOTICE)[0] == "notice" and F.xml_verdict(ELS_REMOVED)[0] == "notice"
    assert F.xml_verdict(ELS_SHORT)[0] == "short_text"
    squashed = ELS_SHORT.replace(b"To appear in: A Journal", b"Thewholearticlewithoutspaces" * 100)   # few words, much text
    assert F.xml_verdict(squashed)[0] == "ok"


def test_short_xml_is_kept_as_short_and_old_xml_can_be_verified():
    out = TMP / "short_xml"
    with env(ELSEVIER_API_KEY="good"):
        con = make_db("short_xml", ["10.1016/shrt-1", "10.1016/els-2"])
        run_fetcher(con, "short_xml", sources="elsevier")
    st = dict(con.execute("SELECT doi, status FROM papers"))
    assert st == {"10.1016/shrt-1": "incomplete", "10.1016/els-2": "done"}, st
    fn1 = con.execute("SELECT filename FROM papers WHERE doi='10.1016/shrt-1'").fetchone()[0]
    assert F.marked_name(fn1, "short_text").endswith("000001 [short] - Title 1")
    assert (out / f"{F.marked_name(fn1, 'short_text')}.xml").exists() and not (out / f"{fn1}.xml").exists()
    assert con.execute("SELECT verdict FROM checks WHERE doi='10.1016/shrt-1'").fetchone()[0] == "short_text"
    # an XML saved by an older version: 'verify' finds it, 'mark-incomplete' keeps it as '[short]'
    fn2 = con.execute("SELECT filename FROM papers WHERE doi='10.1016/els-2'").fetchone()[0]
    (out / f"{fn2}.xml").write_bytes(ELS_SHORT)
    assert [d for d, *_ in F.xml_to_verify(con)] == ["10.1016/els-2"]
    r = F.verify_xml(out / f"{fn2}.xml")
    assert r["verdict"] == "short_text" and "words" in r["note"], r
    con.execute("INSERT INTO checks VALUES ('10.1016/els-2', 'short_text', ?, 0, 0)", (r["note"],))
    con.commit()
    args = types.SimpleNamespace(db=str(TMP / "short_xml.sqlite"), out=str(out), dry_run=False, skip_folder_check=True)
    F.cmd_mark_incomplete(args)
    assert con.execute("SELECT status FROM papers WHERE doi='10.1016/els-2'").fetchone()[0] == "incomplete"
    assert (out / f"{F.marked_name(fn2, 'short_text')}.xml").exists() and not (out / f"{fn2}.xml").exists()


def test_wiley_redirects_count_as_success_for_the_api():
    # the real Wiley API answers every PDF with a redirect to another host; single 403s (articles without a
    # licence) in between must not add up to "8 in a row", and a run of them is checked with a paper that worked
    HITS.clear()
    alternating = [f"10.1002/x{n:02}a-nolic" for n in range(10)] + [f"10.1002/x{n:02}b-redir" for n in range(10)]
    run_of_refusals = ["10.1002/y-redir-1"] + [f"10.1002/w-nolic-{n:02}" for n in range(10)] + ["10.1002/a-redir-2"]
    with env(WILEY_TDM_TOKEN="good"):
        for name, dois in (("wiley_alt", alternating), ("wiley_run", run_of_refusals)):
            con = make_db(name, dois)
            run_fetcher(con, name, sources="wiley", concurrency=1)
            st = Counter(s for (s,) in con.execute("SELECT status FROM papers"))
            assert st == {"failed": 10, "done": len(dois) - 10}, (name, st)
            errs = [e for (e,) in con.execute("SELECT error FROM papers WHERE status='failed'")]
            assert all("HTTP 403" in e and "skipped" not in e for e in errs), (name, errs)


def test_verify_skips_manual_decisions_and_xml():
    con = make_db("verify_select", ["10.9999/a-1", "10.9999/b-2", "10.1016/c-3", "10.9999/d-4"])
    con.execute("UPDATE papers SET status='done', source='unpaywall'")
    con.execute("UPDATE papers SET source='elsevier' WHERE doi='10.1016/c-3'")
    con.execute("INSERT INTO checks VALUES ('10.9999/b-2','ok','manual check 29 Oct 2026: correct paper',5,0)")
    con.execute("INSERT INTO checks VALUES ('10.9999/d-4','mismatch','',5,0)")    # automatic result: checked again
    con.commit()
    assert sorted(d for d, *_ in F.papers_to_verify(con)) == ["10.9999/a-1", "10.9999/d-4"]


def test_papers_no_source_can_handle_are_untouched():
    con = make_db("untouched", ["10.1016/els-1", "10.1002/wil-1", "10.9999/x-1"])
    con.execute("UPDATE papers SET status='failed', error='unpaywall: HTTP 403 (Cloudflare bot challenge) <u>'")
    con.commit()
    with env(WILEY_TDM_TOKEN="good"):                                   # no Elsevier key
        run_fetcher(con, "untouched", sources="elsevier,wiley", retry_failed=True)
    rows = {d: (s, e) for d, s, e in con.execute("SELECT doi, status, error FROM papers")}
    assert rows["10.1002/wil-1"][0] == "done", rows
    for doi in ("10.1016/els-1", "10.9999/x-1"):                         # kept exactly as they were
        assert rows[doi] == ("failed", "unpaywall: HTTP 403 (Cloudflare bot challenge) <u>"), rows[doi]


def test_rejected_key_or_quota_stops_the_run():
    for key, expected in (("bad", "API key was rejected"), ("quota", "rate limit or quota")):
        with env(ELSEVIER_API_KEY=key):
            con = make_db(f"els_{key}", [f"10.1016/els-{n}" for n in range(10)])
            fetcher, secs = run_fetcher(con, f"els_{key}", concurrency=1, sources="elsevier")
        assert expected in fetcher.stop_reason, fetcher.stop_reason
        st = Counter(s for (s,) in con.execute("SELECT status FROM papers"))
        assert st == {"pending": 10}, st                                   # nothing marked as failed


def test_mark_incomplete_and_retry():
    out = TMP / "incomplete"
    con = make_db("incomplete", ["10.1016/els-1", "10.9999/x-2", "10.9999/x-3"])
    verdicts = {"10.1016/els-1": "notice", "10.9999/x-2": "short", "10.9999/x-3": "ok"}
    for doi, fn in con.execute("SELECT doi, filename FROM papers").fetchall():
        (out / fn).parent.mkdir(parents=True, exist_ok=True)
        (out / f"{fn}.pdf").write_bytes(PDF_BYTES)
        con.execute("UPDATE papers SET status='done', source='unpaywall' WHERE doi=?", (doi,))
        con.execute("INSERT INTO checks VALUES (?,?,?,?,?)", (doi, verdicts[doi], "", 1, 0))
    con.commit()
    args = types.SimpleNamespace(db=str(TMP / "incomplete.sqlite"), out=str(out), dry_run=True)
    F.cmd_mark_incomplete(args)                                            # dry run: nothing changes
    assert Counter(s for (s,) in con.execute("SELECT status FROM papers")) == {"done": 3}
    args.dry_run = False
    F.cmd_mark_incomplete(args)
    st = dict(con.execute("SELECT doi, status FROM papers"))
    assert st == {"10.1016/els-1": "incomplete", "10.9999/x-2": "incomplete", "10.9999/x-3": "done"}, st
    fn1 = con.execute("SELECT filename FROM papers WHERE doi='10.1016/els-1'").fetchone()[0]
    marked1 = F.marked_name(fn1, "notice")
    assert marked1.endswith("000001 [notice] - Title 1"), marked1          # status right after the ID
    assert (out / f"{marked1}.pdf").exists() and not (out / f"{fn1}.pdf").exists()
    index = (out / "index.csv").read_text(encoding="utf-8-sig")
    assert "000001 [notice] - Title 1.pdf" in index and "000002 [first page] - Title 2.pdf" in index
    # a later Phase B run fetches the real article for the Elsevier paper; the other stays 'incomplete'
    with env(ELSEVIER_API_KEY="good"):
        run_fetcher(con, "incomplete", sources="elsevier", retry_incomplete=True)
    st = dict(con.execute("SELECT doi, status FROM papers"))
    assert st == {"10.1016/els-1": "done", "10.9999/x-2": "incomplete", "10.9999/x-3": "done"}, st
    assert (out / f"{fn1}.xml").exists() and (out / f"{marked1}.pdf").exists()   # notice is kept
    assert con.execute("SELECT source FROM papers WHERE doi='10.9999/x-2'").fetchone()[0] == "unpaywall"
    assert con.execute("SELECT COUNT(*) FROM checks WHERE doi='10.1016/els-1'").fetchone()[0] == 0  # re-check



def test_mark_removed():
    """Elsevier notices of WITHDRAWN / REMOVED articles -> 'article_not_found', file '[removed]'; RETRACTED is kept."""
    out = TMP / "removed"
    con = make_db("removed", ["10.1016/wd-1", "10.1016/rm-2", "10.1016/rt-3", "10.1016/els-4", "10.9999/x-5"])
    cases = {"10.1016/wd-1": ("notice", "WITHDRAWN: Title 1"), "10.1016/rm-2": ("short_text", "Removed: Title 2"),
             "10.1016/rt-3": ("notice", "RETRACTED: Title 3")}
    for doi, fn in con.execute("SELECT doi, filename FROM papers").fetchall():
        (out / fn).parent.mkdir(parents=True, exist_ok=True)
        if doi in cases:
            v, title = cases[doi]
            body = ELS_NOTICE.replace(b"<coredata>", f"<coredata><dc:title>\n  {title}</dc:title>".encode())
            (out / f"{F.marked_name(fn, v)}.xml").write_bytes(body)
            con.execute("UPDATE papers SET status='incomplete', source='elsevier', error='elsevier: notice' WHERE doi=?",
                        (doi,))
            con.execute("INSERT INTO checks VALUES (?,?,?,?,?)", (doi, v, "elsevier: notice", 0, 0))
        elif doi == "10.1016/els-4":
            (out / f"{fn}.xml").write_bytes(ELS_FULL_TEXT)
            con.execute("UPDATE papers SET status='done', source='elsevier' WHERE doi=?", (doi,))
    con.commit()
    assert F.xml_title(ELS_FULL_TEXT) == "" and F.REASONS[-1].startswith("PDF is only")   # other scripts use [-1]
    args = types.SimpleNamespace(db=str(TMP / "removed.sqlite"), out=str(out), dry_run=True, skip_folder_check=False)
    F.cmd_mark_removed(args)                                               # dry run: nothing changes
    assert Counter(s for (s,) in con.execute("SELECT status FROM papers")) == {"incomplete": 3, "done": 1, "pending": 1}
    args.dry_run = False
    F.cmd_mark_removed(args)
    st = dict(con.execute("SELECT doi, status FROM papers"))
    assert st == {"10.1016/wd-1": "article_not_found", "10.1016/rm-2": "article_not_found", "10.1016/rt-3": "incomplete",
                  "10.1016/els-4": "done", "10.9999/x-5": "pending"}, st
    fns = dict(con.execute("SELECT doi, filename FROM papers"))
    for doi in ("10.1016/wd-1", "10.1016/rm-2"):
        assert (out / f"{F.marked_name(fns[doi], 'removed')}.xml").exists()
        assert not (out / f"{F.marked_name(fns[doi], cases[doi][0])}.xml").exists()
    assert F.marked_name(fns["10.1016/wd-1"], "removed").endswith("000001 [removed] - Title 1")
    assert (out / f"{F.marked_name(fns['10.1016/rt-3'], 'notice')}.xml").exists()          # retracted: untouched
    assert dict(con.execute("SELECT doi, verdict FROM checks"))["10.1016/wd-1"] == "removed"
    assert con.execute("SELECT error FROM papers WHERE doi='10.1016/wd-1'").fetchone()[0] == "elsevier: notice"
    index = (out / "index.csv").read_text(encoding="utf-8-sig")
    assert "000001 [removed] - Title 1.xml" in index and "000003 [notice] - Title 3.xml" in index
    assert F.classify("article_not_found", "elsevier: notice") == F.REMOVED_REASON
    F.check_pdf_folder(con, out, args)                                     # [removed] files count as present
    F.cmd_mark_removed(args)                                               # a second run changes nothing
    assert dict(con.execute("SELECT doi, status FROM papers")) == st
    # 'run' never selects them again, whatever retry flag is set
    with env(ELSEVIER_API_KEY="good"):
        run_fetcher(con, "removed", sources="elsevier", retry_incomplete=True, retry_failed=True, retry_no_access=True)
    assert con.execute("SELECT status FROM papers WHERE doi='10.1016/wd-1'").fetchone()[0] == "article_not_found"
    # 'rename' moves the [removed] file with its paper
    con.execute("UPDATE papers SET title='New title 1' WHERE doi='10.1016/wd-1'")
    con.commit()
    F.cmd_rename(args)
    new = con.execute("SELECT filename FROM papers WHERE doi='10.1016/wd-1'").fetchone()[0]
    assert new.endswith("000001 - New title 1") and (out / f"{F.marked_name(new, 'removed')}.xml").exists()


def test_incomplete_from_the_same_api_is_not_asked_again():
    HITS.clear()
    con = make_db("tdm_again", ["10.1002/wil-1", "10.1002/wil-2"])
    con.execute("UPDATE papers SET status='incomplete', source='wiley' WHERE doi='10.1002/wil-1'")      # Wiley sent the notice
    con.execute("UPDATE papers SET status='incomplete', source='unpaywall' WHERE doi='10.1002/wil-2'")  # notice from OA
    con.commit()
    with env(WILEY_TDM_TOKEN="good"):
        run_fetcher(con, "tdm_again", sources="wiley", retry_incomplete=True)
    st = dict(con.execute("SELECT doi, status FROM papers"))
    assert st == {"10.1002/wil-1": "incomplete", "10.1002/wil-2": "done"}, st
    assert HITS[("localhost", "wiley")] == 1, HITS                          # wil-1 was not requested again


def test_file_error_leaves_the_paper_and_the_run_goes_on():
    real = F.Fetcher.process

    async def flaky(self, client, doi, filename, old_status="pending"):
        if doi in bad:   # like Nextcloud's virtual-files driver timing out (WinError 426)
            raise OSError("The cloud operation was not completed before the time-out period expired")
        return await real(self, client, doi, filename, old_status)

    F.Fetcher.process = flaky
    try:
        bad = {"10.9999/good-2"}
        con = make_db("fs_error", [f"10.9999/good-{n}" for n in range(1, 6)])
        fetcher, _ = run_fetcher(con, "fs_error")
        st = dict(con.execute("SELECT doi, status FROM papers"))
        assert st["10.9999/good-2"] == "pending" and Counter(st.values()) == {"done": 4, "pending": 1}, st
        assert fetcher.stats["file_error"] == 1 and not fetcher.stop_reason
        # the folder is gone for good: the run stops after FS_ERRORS_STOP errors in a row, the rest is untouched
        dois = [f"10.9999/good-{n}" for n in range(1, F.FS_ERRORS_STOP + 6)]
        bad = set(dois)
        con = make_db("fs_gone", dois)
        fetcher, _ = run_fetcher(con, "fs_gone", concurrency=1)
        assert "file errors in a row" in fetcher.stop_reason, fetcher.stop_reason
        assert fetcher.stats["file_error"] == F.FS_ERRORS_STOP
        assert Counter(s for (s,) in con.execute("SELECT status FROM papers")) == {"pending": len(dois)}
    finally:
        F.Fetcher.process = real

def test_folder_guard_stops_on_missing_pdfs():
    """A sync folder that looks empty (e.g. Nextcloud virtual files without the client) must stop the commands."""
    out = TMP / "guard"
    con = make_db("guard", [f"10.9999/g-{n}" for n in range(30)])
    fns = [fn for (fn,) in con.execute("SELECT filename FROM papers ORDER BY doi")]
    for fn in fns:
        (out / fn).parent.mkdir(parents=True, exist_ok=True)
        (out / f"{fn}.pdf").write_bytes(PDF_BYTES)
    con.execute("UPDATE papers SET status='done'")
    # one paper is 'incomplete': its file is the marked notice - it must count as present
    marked = F.marked_name(fns[0], "notice")
    (out / f"{fns[0]}.pdf").rename(out / f"{marked}.pdf")
    con.execute("UPDATE papers SET status='incomplete' WHERE filename=?", (fns[0],))
    con.execute("INSERT INTO checks VALUES ((SELECT doi FROM papers WHERE filename=?),'notice','',1,0)", (fns[0],))
    con.commit()
    args = types.SimpleNamespace(db=str(TMP / "guard.sqlite"), out=str(out), dry_run=True, skip_folder_check=False)
    F.check_pdf_folder(con, out, args)                                    # all 30 present: no complaint
    for fn in fns[1:5]:                                                   # 26 of 30 left = 87% < 90%
        (out / f"{fn}.pdf").unlink()
    before = list(con.execute("SELECT doi, status, filename FROM papers ORDER BY doi"))
    for cmd in (F.cmd_rename, F.cmd_mark_incomplete):
        try:
            cmd(args)
            raise AssertionError(f"{cmd.__name__} did not stop")
        except SystemExit as e:
            assert "STOPPED: only 26 of 30" in str(e), e
    assert list(con.execute("SELECT doi, status, filename FROM papers ORDER BY doi")) == before   # nothing changed
    args.skip_folder_check = True                                         # explicit override works
    F.check_pdf_folder(con, out, args)


def _pdf(page_texts):
    """Minimal valid PDF with one text line per entry of each page."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines in page_texts:
        ops = "BT /F1 11 Tf 14 TL 50 780 Td " + " ".join(
            "(" + l.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") Tj T*" for l in lines) + " ET"
        objs.append(f"<< /Length {len(ops)} >>\nstream\n{ops}\nendstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
                    f"/Resources << /Font << /F1 3 0 R >> >> /Contents {len(objs)} 0 R >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def test_verify_verdicts():
    import importlib.util
    if importlib.util.find_spec("pypdf") is None:
        print("  (skipped: pypdf not installed)")
        return
    title, doi = "Regulation of Wnt beta-catenin pathway by cPLA2alpha", "10.1002/jcb.21852"
    filler = ["Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor."] * 12
    cases = {
        "ok": [[title, f"doi {doi}"] + filler, filler, filler],
        "notice": [[f"Retraction: {title}", "This article has been retracted by the editor."] + filler],
        "short": [[f"RETRACTED ARTICLE: {title}"] + filler],
        "mismatch": [["Highlights of prescribing information for a drug"] + filler] * 4,
    }
    for expected, pages in cases.items():
        path = TMP / f"{expected}.pdf"
        path.write_bytes(_pdf(pages))
        got = F.verify_pdf(str(path), title, doi)["verdict"]
        assert got == expected, (expected, got)
    broken = TMP / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4 this is not really a pdf")
    assert F.verify_pdf(str(broken), title, doi)["verdict"] in ("unreadable", "no_text")


def test_match_manual_pdf():
    """A downloaded PDF is matched by a candidate's DOI (the longest one), else by a clearly best title."""
    cands = {"10.1000/x.1": "Graphene oxide membranes for water desalination",
             "10.1000/x.11": "Machine learning detects fraudulent clinical trials",
             "10.2000/y.5": "Machine learning detects fraudulent clinical trial data"}
    words = {d: F._title_words(t) for d, t in cands.items()}
    m = lambda raw: F.match_manual_pdf(raw, cands, words)
    assert m("Some journal https://doi.org/10.1000/X.11 Received 2020") == ("10.1000/x.11", "DOI")   # not 10.1000/x.1
    assert m("doi: 10.1000/x.1\nGraphene oxide ...") == ("10.1000/x.1", "DOI")
    assert m("GRAPHENE OXIDE MEMBRANES FOR WATER DESALINATION by A. Author")[0] == "10.1000/x.1"
    assert m("Machine learning detects fraudulent clinical trials and trial data")[0] is None   # fits both -> unclear
    assert m("A paper about something else entirely")[0] is None
    # two candidate DOIs on the first pages (one only in the references): the title decides
    assert m("Graphene oxide membranes for water desalination. doi 10.1000/x.1 ... [3] doi 10.2000/y.5")[0] == "10.1000/x.1"
    # like Hindawi: the notice's own DOI first, glued to the next word, then the article's DOI further down
    assert m("https://doi.org/10.1155/2023/9858765\nRETRACTED\nResearch Article ... https://doi.org/10.2000/y.5\nAbstract") \
        == ("10.2000/y.5", "DOI")
    # a generic title ("Analysis of a System") must not match any PDF just because its one word appears
    cands["10.3000/z"], words["10.3000/z"] = "Analysis of a System", F._title_words("Analysis of a System")
    assert m("A system for graphene membranes")[0] is None


def test_import_manual():
    """import-manual: full texts into the collection (status done, source manual), the rest into _check; never deletes."""
    import importlib.util
    if importlib.util.find_spec("pypdf") is None:
        print("  (skipped: pypdf not installed)")
        return
    out, inbox = TMP / "manual_out", TMP / "manual_inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    dois = ["10.1000/by-doi", "10.1000/by-title", "10.1000/notice", "10.1000/already-done", "10.1000/had-notice"]
    con = make_db("manual", dois)
    titles = {"10.1000/by-doi": "Regulation of Wnt beta-catenin pathway in colon cancer cells",
              "10.1000/by-title": "Graphene oxide membranes for water desalination at scale",
              "10.1000/notice": "Fraudulent peer review in oncology journals revisited",
              "10.1000/already-done": "Plasma proteomics of long covid patients",
              "10.1000/had-notice": "Soil microbiome responses to drought in temperate forests"}
    for d, t in titles.items():
        con.execute("UPDATE papers SET title=?, status=? WHERE doi=?",
                    (t, "done" if d == "10.1000/already-done" else "incomplete" if d == "10.1000/had-notice" else "failed", d))
    con.commit()
    filler = ["Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor."] * 12
    article = lambda head: _pdf([head + filler, filler, filler])
    (inbox / "article.pdf").write_bytes(article(["Some Journal 2020", "https://doi.org/10.1000/by-doi"]))
    (inbox / "article (1).pdf").write_bytes(article(["Some Journal 2020", "doi:10.1000/by-doi"]))           # same again
    (inbox / "1-s2.0-S000.pdf").write_bytes(article([titles["10.1000/by-title"], "A. Author, B. Author"]))
    (inbox / "notice.pdf").write_bytes(_pdf([[f"Retraction: {titles['10.1000/notice']}", "doi 10.1000/notice",
                                              "This article has been retracted by the editor."] + filler]))
    (inbox / "done.pdf").write_bytes(article([titles["10.1000/already-done"], "doi 10.1000/already-done"]))   # not a candidate
    (inbox / "soil.pdf").write_bytes(article([titles["10.1000/had-notice"], "doi 10.1000/had-notice"]))
    (inbox / "half.pdf.crdownload").write_bytes(b"%PDF-1.4 unfinished")
    args = types.SimpleNamespace(db=str(TMP / "manual.sqlite"), inbox=str(inbox), out=str(out), dry_run=True,
                                 skip_folder_check=True)
    F.cmd_import_manual(args)
    assert len(list(inbox.glob("*.pdf"))) == 6 and not (inbox / F.CHECK_DIR).exists()   # dry run: nothing moved
    args.dry_run = False
    F.cmd_import_manual(args)
    st = dict(con.execute("SELECT doi, status || '/' || COALESCE(source, '') FROM papers"))
    assert st["10.1000/by-doi"] == st["10.1000/by-title"] == st["10.1000/had-notice"] == "done/manual", st
    assert st["10.1000/notice"] == "failed/" and st["10.1000/already-done"] == "done/", st
    for d in ("10.1000/by-doi", "10.1000/by-title", "10.1000/had-notice"):
        fn = con.execute("SELECT filename FROM papers WHERE doi=?", (d,)).fetchone()[0]
        assert (out / f"{fn}.pdf").exists(), fn
    chk = inbox / F.CHECK_DIR
    assert len(list((chk / "duplicate").glob("*.pdf"))) == 1
    assert [p.name for p in (chk / "notice").glob("*.pdf")] == ["000003 - notice.pdf"]
    assert [p.name for p in (chk / "no_match").glob("*.pdf")] == ["done.pdf"]
    assert (inbox / "half.pdf.crdownload").exists() and not list(inbox.glob("*.pdf"))   # unfinished download left alone
    log = (inbox / F.IMPORT_LOG).read_text(encoding="utf-8-sig").splitlines()
    assert len(log) == 1 + 6 and log[0].startswith("time,file,result")
    assert con.execute("SELECT note FROM checks WHERE doi='10.1000/by-doi'").fetchone()[0].startswith("manual download")
    F.cmd_import_manual(args)   # a second run with an empty inbox changes nothing
    assert len((inbox / F.IMPORT_LOG).read_text(encoding="utf-8-sig").splitlines()) == 7


def test_import_manual_pdf_replaces_xml():
    """A paper whose full text is only an Elsevier XML takes a hand-downloaded PDF: the PDF becomes the full text
    (done / manual) and the XML is moved to _xml/, never deleted. Works in the one-folder layout too."""
    import importlib.util
    if importlib.util.find_spec("pypdf") is None:
        print("  (skipped: pypdf not installed)")
        return
    out, inbox = TMP / "xml_out", TMP / "xml_inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    con = F.open_db(str(TMP / "xml.sqlite"))
    titles = {"10.1016/xml-1": "Hepatic blood flow during desflurane anaesthesia in adults",
              "10.1016/pdf-2": "Lipase substrate selectivity in Malassezia globosa strains",
              "10.1016/notice-3": "Toll-like receptor signalling in mesangial cells revisited"}
    for i, (d, t) in enumerate(titles.items(), 1):
        con.execute("INSERT INTO papers(doi, record_ids, title, filename, status, source) VALUES (?,?,?,?,?,?)",
                    (d, str(i), t, F.make_filename(str(i), t, 0), "done" if i < 3 else "incomplete",
                     ["elsevier", "elsevier_pdf", "elsevier"][i - 1]))
    con.commit()
    fns = dict(con.execute("SELECT doi, filename FROM papers"))
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{fns['10.1016/xml-1']}.xml").write_bytes(ELS_FULL_TEXT)
    (out / f"{fns['10.1016/pdf-2']}.pdf").write_bytes(PDF_BYTES)          # already a PDF: not a candidate
    filler = ["Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor."] * 12
    article = lambda head: _pdf([head + filler, filler, filler])
    (inbox / "a.pdf").write_bytes(article([titles["10.1016/xml-1"], "https://doi.org/10.1016/xml-1"]))
    (inbox / "b.pdf").write_bytes(article([titles["10.1016/pdf-2"], "https://doi.org/10.1016/pdf-2"]))
    args = types.SimpleNamespace(db=str(TMP / "xml.sqlite"), inbox=str(inbox), out=str(out), dry_run=True,
                                 skip_folder_check=True)
    F.cmd_import_manual(args)                                              # dry run: nothing moves
    assert (out / f"{fns['10.1016/xml-1']}.xml").exists() and len(list(inbox.glob("*.pdf"))) == 2
    args.dry_run = False
    F.cmd_import_manual(args)
    st = dict(con.execute("SELECT doi, status || '/' || source FROM papers"))
    assert st == {"10.1016/xml-1": "done/manual", "10.1016/pdf-2": "done/elsevier_pdf",
                  "10.1016/notice-3": "incomplete/elsevier"}, st
    fn = fns["10.1016/xml-1"]
    assert fn == "000001 - " + titles["10.1016/xml-1"] and (out / f"{fn}.pdf").exists()
    assert not (out / f"{fn}.xml").exists() and (out / F.XML_KEPT_DIR / f"{fn}.xml").read_bytes() == ELS_FULL_TEXT
    assert [p.name for p in (inbox / F.CHECK_DIR / "no_match").glob("*.pdf")] == ["b.pdf"]   # had a PDF already
    log = (inbox / F.IMPORT_LOG).read_text(encoding="utf-8-sig")
    assert "XML moved to _xml" in log
    index = (out / "index.csv").read_text(encoding="utf-8-sig")
    assert f"{fn}.pdf" in index and f"{fn}.xml" not in index


def test_one_folder_layout():
    """--folder-size 0: 'rename' moves everything out of the ID-block subfolders into one folder, keeps the IDs,
    removes the emptied subfolders, and the database remembers it, so later commands keep the layout."""
    assert F.subfolder("001454", 0) == "" and F.make_filename("1454", "T", 0) == "001454 - T"
    assert F.make_filename("1454", "T", 500) == "001001-001500/001454 - T"
    out = TMP / "flat"
    con = make_db("flat", ["10.9999/good-1", "10.9999/good-2", "10.1016/f-3"])
    con.execute("UPDATE papers SET record_ids='2500', filename=? WHERE doi='10.9999/good-2'", (F.make_filename("2500", "Title 2"),))
    fns = dict(con.execute("SELECT doi, filename FROM papers"))
    for doi, fn in fns.items():
        (out / fn).parent.mkdir(parents=True, exist_ok=True)
    (out / f"{fns['10.9999/good-1']}.pdf").write_bytes(PDF_BYTES)
    (out / f"{fns['10.9999/good-2']}.pdf").write_bytes(PDF_BYTES)
    (out / f"{F.marked_name(fns['10.1016/f-3'], 'short_text')}.xml").write_bytes(ELS_FULL_TEXT)   # a marked XML
    con.execute("UPDATE papers SET status='done' WHERE doi!='10.1016/f-3'")
    con.execute("UPDATE papers SET status='incomplete', source='elsevier' WHERE doi='10.1016/f-3'")
    con.execute("INSERT INTO checks VALUES ('10.1016/f-3','short_text','',0,0)")
    con.commit()
    (out / "002001-003000" / "keep.txt").write_text("not ours")                 # a folder with other files stays
    args = types.SimpleNamespace(db=str(TMP / "flat.sqlite"), out=str(out), dry_run=True, skip_folder_check=False,
                                 folder_size=0)
    F.cmd_rename(args)                                                          # dry run: nothing moves or is stored
    assert (out / f"{fns['10.9999/good-1']}.pdf").exists() and F.folder_size(con) == F.FOLDER_SIZE
    args.dry_run = False
    F.cmd_rename(args)
    assert sorted(p.name for p in out.iterdir() if p.is_file()) == [
        "000001 - Title 1.pdf", "000003 [short] - Title 3.xml", "002500 - Title 2.pdf", "index.csv"]
    assert not (out / "000001-001000").exists() and (out / "002001-003000" / "keep.txt").exists()
    assert dict(con.execute("SELECT doi, filename FROM papers")) == {
        "10.9999/good-1": "000001 - Title 1", "10.9999/good-2": "002500 - Title 2", "10.1016/f-3": "000003 - Title 3"}
    assert F.folder_size(con) == 0
    index = (out / "index.csv").read_text(encoding="utf-8-sig")
    assert ",000001 - Title 1.pdf," in index and "000003 [short] - Title 3.xml" in index
    args.folder_size = None                                                     # a later rename keeps one folder
    F.cmd_rename(args)
    assert (out / "000001 - Title 1.pdf").exists() and F.folder_size(con) == 0
    csv_path = TMP / "flat_more.csv"                                            # so does a later import
    csv_path.write_text("id,doi,title\n7,10.9999/good-7,Title 7\n", encoding="utf-8")
    F.cmd_import(types.SimpleNamespace(db=str(TMP / "flat.sqlite"), csv=str(csv_path), doi_col=None, title_col=None,
                                       id_col=None, folder_size=None))
    assert con.execute("SELECT filename FROM papers WHERE doi='10.9999/good-7'").fetchone()[0] == "000007 - Title 7"
    fetcher, _ = run_fetcher(con, "flat")                                       # and a download goes into the folder
    assert (out / "000007 - Title 7.pdf").exists()
    try:
        F.folder_size(con, -1)
        raise AssertionError("negative size accepted")
    except SystemExit:
        pass


def test_tandf_source():
    """Taylor & Francis: PDFs only for the T&F prefixes, only from the TDM address, one request per article
    (no retry after 503, never asked again in a later run), a bot check stops T&F for the run."""
    old = (F.TANDF, set(F.ONE_TRY_HOSTS))
    F.TANDF = f"http://localhost:{PORT}/tandf"
    F.ONE_TRY_HOSTS.clear()
    F.ONE_TRY_HOSTS.add("localhost")
    try:
        dois = ["10.1080/ok-1", "10.2147/ok-2", "10.3109/nosub-3", "10.1080/forb-4", "10.1080/busy-5", "10.1016/x-6"]
        con = make_db("tandf", dois)
        TANDF_HITS.clear()
        fetcher, _ = run_fetcher(con, "tandf", sources="tandf")            # not on the VM: T&F is not asked
        assert not fetcher.tandf and not TANDF_HITS
        assert Counter(s for (s,) in con.execute("SELECT status FROM papers")) == {"pending": 6}
        fetcher, _ = run_fetcher(con, "tandf", sources="tandf", tandf_ip_check=False)
        st = dict(con.execute("SELECT doi, status || '/' || COALESCE(source, '') FROM papers"))
        assert st == {"10.1080/ok-1": "done/tandf", "10.2147/ok-2": "done/tandf", "10.3109/nosub-3": "failed/",
                      "10.1080/forb-4": "failed/", "10.1080/busy-5": "failed/", "10.1016/x-6": "pending/"}, st
        assert TANDF_HITS == {d: 1 for d in dois[:5]}, TANDF_HITS            # each article once, no retry
        assert (TMP / "tandf" / f"{F.make_filename('1', 'Title 1')}.pdf").exists()
        assert fetcher.stats["tandf_no_pdf"] == 1 and not fetcher.limiter.blocked
        fetcher, _ = run_fetcher(con, "tandf", sources="tandf", tandf_ip_check=False, retry_failed=True)
        assert TANDF_HITS == {d: 1 for d in dois[:5]}, TANDF_HITS            # never asked again
        assert fetcher.tandf_tried == {"10.1080/ok-1", "10.2147/ok-2", "10.3109/nosub-3", "10.1080/forb-4",
                                       "10.1080/busy-5"}
        # a bot check: T&F is not asked again in this run; the skipped papers count as not asked
        con = make_db("tandf_cf", ["10.1080/a-ok", "10.1080/b-ok", "10.1080/c-cf"])
        TANDF_HITS.clear()
        fetcher, _ = run_fetcher(con, "tandf_cf", sources="tandf", tandf_ip_check=False, concurrency=1)
        assert TANDF_HITS == {"10.1080/c-cf": 1}, TANDF_HITS
        assert "localhost" in fetcher.limiter.blocked
        errs = dict(con.execute("SELECT doi, error FROM papers"))
        assert "Cloudflare" in errs["10.1080/c-cf"] and "skipped" in errs["10.1080/a-ok"], errs
        assert F.Fetcher.tandf_was_asked(con, "10.1080/c-cf") and not F.Fetcher.tandf_was_asked(con, "10.1080/a-ok")
    finally:
        F.TANDF = old[0]
        F.ONE_TRY_HOSTS.clear()
        F.ONE_TRY_HOSTS.update(old[1])


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as e:
                failed += 1
                print(f"FAIL {name}: {type(e).__name__}: {e}")
    SERVER.shutdown()
    print("all tests passed" if not failed else f"{failed} test(s) failed")
    sys.exit(1 if failed else 0)
