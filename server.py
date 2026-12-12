# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.2,<2", "httpx>=0.27", "beautifulsoup4>=4.12"]
# ///
"""MCP server for the Pennsylvania DHS Medical Assistance provider directory.

The directory (https://provider.directory.dhs.pa.gov/ProviderSearch.aspx) lists providers enrolled in
PA Medical Assistance (Medicaid). It has no per-plan (MCO) filter: a listing means the provider is
enrolled with MA, not that they are in a given HealthChoices plan's network or taking new patients.
"""
from __future__ import annotations

import gzip
import html
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
from bs4 import BeautifulSoup
from mcp.server.fastmcp import FastMCP

URL = "https://provider.directory.dhs.pa.gov/ProviderSearch.aspx"
P = "ctl00$ContentPlaceHolder1$ctlSearchCriteria$"
GRID = "ctl00$ContentPlaceHolder1$ctlSearchResultsGrid$dgvResults$ctl01$"
NOTE = ("Listed = enrolled in PA Medical Assistance (Medicaid). The directory cannot filter by "
        "HealthChoices plan (MCO) or show who is accepting new patients. In HealthChoices, mental health "
        "care (psychiatry included) is covered by the county's behavioral health plan (bh_mco), not the "
        "physical health plan: confirm network status and new patients with that plan or the office.")

MAX_RESULTS = 500

# HealthChoices behavioral health MCO by county (per PA DHS).
_BH_MCO_COUNTIES = {
    "Community Behavioral Health (CBH)": "Philadelphia",
    "Community Care Behavioral Health Organization (CCBHO)": (
        "Adams, Allegheny, Berks, Blair, Bradford, Cameron, Carbon, Centre, Chester, Clarion, Clearfield, "
        "Clinton, Columbia, Delaware, Elk, Erie, Forest, Greene, Huntingdon, Jefferson, Juniata, Lackawanna, "
        "Luzerne, Lycoming, McKean, Mifflin, Montour, Monroe, Northumberland, Pike, Potter, Schuylkill, Snyder, "
        "Sullivan, Susquehanna, Tioga, Union, Warren, Wayne, Wyoming, York"),
    "Magellan Behavioral Health of Pennsylvania (MBH)": (
        "Bedford, Bucks, Cambria, Lehigh, Montgomery, Northampton, Somerset"),
    "PerformCare": "Cumberland, Dauphin, Franklin, Fulton, Lancaster, Lebanon, Perry",
    "Carelon Health of PA, Inc.": (
        "Armstrong, Beaver, Butler, Crawford, Fayette, Indiana, Lawrence, Mercer, Washington, Westmoreland, "
        "Venango"),
}
BH_MCO = {c.strip().lower(): plan for plan, cs in _BH_MCO_COUNTIES.items() for c in cs.split(",")}

# Community Behavioral Health (CBH), Philadelphia's BH-MCO: its public provider directory
# (https://cbhphilly.org/members/provider-directory/) is WordPress, with providers in the REST API.
CBH_API = "https://cbhphilly.org/wp-json/wp/v2/"
CBH_MEMBER_SERVICES = "1-888-545-2600"
CBH_TAXONOMIES = {   # REST filter name -> label in results
    "speciality": "specialties", "facility-type": "facility_types", "provider-type": "provider_types",
    "population-served": "serves", "languages-spoken": "languages", "service-type": "service_types",
    "clinical-area-of-expertise": "clinical_areas", "availability-option": "availability",
    "telehealth-option": "telehealth", "accessibility-option": "accessibility",
    "provider-gender": "gender", "race-ethnicity": "race_ethnicity",
}
_cbh_terms: dict[str, dict[int, str]] = {}
_cbh_coords: dict[int, tuple[float, float]] = {}


def _cbh_coords_for(c: httpx.Client) -> dict[int, tuple[float, float]]:
    """post_id -> (lat, lng), from the map markers embedded in the directory page."""
    if not _cbh_coords:
        page = c.get("https://cbhphilly.org/members/provider-directory/").text
        for m in re.finditer(r'"post_id":(\d+),.{0,80}?"coordinates":\{"lat":"(-?[\d.]+)","lng":"(-?[\d.]+)"', page):
            _cbh_coords[int(m.group(1))] = (float(m.group(2)), float(m.group(3)))
    return _cbh_coords


def _miles(a: tuple[float, float], b: tuple[float, float]) -> float:
    from math import asin, cos, radians, sin, sqrt
    la1, lo1, la2, lo2 = map(radians, (*a, *b))
    h = sin((la2 - la1) / 2) ** 2 + cos(la1) * cos(la2) * sin((lo2 - lo1) / 2) ** 2
    return 3958.8 * 2 * asin(sqrt(h))

mcp = FastMCP("pa-provider-directory")


