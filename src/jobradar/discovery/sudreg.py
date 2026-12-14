"""The Croatian court register (Sudski registar) as a source of companies, small ones included.

From the register's open-data API: every active company whose main activity is IT (NKD 62 programming and
consultancy, 63.1 data processing and hosting, 58.2 software publishing), not in bankruptcy or liquidation, with an
e-mail address on its own domain registered (that domain is its likely website). They are imported as candidates for
Claude's triage (`triage.py`), which the background job works through a little each day.

Access: free registration at https://sudreg-data.gov.hr/ gives a client id and secret (OAuth2 client credentials);
put them in .env as SUDREG_CLIENT_ID / SUDREG_CLIENT_SECRET. The API serves whole tables only, 1,000 rows a page, so an
import reads ~800 pages (~5 minutes). Government sites aren't reachable through the proxy providers and this is an
official open-data API, so it is called directly (through the router, which logs it; nothing is cached).

The tick imports it again every `discovery.register_every_days` (21) at night: firms founded since, or that registered
an e-mail since, become candidates; companies already known are matched, not duplicated, and ignored ones stay ignored.
"""

from __future__ import annotations

import base64
import logging
import re
import time
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from jobradar.discovery.lists import Candidate, _title_name
from jobradar.settings import config, env
from jobradar.util import parse_dt, utcnow

log = logging.getLogger(__name__)

BASE = "https://sudreg-data.gov.hr/api/javni"
TOKEN_URL = "https://sudreg-data.gov.hr/api/oauth/token"
PAGE = 1000
# NKD 2007 and NKD 2025 (five digits): 62 programming/consultancy, 63.1 data processing and hosting, 58.2 software
# publishing. NKD 1994 and 2002 numbered differently (62 was air transport): their IT division was 72.
IT_CODE = {"NKD 1994": re.compile(r"^72"), "NKD 2002": re.compile(r"^72"), "default": re.compile(r"^(62|63\.1|58\.2)")}
# subjekti.glavna_djelatnost is the current (NKD 2007/2025) code as a bare number: 6201 is 62.01, 1072 is 10.72,
# 620 is 06.20 (leading zero lost).
IT_MAIN = re.compile(r"^(62|631|582)")
# subjekti.postupak (vrste_postupaka): 1 none, 2 bankruptcy, 3 liquidation, 4-7 pre-bankruptcy settlement stages
DEAD_PROCEEDINGS = {2, 3}
# Mailbox providers and ISPs: an address there says nothing about the company's website.
FREE_MAIL = re.compile(
    r"(^|\.)(gmail|googlemail|hotmail|outlook|live|msn|yahoo|ymail|icloud|me|mac|aol|gmx|web|proton|protonmail|pm|"
    r"yandex|mail|zoho|tutanota|t-com|htnet|net|inet|vip|optinet|iskon|globalnet|xnet|kabelnet|a1|tele2|bnet|amis|"
    r"hi|email|post|windowslive)\.[a-z.]+$", re.I)


class SudregError(RuntimeError):
    pass


class Sudreg:
    def __init__(self, router, client_id: str | None = None, client_secret: str | None = None, *, pause: float = 0.3):
        settings = env()
        self.router = router
        self.client_id = client_id or settings.sudreg_client_id
        self.client_secret = client_secret or settings.sudreg_client_secret
        if not (self.client_id and self.client_secret):
            raise SudregError("SUDREG_CLIENT_ID / SUDREG_CLIENT_SECRET are not set: register (free) at "
                              "https://sudreg-data.gov.hr/ and add them to .env")
        self.pause = pause
        self._token: str | None = None
        self._token_at = 0.0

    def token(self) -> str:
        if self._token and time.monotonic() - self._token_at < 5 * 3600:  # tokens last 6 h
            return self._token
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        res = self.router.get(TOKEN_URL, purpose="discovery:register", provider="direct", method="POST",
                              body="grant_type=client_credentials", store=False, cache_ttl_minutes=0,
                              headers={"Authorization": f"Basic {basic}",
                                       "Content-Type": "application/x-www-form-urlencoded"})
        if not res.ok:
            raise SudregError(f"token request failed: HTTP {res.status} {res.text[:200]}")
        self._token, self._token_at = res.json()["access_token"], time.monotonic()
        return self._token

    def table(self, name: str, *, snapshot_id: int | None = None, paged: bool = True, max_pages: int = 2000,
              keep: Callable[[dict], bool] | None = None) -> list[dict]:
        """A whole table, page by page; `keep` drops rows as they arrive (the big tables have ~190k rows)."""
        rows: list[dict] = []
        for page in range(max_pages if paged else 1):
            q = {"offset": page * PAGE, "limit": PAGE} if paged else {}
            q.update({"no_data_error": 0, "omit_nulls": 1})  # only active rows unless asked otherwise
            if snapshot_id is not None:
                q["snapshot_id"] = snapshot_id
            res = self.router.get(f"{BASE}/{name}?{urlencode(q)}", purpose="discovery:register", provider="direct",
                                  store=False, cache_ttl_minutes=0,
                                  headers={"Authorization": f"Bearer {self.token()}", "Accept": "application/json"})
            if not res.ok:
                raise SudregError(f"{name} page {page}: HTTP {res.status} {res.text[:200]}")
            data = res.json() or []
            rows += data if keep is None else [r for r in data if keep(r)]
            if not paged or len(data) < PAGE:
                break
            time.sleep(self.pause)
        log.info("register table %s: %d rows", name, len(rows))
        return rows

    def latest_snapshot(self) -> int | None:
        snaps = [s for s in self.table("snapshots", paged=False) if isinstance(s.get("id"), int)]
        latest = [s for s in snaps if s.get("staleness") == 1] or sorted(snaps, key=lambda s: -s["id"])
        return latest[0]["id"] if latest else None


