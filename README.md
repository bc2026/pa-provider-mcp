# pa-provider-mcp

An [MCP](https://modelcontextprotocol.io) server that searches the
[Pennsylvania DHS Medical Assistance provider directory](https://provider.directory.dhs.pa.gov/ProviderSearch.aspx),
so Claude and other MCP clients can find physicians enrolled in PA Medicaid by specialty and location.
Psychiatry is the default specialty.

## What it can and can't tell you

- **Can:** list physicians enrolled in PA Medical Assistance (Medicaid), with name, specialty,
  phone, address, city, ZIP and county.
- **Can't:** filter by HealthChoices plan (MCO) or say who is accepting new patients. The DHS
  directory has no plan filter. Confirm with the office, or with your plan's own provider directory.
- **Behavioral health is separate:** in PA HealthChoices, mental health care, psychiatry included, is
  managed by a county behavioral health plan (BH-MCO), not by your physical health plan. To check a
  psychiatrist's network, ask your county's BH-MCO; your Medicaid card or plan can tell you which.

## Tools

| Tool | What it does |
| --- | --- |
| `search_providers` | Search by `specialty` (default `Psychiatry`) plus a location (`zip_code`, `city` or `county`), or by provider name (`last_name`, `first_name`, `name_match`: exact / contains / phonetic). Follows result pages up to `max_results` (default 100). Returns the total match count and the rows. |
| `list_options` | Lists the specialties, counties and states the directory accepts. |

Searches match the exact ZIP code only, so search neighbouring ZIPs or the whole county for wider coverage.

## Install

Needs [uv](https://docs.astral.sh/uv/); it installs the Python dependencies on first run.

```sh
git clone https://github.com/bc2026/pa-provider-mcp
claude mcp add --scope user pa-provider-directory -- uv run --quiet --script /path/to/pa-provider-mcp/server.py
```

Other MCP clients: run `uv run --quiet --script server.py` as a stdio server.

## Notes

- This scrapes a public ASP.NET form, so it can break if the site changes. Please be gentle with it:
  every result page is one request.
- Not affiliated with the Pennsylvania Department of Human Services. Directory data is theirs, and
  their disclaimer applies: listing is not a guarantee of a provider's enrollment status.

## License

MIT
