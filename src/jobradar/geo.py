"""Location / work-mode heuristics for Croatian and remote postings."""

from __future__ import annotations

import re

from jobradar.util import strip_accents

# Larger Croatian towns (accent-stripped, lowercase) → display name.
HR_CITIES = {
    "zagreb": "Zagreb", "split": "Split", "rijeka": "Rijeka", "osijek": "Osijek", "zadar": "Zadar", "pula": "Pula",
    "varazdin": "Varaždin", "slavonski brod": "Slavonski Brod", "karlovac": "Karlovac", "sibenik": "Šibenik",
    "sisak": "Sisak", "dubrovnik": "Dubrovnik", "cakovec": "Čakovec", "velika gorica": "Velika Gorica",
    "koprivnica": "Koprivnica", "bjelovar": "Bjelovar", "vukovar": "Vukovar", "samobor": "Samobor",
    "zapresic": "Zaprešić", "vinkovci": "Vinkovci", "pozega": "Požega", "krizevci": "Križevci", "kutina": "Kutina",
    "virovitica": "Virovitica", "gospic": "Gospić", "porec": "Poreč", "rovinj": "Rovinj", "makarska": "Makarska",
    "solin": "Solin", "kastela": "Kaštela", "trogir": "Trogir", "sveta nedelja": "Sveta Nedelja",
    "dugo selo": "Dugo Selo", "ivanic-grad": "Ivanić-Grad", "nova gradiska": "Nova Gradiška", "rugvica": "Rugvica",
    "donji stupnik": "Donji Stupnik", "jastrebarsko": "Jastrebarsko", "umag": "Umag", "opatija": "Opatija",
    "krapina": "Krapina", "nasice": "Našice", "dakovo": "Đakovo", "sinj": "Sinj", "metkovic": "Metković",
    "labin": "Labin", "pazin": "Pazin", "lipik": "Lipik", "nedelisce": "Nedelišće", "sveti juraj": "Sveti Juraj",
    "sesvete": "Zagreb", "sesvetski kraljevec": "Zagreb",
}
ZAGREB_AREA = {"Zagreb", "Velika Gorica", "Samobor", "Zaprešić", "Sveta Nedelja", "Dugo Selo", "Rugvica", "Donji Stupnik", "Jastrebarsko"}

_COUNTRY_HINTS = {
    "croatia": "Croatia", "hrvatska": "Croatia", "republika hrvatska": "Croatia",
    "european union": "EU", "europe": "EU", "emea": "EU", "cet": "EU", "worldwide": "Worldwide", "anywhere": "Worldwide",
    "slovenia": "Slovenia", "ljubljana": "Slovenia", "nova gorica": "Slovenia",
    "serbia": "Serbia", "belgrade": "Serbia", "beograd": "Serbia", "novi sad": "Serbia",
    "bosnia": "Bosnia and Herzegovina", "sarajevo": "Bosnia and Herzegovina",
    "montenegro": "Montenegro", "north macedonia": "North Macedonia", "skopje": "North Macedonia",
    "hungary": "Hungary", "budapest": "Hungary", "austria": "Austria", "vienna": "Austria", "wien": "Austria",
    "germany": "Germany", "deutschland": "Germany", "berlin": "Germany", "munich": "Germany", "munchen": "Germany",
    "hamburg": "Germany", "frankfurt": "Germany", "erlangen": "Germany", "switzerland": "Switzerland",
    "zurich": "Switzerland", "italy": "Italy", "milan": "Italy", "rome": "Italy", "france": "France", "paris": "France",
    "lyon": "France", "spain": "Spain", "madrid": "Spain", "barcelona": "Spain", "portugal": "Portugal",
    "lisbon": "Portugal", "porto": "Portugal", "netherlands": "Netherlands", "amsterdam": "Netherlands",
    "belgium": "Belgium", "brussels": "Belgium", "ireland": "Ireland", "dublin": "Ireland", "united kingdom": "UK",
    "london": "UK", "england": "UK", " uk": "UK", "poland": "Poland", "warsaw": "Poland", "krakow": "Poland",
    "czech": "Czechia", "prague": "Czechia", "slovakia": "Slovakia", "romania": "Romania", "bucharest": "Romania",
    "cluj": "Romania", "bulgaria": "Bulgaria", "sofia": "Bulgaria", "greece": "Greece", "athens": "Greece",
    "sweden": "Sweden", "stockholm": "Sweden", "denmark": "Denmark", "copenhagen": "Denmark", "norway": "Norway",
    "oslo": "Norway", "finland": "Finland", "helsinki": "Finland", "estonia": "Estonia", "tallinn": "Estonia",
    "latvia": "Latvia", "lithuania": "Lithuania", "united states": "USA", "usa": "USA", " us ": "USA", "(us)": "USA",
    "new york": "USA", "san francisco": "USA", "boston": "USA", "austin": "USA", "seattle": "USA", "chicago": "USA",
    "canada": "Canada", "toronto": "Canada", "india": "India", "bangalore": "India", "israel": "Israel",
    "tel aviv": "Israel", "brazil": "Brazil", "mexico": "Mexico", "singapore": "Singapore", "australia": "Australia",
    "ukraine": "Ukraine", "turkey": "Turkey", "istanbul": "Turkey", "uae": "UAE", "dubai": "UAE",
}