def _form(soup: BeautifulSoup) -> dict[str, str]:
    """Every field the browser would post back, minus buttons."""
    data: dict[str, str] = {}
    for el in soup.select("form input"):
        name, typ = el.get("name"), (el.get("type") or "text").lower()
        if not name or typ in ("image", "submit", "button") or el.has_attr("disabled"):
            continue
        if typ in ("checkbox", "radio") and not el.has_attr("checked"):
            continue
        data[name] = el.get("value", "")
    for sel in soup.select("form select"):
        if not sel.get("name"):
            continue
        opt = sel.find("option", selected=True) or sel.find("option")
        data[sel["name"]] = opt.get("value", "") if opt else ""
    return data


def _options(soup: BeautifulSoup, field: str) -> dict[str, str]:
    sel = soup.find("select", attrs={"name": P + field})
    return {o.get_text(strip=True): o.get("value", "") for o in sel.find_all("option") if o.get("value")} if sel else {}


def _pick(options: dict[str, str], wanted: str, what: str) -> str:
    if not wanted:
        return ""
    w = wanted.strip().lower()
    for label, value in options.items():
        if w in (label.lower(), value.lower()):
            return value
    hits = [v for label, v in options.items() if w in label.lower()]
    if len(hits) == 1:
        return hits[0]
    raise ValueError(f"Unknown {what} {wanted!r}. Choices: {', '.join(options)}")


def _rows(soup: BeautifulSoup) -> list[dict[str, str]]:
    out = []
    for th in soup.find_all("th", string="NAME"):
        cols = [h.get_text(strip=True).lower().replace(" ", "_") for h in th.find_parent("tr").find_all("th")]
        for tr in th.find_parent("tr").find_next_siblings("tr"):
            tds = tr.find_all("td", recursive=False)
            if len(tds) != len(cols):
                continue
            out.append({c: td.get_text(" ", strip=True) for c, td in zip(cols, tds)})
    return out


def _total(soup: BeautifulSoup) -> int | None:
    el = soup.find(id=lambda i: i and i.endswith("lblRowCount"))
    txt = el.get_text(strip=True).replace(",", "") if el else ""
    return int(txt) if txt.isdigit() else None


@mcp.tool()
def behavioral_health_plan(county: str) -> dict:
    """Which HealthChoices behavioral health plan (BH-MCO) covers a Pennsylvania county.

    PA Medicaid members get mental health and substance use care, psychiatry included, through this plan,
    whatever their physical health plan is. Use it to know who to ask about a provider's network status.
    """
    key = county.strip().lower().removesuffix(" county").strip()
    plan = BH_MCO.get(key)
    if not plan:
        raise ValueError(f"Unknown Pennsylvania county {county!r}.")
    name = county.strip().removesuffix(" County").title()
    return {"county": name, "bh_mco": plan, **BH_MCO_DIRECTORY[plan](name)}


# How to find in-network providers for each BH-MCO. Only CBH and CCBHO have a public data source this
# server can search; the others' directories are web apps without a public API.
_MAGELLAN_PHONES = {"Bucks": "1-877-769-9784", "Cambria": "1-800-424-0485", "Lehigh": "1-866-238-2311",
                    "Montgomery": "1-877-769-9782", "Northampton": "1-866-238-2312"}
BH_MCO_DIRECTORY = {
    "Community Behavioral Health (CBH)": lambda c: {
        "search_with": "cbh_search_providers", "member_services": CBH_MEMBER_SERVICES,
        "directory": "https://cbhphilly.org/members/provider-directory/"},
    "Community Care Behavioral Health Organization (CCBHO)": lambda c: {
        "search_with": "ccbh_search_providers", "directory": "https://members.ccbh.com/"},
    "Magellan Behavioral Health of Pennsylvania (MBH)": lambda c: {
        "search_with": None, "directory": "https://magellanofpa.com/provider-search",
        **({"member_services": _MAGELLAN_PHONES[c]} if c in _MAGELLAN_PHONES else {})},
    "PerformCare": lambda c: {"search_with": "performcare_search_providers",
                              "directory": "https://pa.performcare.org/members/find-a-provider"},
    "Carelon Health of PA, Inc.": lambda c: {"search_with": None, "directory": "https://pa.carelon.com/"},
}