def company_domain(emails: list[str]) -> str | None:
    for e in emails:
        dom = e.strip().lower().rsplit("@", 1)[-1] if "@" in e else ""
        if dom and "." in dom and not FREE_MAIL.search(dom):
            return dom
    return None


def it_codebook_ids(nkd: list[dict]) -> set[int]:
    """Ids of the NKD codebook entries (any version) that are IT."""
    return {n["id"] for n in nkd if IT_CODE.get(str(n.get("verzija") or "").strip(), IT_CODE["default"])
            .match(str(n.get("sifra") or "").strip())}


def it_companies(subjects: list[dict], primary: list[dict], nkd: list[dict], names: list[dict], seats: list[dict],
                 emails: list[dict]) -> list[Candidate]:
    """Join the register tables into candidates: active IT companies with a website from their own e-mail domain.

    A company counts as IT when either its main activity (subjekti.glavna_djelatnost, a bare current NKD code) or its
    predominant activity (pretezite_djelatnosti, an id into the versioned NKD codebook) is IT: the two often disagree
    or one is missing, and the triage weeds out the false positives."""
    it_ids = it_codebook_ids(nkd)
    code_of = {n["id"]: (str(n.get("sifra") or "").strip(), n.get("puni_naziv") or n.get("naziv")) for n in nkd}
    # bare codes of the current classification -> name, to describe a glavna_djelatnost
    current = {}
    for n in sorted(nkd, key=lambda n: str(n.get("verzija") or "")):  # NKD 2025 overrides NKD 2007
        if str(n.get("verzija") or "").strip() in ("NKD 2007", "NKD 2025"):
            current[re.sub(r"\D", "", str(n.get("sifra") or ""))] = (str(n.get("sifra")).strip(), n.get("puni_naziv"))
    main: dict[int, int] = {r["mbs"]: r["nacionalna_klasifikacija_djelatnosti_id"] for r in primary
                            if r.get("nacionalna_klasifikacija_djelatnosti_id")}
    alive: dict[int, dict] = {}
    for s in subjects:
        if s.get("status", 1) != 1 or s.get("datum_brisanja"):
            continue
        if s.get("postupak") in DEAD_PROCEEDINGS or s.get("stecajna_masa") or s.get("likvidacijska_masa"):
            continue  # bankruptcy, liquidation (pre-bankruptcy settlements still trade)
        glavna = str(s.get("glavna_djelatnost") or "").zfill(4)  # a number: 620 is 06.20 (gas), not 62.0
        pid = main.get(s["mbs"])
        if pid in it_ids:
            code, activity = code_of[pid]
        elif IT_MAIN.match(glavna):
            code, activity = current.get(glavna) or (glavna, "")
        else:
            continue
        alive[s["mbs"]] = {"nkd": code, "activity": activity, "founded": s.get("datum_osnivanja"),
                           "foreign_branch": bool(s.get("ino_podruznica"))}
    name_of = {r["mbs"]: r.get("ime") for r in names if r["mbs"] in alive}
    city_of = {r["mbs"]: r.get("naziv_naselja") for r in seats if r["mbs"] in alive}
    mails: dict[int, list[str]] = {}
    for r in emails:
        if r["mbs"] in alive and r.get("adresa"):
            mails.setdefault(r["mbs"], []).append(r["adresa"])
    domains = {mbs: company_domain(m) for mbs, m in mails.items()}
    shared = {d for d, n in Counter(d for d in domains.values() if d).items() if n > 1}  # an accountant's domain
    out = []
    for mbs, info in alive.items():
        dom, name = domains.get(mbs), name_of.get(mbs)
        if not dom or dom in shared or not name:
            continue
        notes = {"mbs": mbs, "nkd": info["nkd"], "activity": info["activity"],
                 "founded": (info.get("founded") or "")[:10], "website_from": "email"}
        if info["foreign_branch"]:
            notes["foreign_branch"] = True
        out.append(Candidate(name=_title_name(name), origin="register", city=(city_of.get(mbs) or "").title() or None,
                             website=f"https://{dom}", notes=notes))
    return out


