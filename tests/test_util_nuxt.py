from __future__ import annotations

from jobradar.geo import detect_city, detect_remote, parse_location
from jobradar.sources.nuxt import decode
from jobradar.util import canonical_url, domain_of, norm_company, norm_title


def test_devalue_decode_wrappers_dates_and_cycles():
    # root -> {"store": Reactive({"items": [ {"id": 7, "when": Date}, ...]}), "self": root}
    arr = [
        {"store": 1, "self": 0},
        ["Reactive", 2],
        {"items": 3, "n": -1, "m": 6},
        [4],
        {"id": 7, "when": 5},
        ["Date", "2026-11-12T10:00:00.000Z"],
        -1,
        42,
    ]
    out = decode(arr)
    assert out["store"]["items"][0]["id"] == 42
    assert out["store"]["items"][0]["when"] == "2026-11-12T10:00:00.000Z"
    assert out["store"]["n"] is None  # -1 as a reference = undefined
    assert out["store"]["m"] == -1  # a cell holding -1 is just the number
    assert out["self"] is out  # cycle preserved, no recursion blow-up


def test_norm_company():
    assert norm_company("INFOBIP d.o.o.") == "infobip"
    assert norm_company("Infobip Croatia") == "infobip"
    assert norm_company("PRIVREDNA BANKA ZAGREB - DIONIČKO DRUŠTVO") == "privredna banka"
    assert norm_company("Hrvatski Telekom d.d.") == "hrvatski telekom"


def test_norm_title():
    assert norm_title("Senior Java Developer (m/ž)") == "senior java developer"
    assert norm_title("Test Engineer (m/f/d)") == "test engineer"
    assert norm_title("Softverski inženjer – Java (m/ž)") == "softverski inzenjer java"


def test_html_to_text_reads_like_the_page():
    from jobradar.util import html_to_text

    # an ad's own <style> (MojPosao's designed ads, some careers pages) and scripts are not its text
    assert html_to_text('<div><ul><li><img src="tick.png"></li></ul><style>#ad ul li { margin: 3px; }</style>'
                        "<p>Tražimo developera.</p><script>var x = {a: 1};</script></div>") == "Tražimo developera."
    # a list item's text on its bullet's line, also when it sits in a paragraph
    assert html_to_text("<ul><li><p>Python</p></li><li>SQL</li></ul>") == "• Python\n\n• SQL"


def test_canonical_url_and_domain():
    u = "https://hr.linkedin.com/jobs/view/123/?position=1&pageNum=0&refId=abc&trackingId=x"
    assert canonical_url(u) == "https://hr.linkedin.com/jobs/view/123"
    assert domain_of("https://www.infobip.com/careers") == "infobip.com"
    assert domain_of("king-ict.hr") == "king-ict.hr"


def test_geo():
    assert parse_location("Zagreb, Zagreb, Croatia") == ("Zagreb", "Croatia", "unknown")
    assert detect_city("Zagreb - Rugvica") == "Zagreb"
    assert detect_city("Varaždin") == "Varaždin"
    assert detect_city("Nova Gradiška") == "Nova Gradiška"
    assert parse_location("Nova Gorica, Slovenia")[:2] == (None, "Slovenia"), "Nova Gorica is in Slovenia"
    assert parse_location("Velika Gorica")[:2] == ("Velika Gorica", "Croatia")
    assert detect_remote("Senior Dev (Remote)") == "remote"
    assert detect_remote("Hibridni rad", "Zagreb") == "hybrid"


def test_gmail_shortcut_fills_smtp(monkeypatch):
    from jobradar.settings import EnvSettings

    for k in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM", "ALERT_EMAIL_TO"):
        monkeypatch.delenv(k, raising=False)
    e = EnvSettings(_env_file=None, gmail_address="me@gmail.com", gmail_app_password="abcd efgh ijkl mnop")
    assert (e.smtp_host, e.smtp_port, e.smtp_user, e.smtp_password) == ("smtp.gmail.com", 465, "me@gmail.com", "abcdefghijklmnop")
    assert e.smtp_from == "Job Radar <me@gmail.com>" and e.alert_email_to == "me@gmail.com"
    e2 = EnvSettings(_env_file=None, gmail_address="me@gmail.com", gmail_app_password="x", alert_email_to="other@x.hr")
    assert e2.alert_email_to == "other@x.hr", "an explicit recipient wins"


def test_country_of_places_abroad():
    from jobradar.geo import detect_country

    cases = {
        "Hart bei Graz": "Austria", "Dobl-Zwaring | Hart bei Graz | Leoben": "Austria",
        "Cape Town or Johannesburg, Gauteng, ZA": "South Africa", "Mohali, IND": "India", "Escazu, CRI": "Costa Rica",
        "Home Based - Americas": "Americas", "Home Based - APAC": "APAC", "Njemačka": "Germany",
        "Nizozemska": "Netherlands", "Manila, Philippines": "Philippines", "Tokyo, JPN": "Japan",
        "Asseco SEE HQ, ul. Branickiego 13, 02-972 Warszawa": "Poland",
        # what was already placed keeps its country; Croatian places win
        "London, UK": "UK", "Home based - EMEA": "EU", "Pula, Labin, Rijeka, Istarska, HR": "Croatia",
        "Zagreb; Tokyo, Japan": "Croatia", "Pag, HR": "Croatia",
        # places that left jobs abroad without a country until 2026-12-22, and Croatian ones the list lacked
        "Bukarest , Bukarest, Rumänien": "Romania", "Remote - AMER": "Americas", "United Arab Emirates": "UAE",
        "Wallisellen, Zürich, Schweiz": "Switzerland", "Utica, NY": "USA", "Remote (EU)": "EU",
        "Zagrebačka županija": "Croatia", "Soblinec - Sesvete": "Croatia", "Labin": "Croatia",
        # a location that is only a country code, unless the code is as likely a word or a US state
        "HR": "Croatia", "BA": "Bosnia and Herzegovina", "AUT": "Austria", "IT": None, "IN": None,
        # nothing to go on stays unknown (and passes the Croatia check)
        "Remote": None, "Palo Alto, CA": None,
    }
    assert {loc: detect_country(loc) for loc in cases} == cases