# Consulted only when _COUNTRY_HINTS names nothing, so every location it already places keeps its country. Before
# 2026-12-06 these places had no country at all, so their jobs passed the Croatia check and were triaged and rated
# (Knapp's Austrian sites, Canonical's "Home based - Americas", Zscaler's Indian offices, "Cape Town ..., ZA").
_MORE_COUNTRY_HINTS = {
    # Croatian names of countries (as Croatian boards write them)
    "njemacka": "Germany", "nizozemska": "Netherlands", "slovenija": "Slovenia", "austrija": "Austria",
    "italija": "Italy", "srbija": "Serbia", "bosna i hercegovina": "Bosnia and Herzegovina", "bih": "Bosnia and Herzegovina",
    "madarska": "Hungary", "svicarska": "Switzerland", "irska": "Ireland", "engleska": "UK", "velika britanija": "UK",
    "ujedinjeno kraljevstvo": "UK", "francuska": "France", "spanjolska": "Spain", "poljska": "Poland", "ceska": "Czechia",
    "slovacka": "Slovakia", "rumunjska": "Romania", "bugarska": "Bulgaria", "grcka": "Greece", "svedska": "Sweden",
    "danska": "Denmark", "norveska": "Norway", "finska": "Finland", "crna gora": "Montenegro",
    "makedonija": "North Macedonia", "albanija": "Albania", "turska": "Turkey", "kanada": "Canada",
    "australija": "Australia", "indija": "India", "egipat": "Egypt", "maroko": "Morocco", "luksemburg": "Luxembourg",
    "belgija": "Belgium", "cipar": "Cyprus", "italia": "Italy", "brasil": "Brazil",
    # regions
    "americas": "Americas", "north america": "Americas", "south america": "Americas", "latin america": "Americas",
    "latam": "Americas", "apac": "APAC", "asia pacific": "APAC", "asia": "APAC", "africa": "Africa",
    "middle east": "Middle East", "mena": "Middle East",
    # Europe
    "luxembourg": "Luxembourg", "cyprus": "Cyprus", "nicosia": "Cyprus", "limassol": "Cyprus", "malta": "Malta",
    "valletta": "Malta", "iceland": "Iceland", "reykjavik": "Iceland", "albania": "Albania", "tirana": "Albania",
    "kosovo": "Kosovo", "pristina": "Kosovo", "moldova": "Moldova", "chisinau": "Moldova", "belarus": "Belarus",
    "minsk": "Belarus", "russia": "Russia", "moscow": "Russia", "kyiv": "Ukraine", "kiev": "Ukraine", "lviv": "Ukraine",
    "kharkiv": "Ukraine", "odesa": "Ukraine", "dnipro": "Ukraine", "armenia": "Armenia", "yerevan": "Armenia",
    "azerbaijan": "Azerbaijan", "baku": "Azerbaijan", "kazakhstan": "Kazakhstan", "almaty": "Kazakhstan",
    "uzbekistan": "Uzbekistan", "tashkent": "Uzbekistan", "tbilisi": "Georgia",
    "graz": "Austria", "linz": "Austria", "salzburg": "Austria", "innsbruck": "Austria", "klagenfurt": "Austria",
    "leoben": "Austria", "villach": "Austria", "steyr": "Austria", "wels": "Austria", "vorchdorf": "Austria",
    "dobl": "Austria", "zwaring": "Austria",
    "stuttgart": "Germany", "cologne": "Germany", "koln": "Germany", "dusseldorf": "Germany", "leipzig": "Germany",
    "dresden": "Germany", "nuremberg": "Germany", "nurnberg": "Germany", "hannover": "Germany", "hanover": "Germany",
    "bremen": "Germany", "karlsruhe": "Germany", "mannheim": "Germany", "bonn": "Germany", "dortmund": "Germany",
    "heidelberg": "Germany", "darmstadt": "Germany", "ingolstadt": "Germany", "wolfsburg": "Germany",
    "regensburg": "Germany",
    "geneva": "Switzerland", "geneve": "Switzerland", "basel": "Switzerland", "bern": "Switzerland",
    "lausanne": "Switzerland", "zug": "Switzerland", "lugano": "Switzerland",
    "rotterdam": "Netherlands", "eindhoven": "Netherlands", "utrecht": "Netherlands", "the hague": "Netherlands",
    "den haag": "Netherlands", "delft": "Netherlands", "groningen": "Netherlands",
    "antwerp": "Belgium", "antwerpen": "Belgium", "ghent": "Belgium", "gent": "Belgium", "leuven": "Belgium",
    "liege": "Belgium",
    "toulouse": "France", "marseille": "France", "lille": "France", "bordeaux": "France", "nantes": "France",
    "grenoble": "France", "sophia antipolis": "France", "strasbourg": "France", "montpellier": "France",
    "rennes": "France",
    "valencia": "Spain", "seville": "Spain", "sevilla": "Spain", "malaga": "Spain", "bilbao": "Spain",
    "alicante": "Spain", "zaragoza": "Spain", "palma": "Spain", "granada": "Spain",
    "braga": "Portugal", "coimbra": "Portugal", "aveiro": "Portugal", "faro": "Portugal", "algarve": "Portugal",
    "armacao de pera": "Portugal",
    "turin": "Italy", "torino": "Italy", "naples": "Italy", "napoli": "Italy", "bologna": "Italy", "florence": "Italy",
    "firenze": "Italy", "genoa": "Italy", "genova": "Italy", "venice": "Italy", "venezia": "Italy", "padova": "Italy",
    "padua": "Italy", "verona": "Italy", "trieste": "Italy", "milano": "Italy", "roma": "Italy", "bari": "Italy",
    "catania": "Italy", "palermo": "Italy", "udine": "Italy", "trento": "Italy", "bolzano": "Italy",
    "warszawa": "Poland", "wroclaw": "Poland", "gdansk": "Poland", "gdynia": "Poland", "poznan": "Poland",
    "lodz": "Poland", "katowice": "Poland", "szczecin": "Poland", "lublin": "Poland", "bialystok": "Poland",
    "rzeszow": "Poland",
    "brno": "Czechia", "ostrava": "Czechia", "praha": "Czechia", "plzen": "Czechia", "bratislava": "Slovakia",
    "kosice": "Slovakia", "zilina": "Slovakia", "debrecen": "Hungary", "szeged": "Hungary", "pecs": "Hungary",
    "gyor": "Hungary", "timisoara": "Romania", "iasi": "Romania", "brasov": "Romania", "sibiu": "Romania",
    "constanta": "Romania", "oradea": "Romania", "plovdiv": "Bulgaria", "varna": "Bulgaria", "burgas": "Bulgaria",
    "kragujevac": "Serbia", "subotica": "Serbia", "banja luka": "Bosnia and Herzegovina",
    "mostar": "Bosnia and Herzegovina", "tuzla": "Bosnia and Herzegovina", "zenica": "Bosnia and Herzegovina",
    "bihac": "Bosnia and Herzegovina", "podgorica": "Montenegro", "budva": "Montenegro", "bitola": "North Macedonia",
    "ohrid": "North Macedonia", "maribor": "Slovenia", "celje": "Slovenia", "kranj": "Slovenia", "koper": "Slovenia",
    "novo mesto": "Slovenia", "thessaloniki": "Greece", "riga": "Latvia", "vilnius": "Lithuania",
    "kaunas": "Lithuania", "tartu": "Estonia", "gothenburg": "Sweden", "goteborg": "Sweden", "malmo": "Sweden",
    "uppsala": "Sweden", "lund": "Sweden", "aarhus": "Denmark", "odense": "Denmark", "tampere": "Finland",
    "espoo": "Finland", "oulu": "Finland", "trondheim": "Norway", "stavanger": "Norway",
    "manchester": "UK", "edinburgh": "UK", "glasgow": "UK", "bristol": "UK", "leeds": "UK", "cambridge": "UK",
    "oxford": "UK", "belfast": "UK", "birmingham": "UK", "scotland": "UK", "wales": "UK", "cork": "Ireland",
    "galway": "Ireland", "limerick": "Ireland",
    # North America and Oceania
    "california": "USA", "texas": "USA", "florida": "USA", "new jersey": "USA", "colorado": "USA", "illinois": "USA",
    "massachusetts": "USA", "north carolina": "USA", "virginia": "USA", "ohio": "USA", "michigan": "USA",
    "pennsylvania": "USA", "arizona": "USA", "utah": "USA", "oregon": "USA", "minnesota": "USA",
    "los angeles": "USA", "atlanta": "USA", "miami": "USA", "denver": "USA", "dallas": "USA", "houston": "USA",
    "philadelphia": "USA", "jersey city": "USA", "san diego": "USA", "portland": "USA", "raleigh": "USA",
    "pittsburgh": "USA", "detroit": "USA", "phoenix": "USA", "nashville": "USA", "salt lake city": "USA",
    "vancouver": "Canada", "montreal": "Canada", "ottawa": "Canada", "calgary": "Canada", "sydney": "Australia",
    "melbourne": "Australia", "brisbane": "Australia", "adelaide": "Australia", "new zealand": "New Zealand",
    "auckland": "New Zealand", "wellington": "New Zealand",
    # Latin America and the Caribbean
    "argentina": "Argentina", "buenos aires": "Argentina", "colombia": "Colombia", "bogota": "Colombia",
    "medellin": "Colombia", "chile": "Chile", "santiago": "Chile", "peru": "Peru", "lima": "Peru",
    "venezuela": "Venezuela", "ecuador": "Ecuador", "quito": "Ecuador", "uruguay": "Uruguay", "montevideo": "Uruguay",
    "paraguay": "Paraguay", "asuncion": "Paraguay", "bolivia": "Bolivia", "costa rica": "Costa Rica",
    "escazu": "Costa Rica", "panama": "Panama", "guatemala": "Guatemala", "honduras": "Honduras",
    "el salvador": "El Salvador", "nicaragua": "Nicaragua", "dominican republic": "Dominican Republic",
    "santo domingo": "Dominican Republic", "jamaica": "Jamaica", "puerto rico": "Puerto Rico", "sao paulo": "Brazil",
    "rio de janeiro": "Brazil", "curitiba": "Brazil", "belo horizonte": "Brazil", "porto alegre": "Brazil",
    "florianopolis": "Brazil", "guadalajara": "Mexico", "monterrey": "Mexico", "cancun": "Mexico",
    # Asia
    "japan": "Japan", "tokyo": "Japan", "osaka": "Japan", "yokohama": "Japan", "kyoto": "Japan", "china": "China",
    "beijing": "China", "shanghai": "China", "shenzhen": "China", "guangzhou": "China", "hangzhou": "China",
    "chengdu": "China", "taiwan": "Taiwan", "taipei": "Taiwan", "hong kong": "Hong Kong", "korea": "South Korea",
    "seoul": "South Korea", "philippines": "Philippines", "manila": "Philippines", "cebu": "Philippines",
    "makati": "Philippines", "vietnam": "Vietnam", "hanoi": "Vietnam", "ho chi minh": "Vietnam",
    "thailand": "Thailand", "bangkok": "Thailand", "malaysia": "Malaysia", "kuala lumpur": "Malaysia",
    "penang": "Malaysia", "indonesia": "Indonesia", "jakarta": "Indonesia", "pakistan": "Pakistan",
    "karachi": "Pakistan", "lahore": "Pakistan", "islamabad": "Pakistan", "bangladesh": "Bangladesh",
    "dhaka": "Bangladesh", "sri lanka": "Sri Lanka", "colombo": "Sri Lanka", "nepal": "Nepal", "kathmandu": "Nepal",
    "pune": "India", "mumbai": "India", "gurugram": "India", "gurgaon": "India", "mohali": "India",
    "hyderabad": "India", "chennai": "India", "noida": "India", "kolkata": "India", "delhi": "India",
    "bengaluru": "India", "ahmedabad": "India", "jaipur": "India", "kochi": "India", "chandigarh": "India",
    "coimbatore": "India", "indore": "India",
    # Middle East and Africa
    "saudi arabia": "Saudi Arabia", "riyadh": "Saudi Arabia", "jeddah": "Saudi Arabia", "qatar": "Qatar",
    "doha": "Qatar", "kuwait": "Kuwait", "bahrain": "Bahrain", "oman": "Oman", "muscat": "Oman", "jordan": "Jordan",
    "amman": "Jordan", "lebanon": "Lebanon", "beirut": "Lebanon", "abu dhabi": "UAE", "egypt": "Egypt",
    "cairo": "Egypt", "south africa": "South Africa", "cape town": "South Africa", "johannesburg": "South Africa",
    "gauteng": "South Africa", "durban": "South Africa", "pretoria": "South Africa", "morocco": "Morocco",
    "casablanca": "Morocco", "rabat": "Morocco", "tunisia": "Tunisia", "tunis": "Tunisia", "algeria": "Algeria",
    "nigeria": "Nigeria", "lagos": "Nigeria", "kenya": "Kenya", "nairobi": "Kenya", "ghana": "Ghana",
    "accra": "Ghana", "ethiopia": "Ethiopia", "addis ababa": "Ethiopia", "uganda": "Uganda", "rwanda": "Rwanda",
    "kigali": "Rwanda",
    # Added 2026-12-22: places that left open jobs abroad with no country (so they passed the Croatia check)
    "united arab emirates": "UAE", "turkiye": "Turkey", "turkei": "Turkey", "izmir": "Turkey",
    "macedonia": "North Macedonia", "prishtina": "Kosovo", "benin": "Benin", "suriname": "Suriname",
    "rumanien": "Romania", "bukarest": "Romania", "osterreich": "Austria", "schweiz": "Switzerland",
    "deutscher standort": "Germany", "schweizer standort": "Switzerland", "osterreichischer standort": "Austria",
    "anif": "Austria", "raaba": "Austria", "amberg": "Germany", "bad neustadt": "Germany", "erfurt": "Germany",
    "esslingen": "Germany", "ludwigsburg": "Germany", "wallisellen": "Switzerland", "st. gallen": "Switzerland",
    "st gallen": "Switzerland", "halmstad": "Sweden", "sandefjord": "Norway", "vestfold": "Norway",
    "berkshire": "UK", "tenerife": "Spain", "emilia romagna": "Italy", "emilia-romagna": "Italy", "veneto": "Italy",
    "utica": "USA", "binghamton": "USA", "lee's summit": "USA", "st. louis": "USA", "st louis": "USA",
    "orlando": "USA", "boca raton": "USA", "washington, d.c.": "USA", "washington d.c.": "USA",
    "washington dc": "USA",
    "middle-east": "Middle East", "amer": "Americas", "eu": "EU", "global": "Worldwide",
}

