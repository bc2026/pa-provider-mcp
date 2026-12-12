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

import html
import re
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
    return {"county": county.strip().removesuffix(" County").title(), "bh_mco": plan}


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