def _http() -> httpx.Client:
    return httpx.Client(timeout=60, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (pa-provider-mcp)"})


def _cbh_terms_for(c: httpx.Client, tax: str) -> dict[int, str]:
    if tax not in _cbh_terms:
        terms, page = {}, 1
        while True:
            r = c.get(CBH_API + tax, params={"per_page": 100, "page": page, "_fields": "id,name"})
            r.raise_for_status()
            terms.update({t["id"]: html.unescape(t["name"]) for t in r.json()})
            if page >= int(r.headers.get("X-WP-TotalPages", 1)):
                break
            page += 1
        _cbh_terms[tax] = terms
    return _cbh_terms[tax]


def _cbh_term_id(c: httpx.Client, tax: str, wanted: str) -> int:
    terms = _cbh_terms_for(c, tax)
    w = wanted.strip().lower()
    exact = [i for i, n in terms.items() if n.lower() == w]
    hits = exact or [i for i, n in terms.items() if w in n.lower()]
    if len(hits) != 1:
        raise ValueError(f"{'Ambiguous' if hits else 'Unknown'} {tax} {wanted!r}. Choices: {', '.join(terms.values())}")
    return hits[0]


def _cbh_contact(c: httpx.Client, url: str) -> dict[str, str]:
    """Phone and website from a provider's page (the REST API doesn't carry them)."""
    try:
        page = c.get(url).text
    except httpx.HTTPError:
        return {}
    out = {}
    body = page[page.find("View Map in Google"):]
    m = re.search(r"\(?\b(\d{3})\)?[-. ]?(\d{3})-(\d{4})\b", re.sub(r"<[^>]+>", " ", body[:3000]))
    if m:
        out["phone"] = "-".join(m.groups())
    m = re.search(r'<a href="([^"]+)"[^>]*>\s*Visit Website', body)
    if m:
        out["website"] = html.unescape(m.group(1))
    return out


@mcp.tool()
def cbh_search_providers(
    specialty: str = "Psychiatry",
    facility_type: str = "",
    accepting_new_patients: bool | None = None,
    telehealth: bool | None = None,
    serves: str = "",
    language: str = "",
    zip_codes: str = "",
    keyword: str = "",
    near_lat: float | None = None,
    near_lng: float | None = None,
    radius_miles: float = 5.0,
    include_contact: bool = True,
    max_results: int = 25,
) -> dict:
    """Search Community Behavioral Health (CBH), Philadelphia Medicaid's behavioral health plan.

    Every result is in CBH's network, so for a Philadelphia Medicaid member it takes their coverage for
    mental health and substance use care. Filters (all optional, combined with AND): specialty (e.g.
    Psychiatry, Licensed Clinical Social Workers (LCSW)); facility_type (e.g. "Mental Health Outpatient
    Clinics (MHOP)", where most psychiatry is delivered; pass specialty="" with it); accepting_new_patients;
    telehealth; serves ("Adults" or "Children/Adolescents"); language; zip_codes (comma-separated, matched
    against the address); keyword (free text). near_lat/near_lng with radius_miles keeps providers within
    that straight-line distance and sorts nearest first, adding miles; in the city a 20-minute drive is
    roughly 4-5 straight-line miles. Call cbh_filter_options for all values. include_contact
    fetches each result's page for phone and website (one request per result).
    """
    max_results = max(1, min(max_results, 100))
    with _http() as c:
        params: dict[str, object] = {"per_page": 100, "_fields": "id,title,link,content," + ",".join(CBH_TAXONOMIES)}
        for tax, value in (("speciality", specialty), ("facility-type", facility_type),
                           ("population-served", serves), ("languages-spoken", language)):
            if value:
                params[tax] = _cbh_term_id(c, tax, value)
        for tax, label, flag in (("availability-option", "Accepting New Patients", accepting_new_patients),
                                 ("telehealth-option", "Telehealth Available", telehealth)):
            if flag is not None:
                params[tax if flag else tax + "_exclude"] = _cbh_term_id(c, tax, label)
        if keyword:
            params["search"] = keyword
        zips = {z.strip()[:5] for z in zip_codes.split(",") if z.strip()}
        here = (near_lat, near_lng) if near_lat is not None and near_lng is not None else None
        coords = _cbh_coords_for(c) if here else {}
        rows, page = [], 1
        while True:
            r = c.get(CBH_API + "provider", params={**params, "page": page})
            r.raise_for_status()
            for p in r.json():
                addr = html.unescape(re.sub(r"<[^>]+>", " ", p["content"]["rendered"])).split()
                addr = " ".join(addr)
                z = re.search(r"\b(\d{5})(?:-\d{4})?\s*$", addr)
                if zips and not (z and z.group(1) in zips):
                    continue
                row = {"name": html.unescape(p["title"]["rendered"]), "address": addr, "link": p["link"]}
                if here:
                    if p["id"] not in coords:
                        continue
                    row["miles"] = round(_miles(here, coords[p["id"]]), 1)
                    if row["miles"] > radius_miles:
                        continue
                for tax, label in CBH_TAXONOMIES.items():
                    names = [_cbh_terms_for(c, tax).get(i, str(i)) for i in p.get(tax, [])]
                    if tax == "availability-option":
                        row["accepting_new_patients"] = "Accepting New Patients" in names
                    elif tax == "telehealth-option":
                        row["telehealth"] = bool(names)
                    elif tax == "accessibility-option":
                        row["wheelchair_accessible"] = bool(names)
                    elif names:
                        row[label] = names
                rows.append(row)
            if page >= int(r.headers.get("X-WP-TotalPages", 1)):
                break
            page += 1
        if here:
            rows.sort(key=lambda x: x["miles"])
        total, rows = len(rows), rows[:max_results]
        if include_contact and rows:
            with ThreadPoolExecutor(6) as ex:
                for row, contact in zip(rows, ex.map(lambda x: _cbh_contact(c, x["link"]), rows)):
                    row.update(contact)
    return {"total": total, "returned": len(rows), "results": rows,
            "note": f"All results are in CBH's network. Directory data can lag: confirm with the provider, "
                    f"or CBH Member Services at {CBH_MEMBER_SERVICES} (24/7)."}


# Community Care Behavioral Health Organization (CCBHO): public CMS Provider Directory API (Da Vinci
# Plan-Net, FHIR bulk export), https://www.ccbh.com/for-developers. The export is ~160 MB, so it is
# streamed once into a small local index and refreshed weekly.
CCBH_FHIR = "https://www.ccbh.com/mcofhir-api"
CCBH_INDEX_DAYS = 7
CCBH_ROLE_GROUPS = {   # Plan-Net PractitionerRole code text -> group
    "psychiatry": {"MD/DO", "Physician", "CRNP"},
    "therapy": {"Licensed Professional Counselor", "Licensed Clinical Social Worker", "Licensed Social Worker",
                "Licensed Associate Professional Counselor", "Licensed Marriage and Family Therapist",
                "Licensed Associate Marriage and Family Therapist", "Therapist", "Mental Health/Substance Abuse"},
    "psychology": {"Psychologist"},
}
_ccbh: dict | None = None


def _cache_dir() -> "Path":
    from pathlib import Path
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    d = Path(base) / "pa-provider-mcp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ccbh_stream(c: httpx.Client, rtype: str):
    """Yield the resources of one type from the bulk export."""
    r = c.get(f"{CCBH_FHIR}/$export", params={"_type": rtype})
    r.raise_for_status()
    status = r.headers.get("Content-Location")
    for _ in range(60):
        s = c.get(status)
        if s.status_code == 200:
            break
        time.sleep(5)
    s.raise_for_status()
    for out in s.json().get("output", []):
        with c.stream("GET", out["url"], timeout=600) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if line.strip():
                    yield json.loads(line)


def _ccbh_build() -> dict:
    with httpx.Client(timeout=120, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (pa-provider-mcp)"}) as c:
        counties: dict[str, list[str]] = {}
        for p in _ccbh_stream(c, "InsurancePlan"):
            m = re.match(r"Health Choices (.+?) County$", p.get("name", ""))
            if m:
                counties[m.group(1).lower()] = [n["reference"].split("/")[1] for n in p.get("network", [])
                                                if not n["reference"].split("/")[1].startswith("NWNP")]
        hc_networks = {n for ns in counties.values() for n in ns}
        locs = {}
        for l in _ccbh_stream(c, "Location"):
            a, pos = l.get("address") or {}, l.get("position") or {}
            phone = next((t["value"] for t in l.get("telecom", []) if t.get("system") == "phone"), "")
            locs[l["id"]] = [", ".join([*a.get("line", []), a.get("city", ""), f'{a.get("state", "")} {a.get("postalCode", "")}'.strip()]),
                             (a.get("district") or "").lower(), (a.get("postalCode") or "")[:5],
                             pos.get("latitude"), pos.get("longitude"), phone, l.get("name", "")]
        roles = []
        for r in _ccbh_stream(c, "PractitionerRole"):
            nets = [e["valueReference"]["reference"].split("/")[1] for e in r.get("extension", [])
                    if e["url"].endswith("network-reference")]
            nets = [n for n in nets if n in hc_networks]
            if not nets or r.get("active") is False:
                continue
            phone = next((t["value"] for t in r.get("telecom", []) if t.get("system") == "phone"), "")
            roles.append([(r.get("practitioner") or {}).get("display", ""), (r.get("organization") or {}).get("display", ""),
                          (r.get("code") or [{}])[0].get("text", ""), (r.get("specialty") or [{}])[0].get("text", ""),
                          [x["reference"].split("/")[1] for x in r.get("location", [])], phone, nets])
    used = {lid for r in roles for lid in r[4]}
    return {"built": time.time(), "counties": counties, "locations": {k: v for k, v in locs.items() if k in used},
            "roles": roles}


def _ccbh_index(refresh: bool = False) -> dict:
    global _ccbh
    path = _cache_dir() / "ccbh-index.json.gz"
    if not refresh and _ccbh and time.time() - _ccbh["built"] < CCBH_INDEX_DAYS * 86400:
        return _ccbh
    if not refresh and path.exists() and time.time() - path.stat().st_mtime < CCBH_INDEX_DAYS * 86400:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            _ccbh = json.load(f)
        return _ccbh
    _ccbh = _ccbh_build()
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(_ccbh, f)
    tmp.replace(path)
    return _ccbh


def _fmt_phone(p: str) -> str:
    d = re.sub(r"\D", "", p)[-10:]
    return f"{d[:3]}-{d[3:6]}-{d[6:]}" if len(d) == 10 else p


@mcp.tool()
def ccbh_search_providers(
    county: str,
    provider_type: str = "psychiatry",
    name: str = "",
    zip_codes: str = "",
    near_lat: float | None = None,
    near_lng: float | None = None,
    radius_miles: float = 10.0,
    max_results: int = 25,
) -> dict:
    """Search Community Care Behavioral Health (CCBHO), the HealthChoices behavioral health plan for 41
    Pennsylvania counties (see behavioral_health_plan). Returns practitioners in the county's in-network
    HealthChoices network, from CCBHO's public CMS Provider Directory API.

    county: the member's county (sets the network). provider_type: psychiatry (psychiatrists, physicians,
    psychiatric nurse practitioners), therapy (LPC, LCSW, LSW, LMFT and clinic outpatient staff), psychology,
    or any. name: part of a practitioner or practice name. zip_codes: comma-separated. near_lat/near_lng with
    radius_miles: keep providers within that straight-line distance, nearest first.
    The first call downloads CCBHO's directory (about a minute); it is cached for a week.
    The API does not say who is accepting new patients: call the office or CCBHO member services.
    """
    key = county.strip().lower().removesuffix(" county").strip()
    idx = _ccbh_index()
    if key not in idx["counties"]:
        raise ValueError(f"CCBHO has no HealthChoices network for {county!r}. "
                         f"Its counties: {', '.join(sorted(c.title() for c in idx['counties']))}")
    nets = set(idx["counties"][key])
    group = provider_type.strip().lower()
    if group not in (*CCBH_ROLE_GROUPS, "any"):
        raise ValueError(f"provider_type must be one of {', '.join([*CCBH_ROLE_GROUPS, 'any'])}")
    zips = {z.strip()[:5] for z in zip_codes.split(",") if z.strip()}
    here = (near_lat, near_lng) if near_lat is not None and near_lng is not None else None
    want = name.strip().lower()
    rows, seen = [], set()
    for pname, org, code, spec, lids, phone, rnets in idx["roles"]:
        if not nets.intersection(rnets):
            continue
        if group != "any" and code not in CCBH_ROLE_GROUPS[group] and not (group == "psychiatry" and "Psychiatr" in spec):
            continue
        if want and want not in pname.lower() and want not in org.lower():
            continue
        for lid in lids:
            loc = idx["locations"].get(lid)
            if not loc:
                continue
            addr, lcounty, lzip, lat, lng, lphone, lname = loc
            if zips and lzip not in zips:
                continue
            row = {"name": pname, "practice": org, "type": code, "specialty": spec, "address": addr,
                   "county": lcounty.title(), "phone": _fmt_phone(phone or lphone)}
            if here:
                if lat is None or lng is None:
                    continue
                row["miles"] = round(_miles(here, (lat, lng)), 1)
                if row["miles"] > radius_miles:
                    continue
            k = (pname, org, addr)
            if k not in seen:
                seen.add(k)
                rows.append(row)
    rows.sort(key=lambda r: (r.get("miles", 0), r["practice"], r["name"]))
    max_results = max(1, min(max_results, 200))
    out = {"total": len(rows), "returned": min(len(rows), max_results), "results": rows[:max_results],
           "note": "In CCBHO's HealthChoices network for this county per its CMS Provider Directory API. "
                   "It does not show who is accepting new patients: confirm with the office or CCBHO member services.",
           "index_built": time.strftime("%Y-%m-%d", time.localtime(idx["built"]))}
    plan = BH_MCO.get(key)
    if plan and "CCBHO" not in plan:
        out["warning"] = f"PA DHS lists {county.strip().title()} County's behavioral health plan as {plan}, not CCBHO."
    return out


@mcp.tool()
def ccbh_refresh_index() -> dict:
    """Re-download CCBHO's provider directory now instead of waiting for the weekly refresh."""
    idx = _ccbh_index(refresh=True)
    return {"roles": len(idx["roles"]), "locations": len(idx["locations"]), "counties": len(idx["counties"])}


# PerformCare (AmeriHealth Caritas): public CMS Provider Directory API, FHIR Plan-Net, plan code 6100.
# The same HealthSparq data behind PerformCare's own directory. Small enough to download whole (~1 minute)
# into a local index, refreshed weekly.
PC_FHIR = "https://api-ext.amerihealthcaritas.com/6100/provider-api"
PC_QUALS = {
    "psychiatry": {"MD", "DO", "CRNP", "PMHNP", "PMHNP-BC", "NP", "FNP", "DNP", "APRN"},
    "psychology": {"PSYD", "PHD", "CP", "PSY", "PSYG", "PSDY", "PSG"},
    "therapy": {"LPC", "LCSW", "LSW", "SW", "MSW", "MFT", "LMFT", "MA", "MS", "PC", "MT", "MT-BC", "MTBC"},
}
PC_SPECIALTY_GROUP = {
    "Psychiatry & Neurology": "psychiatry", "Psychiatric Nurse Practitioner": "psychiatry",
    "Pediatric Psychiatry": "psychiatry", "Nurse Practitioner": "psychiatry", "Certified Nurse Practitioner": "psychiatry",
    "Psychology": "psychology", "Neuropsychology": "psychology",
    "Licensed Professional Counselor": "therapy", "Licensed Clinical Social Worker": "therapy",
    "Social Worker": "therapy", "Marriage & Family Therapy": "therapy", "Music Therapy": "therapy",
}
_pc: dict | None = None


def _pc_fetch(c: httpx.Client, rtype: str) -> list[dict]:
    out, off = [], 0
    while True:
        j = c.get(f"{PC_FHIR}/{rtype}", params={"_count": 200, "_getpagesoffset": off}).json()
        page = [e["resource"] for e in j.get("entry", [])]
        out += page
        if not page or not any(l.get("relation") == "next" for l in j.get("link", [])):
            return out
        off += len(page)


def _pc_point(addr: dict) -> tuple[float, float] | tuple[None, None]:
    # The API's Location.position has latitude and longitude swapped; the address text has them right.
    m = re.search(r"latitude=(-?[\d.]+), longitude=(-?[\d.]+)", addr.get("text", ""))
    return (float(m.group(1)), float(m.group(2))) if m else (None, None)


def _pc_addr(addr: dict) -> tuple[str, str, str]:
    line = re.sub(r"\b(\d+)(St|Nd|Rd|Th)\b", lambda m: m.group(1) + m.group(2).lower(),
                  ", ".join(x for x in addr.get("line", []) if x).title())
    city = (addr.get("city") or "").title()
    return f"{line}, {city}, {addr.get('state', '')} {addr.get('postalCode', '')}".strip(), \
        (addr.get("district") or "").lower(), (addr.get("postalCode") or "")[:5]


def _pc_phone(telecom: list) -> str:
    return _fmt_phone(next((t["value"] for t in telecom or [] if t.get("system") == "phone"), ""))


def _pc_build() -> dict:
    with httpx.Client(timeout=120, headers={"Accept": "application/fhir+json", "User-Agent": "Mozilla/5.0 (pa-provider-mcp)"}) as c:
        plans = _pc_fetch(c, "InsurancePlan")
        counties = {}
        for p in plans:
            nets = [n["reference"].split("/")[1] for n in p.get("network", [])]
            for county in p.get("name", "").split("/"):
                counties[county.strip().lower()] = nets
        locs = {}
        for l in _pc_fetch(c, "Location"):
            a = l.get("address") or {}
            addr, county, z = _pc_addr(a)
            locs[l["id"]] = [addr, county, z, *_pc_point(a), _pc_phone(l.get("telecom")), l.get("name", "")]
        pracs = {}
        for p in _pc_fetch(c, "Practitioner"):
            n = (p.get("name") or [{}])[0]
            name = ", ".join(x.title() for x in [n.get("family", ""), " ".join(n.get("given", []))] if x) or n.get("text", "")
            quals = [q["code"]["coding"][0]["code"] for q in p.get("qualification", []) if q.get("code", {}).get("coding")]
            langs = [x["coding"][0].get("display", "") for x in p.get("communication", []) if x.get("coding")]
            pracs[p["id"]] = [name, quals, langs, p.get("gender", ""), _pc_phone(p.get("telecom"))]
        orgs = {o["id"]: o.get("name", "") for o in _pc_fetch(c, "Organization")}
        people = []
        for r in _pc_fetch(c, "PractitionerRole"):
            pid = (r.get("practitioner") or {}).get("reference", "").split("/")[-1]
            if pid not in pracs or r.get("active") is False:
                continue
            name, quals, langs, gender, pphone = pracs[pid]
            specs = sorted({s.get("text") or s["coding"][0].get("display", "") for s in r.get("specialty", [])})
            group = next((g for g, qs in PC_QUALS.items() if qs.intersection(q.upper() for q in quals)), None) \
                or next((PC_SPECIALTY_GROUP[s] for s in specs if s in PC_SPECIALTY_GROUP), "other")
            nets = [e["valueReference"]["reference"].split("/")[1] for e in r.get("extension", [])
                    if e["url"].endswith("network-reference")]
            people.append([name, "/".join(quals), [s for s in specs if s != "Psychiatry" or len(specs) == 1], group,
                           langs, gender, [x["reference"].split("/")[1] for x in r.get("location", [])],
                           _pc_phone(r.get("telecom")) or pphone, nets])
        clinics = []
        for a in _pc_fetch(c, "OrganizationAffiliation"):
            if a.get("active") is False:
                continue
            oid = ((a.get("participatingOrganization") or a.get("organization") or {}).get("reference", "")).split("/")[-1]
            specs = sorted({s.get("text") or s["coding"][0].get("display", "") for s in a.get("specialty", [])})
            clinics.append([orgs.get(oid, ""), specs, [x["reference"].split("/")[1] for x in a.get("location", [])],
                            [n["reference"].split("/")[1] for n in a.get("network", [])]])
    return {"built": time.time(), "counties": counties, "locations": locs, "people": people, "clinics": clinics}


def _pc_index(refresh: bool = False) -> dict:
    global _pc
    path = _cache_dir() / "performcare-index.json.gz"
    if not refresh and _pc and time.time() - _pc["built"] < CCBH_INDEX_DAYS * 86400:
        return _pc
    if not refresh and path.exists() and time.time() - path.stat().st_mtime < CCBH_INDEX_DAYS * 86400:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            _pc = json.load(f)
        return _pc
    _pc = _pc_build()
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(_pc, f)
    tmp.replace(path)
    return _pc


@mcp.tool()
def performcare_search_providers(
    county: str,
    provider_type: str = "psychiatry",
    name: str = "",
    specialty: str = "",
    language: str = "",
    zip_codes: str = "",
    near_lat: float | None = None,
    near_lng: float | None = None,
    radius_miles: float = 10.0,
    max_results: int = 25,
) -> dict:
    """Search PerformCare, the HealthChoices behavioral health plan for Cumberland, Dauphin, Franklin, Fulton,
    Lancaster, Lebanon and Perry counties. Returns in-network providers for the county, from PerformCare's
    public CMS Provider Directory API (the data behind its own directory).

    provider_type: psychiatry (psychiatrists and psychiatric nurse practitioners), therapy (LPC, LCSW, LMFT
    and similar), psychology, clinic (mental health clinics, D&A programs, groups and other facilities), or
    any. specialty: part of a specialty name (e.g. "Mental Health Clinic", "Pediatric Psychiatry").
    language: e.g. Spanish. near_lat/near_lng with radius_miles: nearest first.
    The first call downloads the directory (about a minute); it is cached for a week.
    The API does not say who is accepting new patients: call the office or PerformCare member services.
    """
    key = county.strip().lower().removesuffix(" county").strip()
    idx = _pc_index()
    if key not in idx["counties"]:
        raise ValueError(f"PerformCare has no network for {county!r}. Its counties: "
                         f"{', '.join(sorted(c.title() for c in idx['counties']))}")
    nets = set(idx["counties"][key])
    group = provider_type.strip().lower()
    if group not in ("psychiatry", "therapy", "psychology", "clinic", "any"):
        raise ValueError("provider_type must be psychiatry, therapy, psychology, clinic or any")
    zips = {z.strip()[:5] for z in zip_codes.split(",") if z.strip()}
    here = (near_lat, near_lng) if near_lat is not None and near_lng is not None else None
    want, spec_want, lang_want = name.strip().lower(), specialty.strip().lower(), language.strip().lower()

    def place(lid: str) -> dict | None:
        loc = idx["locations"].get(lid)
        if not loc:
            return None
        addr, lcounty, lzip, lat, lng, lphone, lname = loc
        if zips and lzip not in zips:
            return None
        row = {"address": addr, "county": lcounty.title(), "location_name": lname.title(), "_phone": lphone}
        if here:
            if lat is None:
                return None
            row["miles"] = round(_miles(here, (lat, lng)), 1)
            if row["miles"] > radius_miles:
                return None
        return row

    rows, seen = [], set()
    if group != "clinic":
        for pname, creds, specs, pgroup, langs, gender, lids, phone, rnets in idx["people"]:
            if not nets.intersection(rnets) or (group != "any" and pgroup != group):
                continue
            if want and want not in pname.lower():
                continue
            if spec_want and not any(spec_want in s.lower() for s in specs):
                continue
            if lang_want and not any(lang_want in l.lower() for l in langs):
                continue
            for lid in lids:
                p = place(lid)
                if p and (pname, p["address"]) not in seen:
                    seen.add((pname, p["address"]))
                    rows.append({"name": pname, "credentials": creds, "type": pgroup, "specialties": specs,
                                 "languages": langs, "phone": phone or p.pop("_phone"), **p})
    if group in ("clinic", "any"):
        for oname, specs, lids, rnets in idx["clinics"]:
            if not nets.intersection(rnets) or (want and want not in oname.lower()):
                continue
            if spec_want and not any(spec_want in s.lower() for s in specs):
                continue
            for lid in lids:
                p = place(lid)
                if p and (oname, p["address"]) not in seen:
                    seen.add((oname, p["address"]))
                    rows.append({"name": oname.title(), "type": "clinic", "specialties": specs,
                                 "phone": p.pop("_phone"), **p})
    for r in rows:
        r.pop("_phone", None)
    rows.sort(key=lambda r: (r.get("miles", 0), r["name"]))
    max_results = max(1, min(max_results, 200))
    out = {"total": len(rows), "returned": min(len(rows), max_results), "results": rows[:max_results],
           "note": "In PerformCare's network for this county per its CMS Provider Directory API. It does not "
                   "show who is accepting new patients: confirm with the office or PerformCare member services.",
           "index_built": time.strftime("%Y-%m-%d", time.localtime(idx["built"]))}
    plan = BH_MCO.get(key)
    if plan and plan != "PerformCare":
        out["warning"] = f"PA DHS lists {county.strip().title()} County's behavioral health plan as {plan}, not PerformCare."
    return out


@mcp.tool()
def performcare_refresh_index() -> dict:
    """Re-download PerformCare's provider directory now instead of waiting for the weekly refresh."""
    idx = _pc_index(refresh=True)
    return {"people": len(idx["people"]), "clinics": len(idx["clinics"]), "locations": len(idx["locations"]),
            "counties": sorted(idx["counties"])}


@mcp.tool()
def cbh_filter_options() -> dict:
    """Values accepted by cbh_search_providers filters (specialties, facility types, languages and more)."""
    with _http() as c:
        return {CBH_TAXONOMIES[t]: list(_cbh_terms_for(c, t).values()) for t in
                ("speciality", "facility-type", "population-served", "languages-spoken", "provider-type",
                 "service-type", "clinical-area-of-expertise")}


@mcp.tool()
def list_options() -> dict:
    """List the specialties, counties and states the directory accepts."""
    with httpx.Client(timeout=30, follow_redirects=True) as c:
        soup = BeautifulSoup(c.get(URL).text, "html.parser")
    return {k: list(_options(soup, f)) for k, f in
            (("specialties", "ddlSpecialty"), ("counties", "ddlCounty"), ("states", "ddlState"))}


@mcp.tool()
def search_providers(
    specialty: str = "Psychiatry",
    zip_code: str = "",
    city: str = "",
    county: str = "",
    state: str = "PA",
    last_name: str = "",
    first_name: str = "",
    name_match: str = "contains",
    max_results: int = 100,
) -> dict:
    """Search PA Medical Assistance (Medicaid) enrolled physicians.

    Give a specialty (default Psychiatry) plus at least one location field (zip_code, city or county),
    or a provider name. name_match: exact, contains or phonetic. Returns up to max_results rows
    (name, specialty, phone, street_address, city, state, zip, county, and for PA counties bh_mco: the
    behavioral health plan to ask about network status) and the total match count.
    """
    max_results = max(1, min(max_results, MAX_RESULTS))   # each 100 rows is one request to the DHS site
    with httpx.Client(timeout=60, follow_redirects=True,
                      headers={"User-Agent": "Mozilla/5.0 (pa-provider-mcp)"}) as c:
        soup = BeautifulSoup(c.get(URL).text, "html.parser")
        data = _form(soup)
        data.update({
            P + "ddlTypeOfProvider": "31",
            P + "ddlSpecialty": _pick(_options(soup, "ddlSpecialty"), specialty, "specialty"),
            P + "ddlState": _pick(_options(soup, "ddlState"), state, "state"),
            P + "ddlCounty": _pick(_options(soup, "ddlCounty"), county, "county"),
            P + "txtCity": city, P + "txtZipCode": zip_code,
            P + "txtProviderNameLast": last_name, P + "txtProviderNameFirst": first_name,
            P + "ddlExactlyMatches": {"exact": "E", "contains": "C", "phonetic": "S"}.get(name_match.lower(), "C"),
            P + "ddlResultsToDisplay": "100",
            P + "Buttons1$ibSearch.x": "10", P + "Buttons1$ibSearch.y": "10",
        })
        soup = BeautifulSoup(c.post(URL, data=data).text, "html.parser")
        total = _total(soup)
        rows = _rows(soup)
        while len(rows) < max_results:
            nxt = soup.find("input", attrs={"name": GRID + "btnPagerTemplateNext"})
            if not nxt or nxt.has_attr("disabled"):
                break
            data = _form(soup)
            data.update({GRID + "btnPagerTemplateNext.x": "5", GRID + "btnPagerTemplateNext.y": "5"})
            soup = BeautifulSoup(c.post(URL, data=data).text, "html.parser")
            page = _rows(soup)
            if not page:
                break
            rows += page
    for r in rows:
        if r.get("state") == "PA" and r.get("county", "").lower() in BH_MCO:
            r["bh_mco"] = BH_MCO[r["county"].lower()]
    if not rows:
        err = soup.find(class_=lambda k: k and "error" in k.lower())
        return {"total": 0, "results": [], "message": err.get_text(" ", strip=True) if err else
                "No matches. The directory needs values in at least two sections (e.g. specialty + location).",
                "note": NOTE}
    return {"total": total if total is not None else len(rows), "returned": min(len(rows), max_results),
            "results": rows[:max_results], "note": NOTE}


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(prog="pa-provider-mcp", description=__doc__.splitlines()[0])
    ap.add_argument("--transport", choices=["stdio", "http"], default="stdio",
                    help="stdio (default) for local clients; http to serve Streamable HTTP at /mcp")
    ap.add_argument("--host", default="127.0.0.1", help="HTTP bind address (use 0.0.0.0 in a container)")
    ap.add_argument("--port", type=int, default=int(__import__("os").environ.get("PORT", 8000)))
    args = ap.parse_args()
    if args.transport == "http":
        mcp.settings.host, mcp.settings.port = args.host, args.port
        mcp.settings.stateless_http = True   # no per-client session state: fine behind a load balancer
        mcp.run(transport="streamable-http")
    else:
        mcp.run()


if __name__ == "__main__":
    main()
