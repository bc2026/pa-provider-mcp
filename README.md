# pa-provider-mcp

An [MCP](https://modelcontextprotocol.io) server that searches the
[Pennsylvania DHS Medical Assistance provider directory](https://provider.directory.dhs.pa.gov/ProviderSearch.aspx),
and Philadelphia's behavioral health plan, [Community Behavioral Health (CBH)](https://cbhphilly.org/members/provider-directory/),
so Claude and other MCP clients can find PA Medicaid providers by specialty and location, and for
Philadelphia, in-network behavioral health providers taking new patients. Psychiatry is the default specialty.

## What it can and can't tell you

- **Can:** list physicians enrolled in PA Medical Assistance (Medicaid), with name, specialty,
  phone, address, city, ZIP and county.
- **Can't:** filter by HealthChoices plan (MCO) or say who is accepting new patients. The DHS
  directory has no plan filter. Confirm with the office, or with your plan's own provider directory.
- **Behavioral health is separate:** in PA HealthChoices, mental health care, psychiatry included, is
  managed by a county behavioral health plan (BH-MCO), not by your physical health plan. Every
  Pennsylvania result has a `bh_mco` field naming the plan for that county; ask that plan whether a
  provider is in network.
- **Philadelphia's plan is searched directly:** the `cbh_*` tools query the public
  [CBH provider directory](https://cbhphilly.org/members/provider-directory/), whose providers are all
  in-network for Philadelphia Medicaid behavioral health. It also shows who is accepting new patients
  and who offers telehealth. Other counties' BH-MCO directories aren't covered yet.

## Tools

| Tool | What it does |
| --- | --- |
| `search_providers` | Search by `specialty` (default `Psychiatry`) plus a location (`zip_code`, `city` or `county`), or by provider name (`last_name`, `first_name`, `name_match`: exact / contains / phonetic). Follows result pages up to `max_results` (default 100). Returns the total match count and the rows. |
| `behavioral_health_plan` | Which HealthChoices behavioral health plan (CBH, CCBHO, Magellan, PerformCare or Carelon) covers a county. |
| `cbh_search_providers` | Search CBH's network (Philadelphia). Filters: `specialty` (default `Psychiatry`), `facility_type` (e.g. `Mental Health Outpatient Clinics (MHOP)`, where most psychiatry happens: pass `specialty=""`), `accepting_new_patients`, `telehealth`, `serves` (Adults or Children/Adolescents), `language`, `zip_codes` (comma-separated), `keyword`, and `near_lat`/`near_lng` with `radius_miles` to keep providers within a distance, nearest first. A 20-minute city drive is roughly 4-5 straight-line miles. Returns address, services, languages, accessibility, and (with `include_contact`) phone and website. A few CBH records have no ZIP or a wrong one, so a ZIP filter can miss them. |
| `cbh_filter_options` | The values those filters accept. |
| `list_options` | Lists the specialties, counties and states the directory accepts. |

Searches match the exact ZIP code only, so search neighbouring ZIPs or the whole county for wider coverage.

## Install

Needs [uv](https://docs.astral.sh/uv/). No clone needed: `uvx` fetches and runs it straight from GitHub.

**Claude Code**

```sh
claude mcp add --scope user pa-provider-directory -- uvx --from git+https://github.com/bc2026/pa-provider-mcp pa-provider-mcp
```

**Claude Desktop, Cursor and other clients** (`mcpServers` JSON config)

```json
{
  "mcpServers": {
    "pa-provider-directory": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/bc2026/pa-provider-mcp", "pa-provider-mcp"]
    }
  }
}
```

## Host it as a remote server

`--transport http` serves [Streamable HTTP](https://modelcontextprotocol.io/specification/basic/transports) at `/mcp`,
stateless, so it runs behind any load balancer:

```sh
uvx --from git+https://github.com/bc2026/pa-provider-mcp pa-provider-mcp --transport http --host 0.0.0.0 --port 8000
# or
docker build -t pa-provider-mcp . && docker run -p 8000:8000 pa-provider-mcp
```

Then connect with `claude mcp add --transport http pa-provider-directory https://your-host/mcp`, or add it
as a custom connector in Claude. The container reads `PORT` from the environment, as most hosting platforms
set it. It has no authentication, which suits this public data, but put rate limiting in front of it if you
expose it widely: every search makes 2 or more requests to the DHS site, and `max_results` is capped at 500.

## Notes

- This scrapes a public ASP.NET form, so it can break if the site changes. Please be gentle with it:
  every result page is one request.
- Not affiliated with the Pennsylvania Department of Human Services. Directory data is theirs, and
  their disclaimer applies: listing is not a guarantee of a provider's enrollment status.

## License

MIT
