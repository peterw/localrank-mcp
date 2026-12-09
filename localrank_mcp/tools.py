"""MCP tool catalog: titles, annotations, and credit-spend notes.

Claude and ChatGPT directory review require a human title plus explicit
readOnlyHint / destructiveHint / openWorldHint on every tool. Descriptions
say when a call spends LocalRank credits.
"""

from mcp.types import Tool, ToolAnnotations

READ = "read"
WRITE = "write"
SCOPES = (READ, WRITE)

WRITE_TOOLS = {
    "create_scan_run",
    "ensure_citation_business",
    "ensure_citation_business_batch",
    "get_client_report_link",
    "disable_client_report_link",
    "run_audit",
}

# Requested directory names that map onto tools already backed by the API.
TOOL_ALIASES = {
    "run_rank_grid_scan": "create_scan_run",
    "get_map_ranking": "get_scan",
    "list_competitors": "get_competitors",
    "audit_gbp": "run_audit",
    "get_local_seo_report": "client_report",
}


def canonical_tool_name(name: str) -> str:
    return TOOL_ALIASES.get(name, name)


def _ann(
    title: str,
    *,
    read_only: bool,
    destructive: bool = False,
    idempotent: bool = True,
    open_world: bool = False,
) -> ToolAnnotations:
    return ToolAnnotations(
        title=title,
        readOnlyHint=read_only,
        destructiveHint=False if read_only else destructive,
        idempotentHint=True if read_only else idempotent,
        openWorldHint=open_world,
    )


def _tool(
    name: str,
    title: str,
    description: str,
    properties: dict,
    *,
    required: list[str] | None = None,
    read_only: bool = True,
    destructive: bool = False,
    idempotent: bool = True,
    open_world: bool = False,
) -> Tool:
    schema: dict = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return Tool(
        name=name,
        title=title,
        description=description,
        inputSchema=schema,
        annotations=_ann(
            title,
            read_only=read_only,
            destructive=destructive,
            idempotent=idempotent,
            open_world=open_world,
        ),
    )


SCAN_CREATE_PROPERTIES = {
    "business_uuid": {"type": "string", "description": "Target business UUID from list_businesses"},
    "keywords": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Keyword list for the scan (1-10 items)",
    },
    "scanType": {"type": "string", "description": "Optional: one-time (default) or repeating"},
    "frequency": {"type": "string", "description": "Required when scanType is repeating"},
    "pinCount": {"type": "integer", "description": "Optional pin count (default 35, must be >=1)"},
    "radius": {"type": "number", "description": "Optional radius in miles (default 5.0, must be >0)"},
    "test_mode": {
        "type": "boolean",
        "description": "Optional test mode; a test scan does not spend RankTracker credits",
    },
    "duplicate_window_minutes": {
        "type": "integer",
        "description": "Optional recent duplicate window in minutes (default 30)",
    },
    "allow_duplicate_recent": {
        "type": "boolean",
        "description": "Optional override to allow a duplicate run inside the recent window",
    },
}

SCAN_CREATE_DESCRIPTION = (
    "Start a Google Maps rank-grid scan for a business. Spends RankTracker credits "
    "unless test_mode is true. Repeating scans keep spending credits on each run. "
    "Blocked if the same business, keywords, and scan type ran recently."
)

GET_SCAN_PROPERTIES = {"scan_id": {"type": "string", "description": "The scan UUID"}}
GET_SCAN_DESCRIPTION = (
    "Get ranking details for one scan: keyword ranks, share URLs, and PNG/JPG map-grid "
    "image URLs. Does not spend credits."
)

GET_COMPETITORS_PROPERTIES = {
    "business_name": {"type": "string", "description": "Client business name to analyze"}
}
GET_COMPETITORS_DESCRIPTION = (
    "See who outranks a client for each tracked keyword, from the latest scan. Does not spend credits."
)

