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

import httpx
from bs4 import BeautifulSoup
from mcp.server.fastmcp import FastMCP

URL = "https://provider.directory.dhs.pa.gov/ProviderSearch.aspx"
P = "ctl00$ContentPlaceHolder1$ctlSearchCriteria$"
GRID = "ctl00$ContentPlaceHolder1$ctlSearchResultsGrid$dgvResults$ctl01$"
NOTE = ("Listed = enrolled in PA Medical Assistance (Medicaid). The directory cannot filter by "
        "HealthChoices plan (MCO) or show who is accepting new patients: call the office or check "
        "the plan's own directory to confirm.")

MAX_RESULTS = 500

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
    (name, specialty, phone, street_address, city, state, zip, county) and the total match count.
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