# A trailing country code written in capitals after a comma ("Mohali, IND", "Gauteng, ZA", "Pag, HR"). Two-letter
# codes that are also US states or Canadian provinces naming an EU country (DE Delaware, MT Montana, NL, SK) or Canada
# (CA California) are left out: "Palo Alto, CA" must not read as Canada, nor "Dover, DE" as Germany.
_TRAILING_CODE = re.compile(r",\s*([A-Z]{2,3})\s*$")
_COUNTRY_CODES = {
    "HR": "Croatia", "HRV": "Croatia", "SI": "Slovenia", "SVN": "Slovenia", "RS": "Serbia", "SRB": "Serbia",
    "BA": "Bosnia and Herzegovina", "BIH": "Bosnia and Herzegovina", "ME": "Montenegro", "MNE": "Montenegro",
    "MK": "North Macedonia", "MKD": "North Macedonia", "HU": "Hungary", "HUN": "Hungary", "AT": "Austria",
    "AUT": "Austria", "DEU": "Germany", "CH": "Switzerland", "CHE": "Switzerland", "IT": "Italy",
    "ITA": "Italy", "FR": "France", "FRA": "France", "ES": "Spain", "ESP": "Spain", "PT": "Portugal", "PRT": "Portugal",
    "NLD": "Netherlands", "BE": "Belgium", "BEL": "Belgium", "IE": "Ireland", "IRL": "Ireland",
    "GB": "UK", "GBR": "UK", "UK": "UK", "PL": "Poland", "POL": "Poland", "CZ": "Czechia", "CZE": "Czechia",
    "SVK": "Slovakia", "RO": "Romania", "ROU": "Romania", "BG": "Bulgaria", "BGR": "Bulgaria",
    "GR": "Greece", "GRC": "Greece", "SE": "Sweden", "SWE": "Sweden", "DK": "Denmark", "DNK": "Denmark",
    "NO": "Norway", "NOR": "Norway", "FI": "Finland", "FIN": "Finland", "LU": "Luxembourg", "LUX": "Luxembourg",
    "CY": "Cyprus", "CYP": "Cyprus", "MLT": "Malta", "UA": "Ukraine", "UKR": "Ukraine", "KZ": "Kazakhstan",
    "KAZ": "Kazakhstan", "UAE": "UAE",
    "TR": "Turkey", "TUR": "Turkey", "IL": "Israel", "ISR": "Israel", "US": "USA", "USA": "USA",
    "CAN": "Canada", "MX": "Mexico", "MEX": "Mexico", "BR": "Brazil", "BRA": "Brazil", "AR": "Argentina",
    "ARG": "Argentina", "CO": "Colombia", "COL": "Colombia", "CL": "Chile", "CHL": "Chile", "PE": "Peru", "PER": "Peru",
    "CR": "Costa Rica", "CRI": "Costa Rica", "PA": "Panama", "PAN": "Panama", "DO": "Dominican Republic",
    "DOM": "Dominican Republic", "JM": "Jamaica", "JAM": "Jamaica", "IN": "India", "IND": "India", "JP": "Japan",
    "JPN": "Japan", "CN": "China", "CHN": "China", "TW": "Taiwan", "TWN": "Taiwan", "HK": "Hong Kong",
    "HKG": "Hong Kong", "KR": "South Korea", "KOR": "South Korea", "PH": "Philippines", "PHL": "Philippines",
    "VN": "Vietnam", "VNM": "Vietnam", "TH": "Thailand", "THA": "Thailand", "MY": "Malaysia", "MYS": "Malaysia",
    "SG": "Singapore", "SGP": "Singapore", "ID": "Indonesia", "IDN": "Indonesia", "PK": "Pakistan", "PAK": "Pakistan",
    "LK": "Sri Lanka", "LKA": "Sri Lanka", "AE": "UAE", "ARE": "UAE", "SA": "Saudi Arabia", "SAU": "Saudi Arabia",
    "EG": "Egypt", "EGY": "Egypt", "MA": "Morocco", "MAR": "Morocco", "ZA": "South Africa", "ZAF": "South Africa",
    "NG": "Nigeria", "NGA": "Nigeria", "KE": "Kenya", "KEN": "Kenya", "ET": "Ethiopia", "ETH": "Ethiopia",
    "AU": "Australia", "AUS": "Australia", "NZ": "New Zealand", "NZL": "New Zealand",
}
# Codes that alone are as likely a word or a US state ("IT", "IN" Indiana, "ME" Maine, "PA", "CO", "MA", "IL"...)
_BARE_AMBIGUOUS = {"IT", "IN", "ME", "ID", "AR", "PA", "CO", "MA", "IL", "PE", "SA", "DO", "MY", "NO"}