def register_relevance(c: Candidate) -> float:
    """Small firms from the register: checked every two weeks. An established d.o.o. a little before a j.d.o.o."""
    founded = c.notes.get("founded") or ""
    years = date.today().year - int(founded[:4]) if founded[:4].isdigit() else 0
    simple = bool(re.search(r"\bj\.\s?d\.\s?o\.\s?o\b", c.name, re.I))
    return 0.35 if years >= 3 and not simple else 0.3


def collect_register(router, *, client_id: str | None = None, client_secret: str | None = None) -> list[Candidate]:
    api = Sudreg(router, client_id, client_secret)
    snap = api.latest_snapshot()
    nkd = api.table("nacionalna_klasifikacija_djelatnosti", snapshot_id=snap, paged=False)
    it_ids = it_codebook_ids(nkd)
    primary = api.table("pretezite_djelatnosti", snapshot_id=snap,
                        keep=lambda r: r.get("nacionalna_klasifikacija_djelatnosti_id") in it_ids)
    primary_it = {r["mbs"] for r in primary}
    # only rows of possibly-IT companies are kept (it_companies applies the full rules): a few thousand, not 190k
    subjects = api.table("subjekti", snapshot_id=snap, keep=lambda r: r["mbs"] in primary_it
                         or bool(IT_MAIN.match(str(r.get("glavna_djelatnost") or "").zfill(4))))
    wanted = {r["mbs"] for r in subjects}
    names, seats, emails = (api.table(t, snapshot_id=snap, keep=lambda r: r["mbs"] in wanted)
                            for t in ("skracene_tvrtke", "sjedista", "email_adrese"))
    cands = it_companies(subjects, primary, nkd, names, seats, emails)
    log.info("register: %d active IT companies with their own e-mail domain", len(cands))
    return cands


STATE_KEY = "register_import"


def maybe_import_register(now_local: datetime, *, router=None) -> dict | None:
    """From the scheduler tick: import the register again once `discovery.register_every_days` have passed, from 03:00
    (the download takes a few minutes of the tick). After a failure (API down) it tries again 6 hours later."""
    from jobradar.db.session import session_scope
    from jobradar.discovery.triage import import_candidates
    from jobradar.pipeline.notify import get_state, set_state

    every, settings = config().discovery.register_every_days, env()
    if not every or not (settings.sudreg_client_id and settings.sudreg_client_secret) or now_local.hour < 3:
        return None
    now = utcnow()
    with session_scope() as s:
        state = get_state(s, STATE_KEY)
    last, failed = parse_dt(state.get("at")), parse_dt(state.get("failed_at"))
    if last and now - last < timedelta(days=every) - timedelta(hours=2):  # slack: the tick's minute drifts
        return None
    if failed and (last is None or failed > last) and now - failed < timedelta(hours=6):
        return None
    if router is None:
        from jobradar.fetch.router import default_router

        router = default_router()
    try:
        result = import_candidates(collect_register(router), relevance=register_relevance)
    except Exception as e:  # noqa: BLE001 - reported in the state, retried later; must never stop the tick
        log.exception("court register import failed")
        state.update(failed_at=now.isoformat(), error=f"{type(e).__name__}: {e}"[:300])
        with session_scope() as s:
            set_state(s, STATE_KEY, state)
        return {"error": state["error"]}
    with session_scope() as s:
        set_state(s, STATE_KEY, {"at": now.isoformat(), "result": result})
    log.info("court register imported: %s", result)
    return result