CLIENT_REPORT_PROPERTIES = {
    "business_name": {"type": "string", "description": "Client business name to search for"},
    "include_map_image": {
        "type": "boolean",
        "description": "Attach the latest heat map image (default true)",
    },
}
CLIENT_REPORT_DESCRIPTION = (
    "Compare recent scans for a client: ranking wins, drops, share URLs, and the heat map. "
    "Does not spend credits."
)

AUDIT_PROPERTIES = {
    "gmb_url": {
        "type": "string",
        "description": "Google Maps business URL (e.g. https://www.google.com/maps/place/...)",
    }
}
AUDIT_DESCRIPTION = (
    "Run a Google Business Profile audit from a Maps URL. Costs 500 credits per run. "
    "Returns audit_id and share_url; use get_audit for results."
)


def mcp_tools() -> list[Tool]:
    tools = [
        _tool(
            "list_scans",
            "List rank scans",
            "List Google Maps rank-tracking scans. Filter by business_name. "
            "Returns share URLs and PNG/JPG map-grid image URLs. Does not spend credits.",
            {
                "limit": {"type": "integer", "description": "Max scans to return (default 10, max 50)"},
                "business_name": {"type": "string", "description": "Filter by business name (partial match)"},
            },
        ),
        _tool(
            "get_scan",
            "Get scan rankings",
            GET_SCAN_DESCRIPTION,
            GET_SCAN_PROPERTIES,
            required=["scan_id"],
        ),
        _tool(
            "create_scan_run",
            "Run rank grid scan",
            SCAN_CREATE_DESCRIPTION,
            SCAN_CREATE_PROPERTIES,
            required=["business_uuid", "keywords"],
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
        _tool(
            "list_citations",
            "List citations",
            "List citation listings for businesses on the account. Does not spend credits.",
            {"business_name": {"type": "string", "description": "Filter by business name (partial match)"}},
        ),
        _tool(
            "list_businesses",
            "List businesses",
            "List clients/businesses tracked on the account. Use search to find a name. Does not spend credits.",
            {"search": {"type": "string", "description": "Search by business name"}},
        ),
        _tool(
            "ensure_citation_business",
            "Ensure citation business",
            "Reuse an exact citation-business match, or create one when search finds nothing. "
            "Optionally start a citation buildout (start_buildout=true), which spends citation credits. "
            "Does nothing when matches are ambiguous.",
            {
                "business_name": {"type": "string", "description": "Exact business name"},
                "address": {"type": "string", "description": "Exact business address"},
                "phone": {"type": "string", "description": "Exact business phone number"},
                "website": {"type": "string", "description": "Business website"},
                "description": {"type": "string", "description": "Optional business description"},
                "location_name": {"type": "string", "description": "Optional first location name"},
                "location_data": {
                    "type": "object",
                    "description": "Optional extra first-location fields like city/state/hours",
                },
                "start_buildout": {
                    "type": "boolean",
                    "description": "Set true to start a citation buildout (spends citation credits)",
                },
                "requested_citations": {
                    "type": "integer",
                    "description": "Optional requested citation count (must be >= 1).",
                },
            },
            required=["business_name", "address", "phone", "website"],
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
        _tool(
            "ensure_citation_business_batch",
            "Ensure citation businesses (batch)",
            "Batch version of ensure_citation_business for up to 10 locations. "
            "Buildouts spend citation credits. Invalid items fail closed without stopping valid ones.",
            {
                "items": {
                    "type": "array",
                    "description": "Businesses/locations to process (max 10)",
                    "items": {
                        "type": "object",
                        "properties": {
                            "business_name": {"type": "string"},
                            "address": {"type": "string"},
                            "phone": {"type": "string"},
                            "website": {"type": "string"},
                            "description": {"type": "string"},
                            "location_name": {"type": "string"},
                            "location_data": {"type": "object"},
                            "start_buildout": {"type": "boolean"},
                            "requested_citations": {"type": "integer"},
                        },
                        "required": ["business_name", "address", "phone", "website"],
                    },
                },
                "start_buildout": {"type": "boolean", "description": "Default start_buildout for items missing it"},
                "requested_citations": {
                    "type": "integer",
                    "description": "Default requested citations for items missing it",
                },
                "max_total_requested_citations": {
                    "type": "integer",
                    "description": "Optional cross-item cap for requested citations in this batch",
                },
            },
            required=["items"],
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
        _tool(
            "list_review_campaigns",
            "List review campaigns",
            "List review-collection campaigns on the account. Does not spend credits.",
            {},
        ),
        _tool(
            "get_review_campaign",
            "Get review campaign",
            "Get one review campaign, including analytics. Does not spend credits.",
            {"campaign_id": {"type": "integer", "description": "The campaign ID"}},
            required=["campaign_id"],
        ),
        _tool(
            "list_gmb_locations",
            "List Google Business Profile locations",
            "List Google Business Profile locations connected to the account. Does not spend credits.",
            {},
        ),
        _tool(
            "list_gmb_reviews",
            "List Google Business Profile reviews",
            "List reviews for one connected Google Business Profile location. Does not spend credits.",
            {"location_id": {"type": "string", "description": "The GBP location ID"}},
            required=["location_id"],
        ),
        _tool(
            "client_report",
            "Client ranking report",
            CLIENT_REPORT_DESCRIPTION,
            CLIENT_REPORT_PROPERTIES,
            required=["business_name"],
        ),
        _tool(
            "get_client_report_link",
            "Get client report link",
            "Get the permanent client report URL for a business, turning it on if needed. "
            "Does not spend credits. Requires write scope. Returns url, live, latest_scan_date, "
            "next_scan_date, and email_draft (LocalRank never sends the email).",
            {
                "business": {
                    "type": "string",
                    "description": "Business UUID (from list_businesses) or exact business name",
                }
            },
            required=["business"],
            read_only=False,
            destructive=False,
            idempotent=True,
        ),
        _tool(
            "list_client_report_links",
            "List client report links",
            "List every business with a live client report link, plus email drafts. "
            "Does not spend credits. LocalRank never sends the emails.",
            {},
        ),
        _tool(
            "disable_client_report_link",
            "Disable client report link",
            "Turn off a business's client report link. The old URL then shows "
            "'This report is no longer available'. Requires write scope. Does not spend credits.",
            {
                "business": {
                    "type": "string",
                    "description": "Business UUID (from list_businesses) or exact business name",
                }
            },
            required=["business"],
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
        _tool(
            "get_ranking_changes",
            "Get ranking changes",
            "List clients whose average rank improved or dropped between recent scans. Does not spend credits.",
            {
                "type": {
                    "type": "string",
                    "description": "Filter: 'drops' for declined, 'wins' for improved, 'all' for both (default)",
                }
            },
        ),
        _tool(
            "get_recommendations",
            "Get ranking recommendations",
            "Suggest LocalRank actions for a client from their scan and campaign data. Does not spend credits.",
            {"business_name": {"type": "string", "description": "Client business name to analyze"}},
            required=["business_name"],
        ),
        _tool(
            "get_competitors",
            "List keyword competitors",
            GET_COMPETITORS_DESCRIPTION,
            GET_COMPETITORS_PROPERTIES,
            required=["business_name"],
        ),
        _tool(
            "get_win_stories",
            "Get client win stories",
            "Find the largest ranking improvements across clients, for case studies. Does not spend credits.",
            {"limit": {"type": "integer", "description": "Number of top wins to return (default 5)"}},
        ),
        _tool(
            "get_at_risk_clients",
            "Get at-risk clients",
            "Identify clients with ranking drops, poor visibility, or low engagement. Does not spend credits.",
            {},
        ),
        _tool(
            "portfolio_summary",
            "Portfolio summary",
            "Overview of every client: wins, drops, average rank, and health. Does not spend credits.",
            {},
        ),
        _tool(
            "draft_client_email",
            "Draft client email",
            "Draft a monthly update email for a client, with the heat map when available. "
            "Does not send email and does not spend credits.",
            {
                "business_name": {"type": "string", "description": "Client business name"},
                "include_map_image": {
                    "type": "boolean",
                    "description": "Attach the latest heat map image (default true)",
                },
            },
            required=["business_name"],
        ),
        _tool(
            "find_quick_wins",
            "Find quick ranking wins",
            "Find keywords ranking 11-20 that are close to page 1. Does not spend credits.",
            {
                "business_name": {
                    "type": "string",
                    "description": "Client business name (optional — all clients if omitted)",
                }
            },
        ),
        _tool(
            "renewal_pitch",
            "Draft renewal pitch",
            "Summarize value delivered since a client started, for a renewal conversation. Does not spend credits.",
            {"business_name": {"type": "string", "description": "Client business name"}},
            required=["business_name"],
        ),
        _tool(
            "suggest_content",
            "Suggest content ideas",
            "Suggest blog and landing-page ideas from the client's tracked keywords. Does not spend credits.",
            {"business_name": {"type": "string", "description": "Client business name"}},
            required=["business_name"],
        ),
        _tool(
            "prioritize_today",
            "Prioritize today's work",
            "Prioritize urgent ranking drops, important work, and quick wins across clients. Does not spend credits.",
            {},
        ),
        _tool(
            "delegate_tasks",
            "Delegate tasks",
            "Split routine VA work from tasks that need the agency owner. Does not spend credits.",
            {},
        ),
        _tool(
            "get_boost_status",
            "Get boost status",
            "Check LocalBoost, SuperBoost, and ContentBoost status for a client. Does not spend credits.",
            {"business_name": {"type": "string", "description": "Client business name"}},
            required=["business_name"],
        ),
        _tool(
            "list_boost_activity",
            "List boost activity",
            "Recent boost activity across clients (citations submitted, content published). Does not spend credits.",
            {
                "business_name": {"type": "string", "description": "Filter by business name (optional)"},
                "limit": {"type": "integer", "description": "Max activities to return (default 20)"},
            },
        ),
        _tool(
            "run_audit",
            "Audit Google Business Profile",
            AUDIT_DESCRIPTION,
            AUDIT_PROPERTIES,
            required=["gmb_url"],
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
        _tool(
            "get_audit",
            "Get GBP audit results",
            "Get a GBP audit by ID, including score, review stats, and issues when complete. Does not spend credits.",
            {"audit_id": {"type": "string", "description": "The audit UUID"}},
            required=["audit_id"],
        ),
        _tool(
            "get_audit_pdf",
            "Get GBP audit PDF",
            "Download a completed GBP audit as base64-encoded PDF. Does not spend credits.",
            {"audit_id": {"type": "string", "description": "The audit UUID"}},
            required=["audit_id"],
        ),
        _tool(
            "run_rank_grid_scan",
            "Run rank grid scan",
            SCAN_CREATE_DESCRIPTION,
            SCAN_CREATE_PROPERTIES,
            required=["business_uuid", "keywords"],
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
        _tool(
            "get_map_ranking",
            "Get map rankings",
            GET_SCAN_DESCRIPTION,
            GET_SCAN_PROPERTIES,
            required=["scan_id"],
        ),
        _tool(
            "list_competitors",
            "List keyword competitors",
            GET_COMPETITORS_DESCRIPTION,
            GET_COMPETITORS_PROPERTIES,
            required=["business_name"],
        ),
        _tool(
            "audit_gbp",
            "Audit Google Business Profile",
            AUDIT_DESCRIPTION,
            AUDIT_PROPERTIES,
            required=["gmb_url"],
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
        _tool(
            "get_local_seo_report",
            "Get local SEO report",
            CLIENT_REPORT_DESCRIPTION,
            CLIENT_REPORT_PROPERTIES,
            required=["business_name"],
        ),
    ]
    return tools