_REMOTE = re.compile(r"\b(remote|rad na daljinu|na daljinu|rad od kuce|work from home|wfh|fully remote|anywhere|distributed)\b", re.I)
_HYBRID = re.compile(r"\b(hybrid|hibrid\w*|djelomicno od kuce|kombinirano)\b", re.I)
_ONSITE = re.compile(r"\b(on-?site|onsite|na lokaciji|u uredu|in office|office-based|na licu mjesta)\b", re.I)


def detect_city(text: str | None) -> str | None:
    """First Croatian town mentioned in the text ('Zagreb - Rugvica' → 'Zagreb')."""
    if not text:
        return None
    t = strip_accents(text).lower()
    best: tuple[int, int, str] | None = None
    for key, name in HR_CITIES.items():
        m = re.search(rf"(?<![a-z]){re.escape(key)}(?![a-z])", t)
        if m and (best is None or (m.start(), -len(key)) < (best[0], best[1])):
            best = (m.start(), -len(key), name)
    return best[2] if best else None


def detect_cities(text: str | None) -> set[str]:
    """Every Croatian town mentioned ('Zagreb (Croatia), Rijeka (Croatia)' → {'Zagreb', 'Rijeka'})."""
    if not text:
        return set()
    t = strip_accents(text).lower()
    return {name for key, name in HR_CITIES.items() if re.search(rf"(?<![a-z]){re.escape(key)}(?![a-z])", t)}


def detect_country(text: str | None) -> str | None:
    """Country named in a location string. Croatia wins whenever a Croatian place is mentioned."""
    if not text:
        return None
    t = f" {strip_accents(text).lower()} "
    if "croatia" in t or "hrvatska" in t or "zupanij" in t or detect_city(text):  # zupanija: a Croatian county
        return "Croatia"
    for hints in (_COUNTRY_HINTS, _MORE_COUNTRY_HINTS):
        found = []
        for key, val in hints.items():
            k = key.strip(" ()")
            m = re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", t)
            if m:
                found.append((m.start(), val))
        if found:
            return min(found)[1]
    m = _TRAILING_CODE.search(text.strip())
    if m:
        return _COUNTRY_CODES.get(m.group(1))
    bare = text.strip()  # a location that is only a code: Atlantic Grupa's "HR", "BA", "SI"; be-terna's "AUT"
    return _COUNTRY_CODES.get(bare) if bare not in _BARE_AMBIGUOUS else None


def detect_remote(*texts: str | None) -> str:
    """Return remote | hybrid | onsite | unknown from titles/locations (descriptions are left to the LLM)."""
    blob = strip_accents(" ".join(t for t in texts if t)).lower()
    if not blob:
        return "unknown"
    if _HYBRID.search(blob):
        return "hybrid"
    if _REMOTE.search(blob):
        return "remote"
    if _ONSITE.search(blob):
        return "onsite"
    return "unknown"


def parse_location(text: str | None) -> tuple[str | None, str | None, str]:
    """('Zagreb, Zagreb, Croatia') → ('Zagreb', 'Croatia', 'unknown')."""
    return detect_city(text), detect_country(text), detect_remote(text)


EU_COUNTRIES = {
    "Croatia", "Slovenia", "Hungary", "Austria", "Germany", "Italy", "France", "Spain", "Portugal", "Netherlands",
    "Belgium", "Ireland", "Poland", "Czechia", "Slovakia", "Romania", "Bulgaria", "Greece", "Sweden", "Denmark",
    "Finland", "Estonia", "Latvia", "Lithuania", "Luxembourg", "Cyprus", "Malta", "EU",
}
# Countries detect_country gives that are regions, not one country ("Remote - EMEA" is "EU").
REGIONS = {"EU", "Worldwide", "Americas", "APAC", "Africa", "Middle East"}
