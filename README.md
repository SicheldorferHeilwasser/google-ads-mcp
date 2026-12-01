# Google Ads MCP Server

An [MCP (Model Context Protocol)](https://modelcontextprotocol.io) server that enables LLMs and AI agents to query and manage [Google Ads](https://developers.google.com/google-ads/api) accounts.

## Table of Contents

- [Overview](#overview)
- [Quickstart & Setup](#quickstart--setup)
  - [1. Prerequisites](#1-prerequisites)
  - [2. Choose an Authentication Mode](#2-choose-an-authentication-mode)
  - [3. Configure Your MCP Client](#3-configure-your-mcp-client)
- [Tools & Resources](#tools--resources)
  - [Available Tools](#available-tools)
  - [Keyword Planner Research](#keyword-planner-research)
  - [Available Resources](#available-resources)
- [Configuration & Security](#configuration--security)
  - [Google Account Authorization](#google-account-authorization)
  - [Propose & Confirm Safety Workflow](#propose--confirm-safety-workflow)
  - [Configuring and Namespacing Tools](#configuring-and-namespacing-tools)
  - [Tool Call Auditability](#tool-call-auditability)
  - [Environment Variables Reference](#environment-variables-reference)
- [Deployment](#deployment)
  - [Local Container Deployment (Docker / Podman)](#local-container-deployment-docker--podman)
  - [Google Cloud Run Deployment](#google-cloud-run-deployment)
- [Try It Out](#try-it-out)
- [Contributing](#contributing)

## Overview

The Google Ads MCP Server exposes [MCP Tools](https://modelcontextprotocol.io/docs/concepts/tools) and [MCP Resources](https://modelcontextprotocol.io/docs/concepts/resources) backed by the [Google Ads API](https://developers.google.com/google-ads/api/reference/rpc/latest/overview). It supports:

- **Read & reporting workflows**: GAQL queries, accessible customer discovery, resource field metadata, and API reference resources.
- **Keyword research**: Keyword ideas, historical metrics, planless forecasts, and geographic target lookup through the official Google Ads Python SDK.
- **Guarded account mutations**: Asset creation, video uploads, and label management protected by a two-step **Propose & Confirm** workflow.
- **Flexible deployment**: Run locally over `stdio` with Application Default Credentials, or over **Streamable HTTP** with FastMCP's OAuth proxy and structured audit logging.

> **Notes:**
> - Connecting an LLM or agent to this server exposes your accessible Google Ads account data to that client.
> - API calls made by this server include an MCP telemetry header used by Google to collect usage statistics and improve the product.
> - Report bugs or feature requests on the [GitHub issue tracker](https://github.com/googleads/google-ads-mcp/issues).

---

## Quickstart & Setup

### 1. Prerequisites

1. **Python & `pipx`** (for local non-container setups): Python 3.11+ and [`pipx`](https://pipx.pypa.io/stable/#install-pipx).
   To run a specific released version from PyPI:
   ```shell
   pipx run --spec "google-ads-mcp==X.Y.Z" google-ads-mcp
   ```
2. **Google Cloud Project**: Enable the [Google Ads API](https://console.cloud.google.com/apis/library/googleads.googleapis.com) in your Google Cloud project ([how to enable APIs](https://support.google.com/googleapi/answer/6158841)).

### 2. Choose an Authentication Mode

The server supports two authentication and transport modes out of the box:

| Mode | Transport | Best For |
| :--- | :--- | :--- |
| **Mode A: Application Default Credentials (ADC)** | `stdio` | Single-user local CLI/IDE agents where the MCP client spawns the server directly. |
| **Mode B: FastMCP OAuth Proxy** | `streamable-http` | Shared/remote deployments or local containers where server credentials stay isolated from MCP client configs. |

#### Mode A: Local `stdio` with Application Default Credentials (ADC)

Configure [Application Default Credentials (ADC)](https://cloud.google.com/docs/authentication/provide-credentials-adc) for a user or service account with access to your Google Ads accounts. Credentials must include the Google Ads API scope (`https://www.googleapis.com/auth/adwords`). See [Manage OAuth Clients](https://support.google.com/cloud/answer/15549257) if you need to create an OAuth desktop or web client first.

- **Option 1 — User credentials with an OAuth client JSON file:**
  ```shell
  gcloud auth application-default login \
    --scopes=https://www.googleapis.com/auth/adwords,https://www.googleapis.com/auth/cloud-platform \
    --client-id-file=YOUR_CLIENT_JSON_FILE
  ```

- **Option 2 — Service account impersonation:**
  ```shell
  gcloud auth application-default login \
    --impersonate-service-account=SERVICE_ACCOUNT_EMAIL \
    --scopes=https://www.googleapis.com/auth/adwords,https://www.googleapis.com/auth/cloud-platform
  ```

When the command finishes, note the credentials path printed to the console (`Credentials saved to file: [PATH_TO_CREDENTIALS_JSON]`) for your MCP client configuration.

#### Mode B: Streamable HTTP with FastMCP OAuth Proxy

Setting `GOOGLE_ADS_MCP_OAUTH_CLIENT_ID` and `GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET` enables FastMCP's [OAuth proxy](https://gofastmcp.com/servers/auth/oauth-proxy) for dynamic per-user Google OAuth login and automatically switches the server transport from `stdio` to `streamable-http` (default endpoint: `http://localhost:8080/mcp`).

Remote OAuth also requires a nonempty `GOOGLE_ADS_MCP_ALLOWED_EMAILS` or
`GOOGLE_ADS_MCP_ALLOWED_SUBJECTS` account policy. Configure both for a production
single-account deployment. Missing, empty or malformed policy fails startup.
See [Google Account Authorization](#google-account-authorization), including
subject discovery and existing-session compatibility, before publishing an
External Google OAuth application.

Run the server as a standalone process or container (see [Deployment](#deployment) and [Environment Variables Reference](#environment-variables-reference)), then point your MCP client at the HTTP endpoint—no server secrets are stored in client configs.

### 3. Configure Your MCP Client

#### Connecting via Streamable HTTP (Mode B — Recommended for Shared or Container Setups)

- **Antigravity / Antigravity IDE** ([MCP setup docs](https://antigravity.google/docs/mcp)):
  Use `serverUrl` (required for Streamable HTTP in current Antigravity releases; do not use `httpUrl`):
  ```json
  {
    "mcpServers": {
      "google-ads-mcp": {
        "serverUrl": "http://localhost:8080/mcp"
      }
    }
  }
  ```

- **Codex CLI** ([Codex MCP docs](https://developers.openai.com/codex/mcp/)):
  ```shell
  codex mcp add google_ads --url http://localhost:8080/mcp
  codex mcp login google_ads
  ```

#### Spawning Locally via `stdio` + ADC (Mode A)

Add the following `mcpServers` block to your client configuration, replacing `PATH_TO_CREDENTIALS_JSON` and `YOUR_PROJECT_ID` ([how to find your project ID](https://support.google.com/googleapi/answer/7014113)):

```json
{
  "mcpServers": {
    "google-ads-mcp": {
      "command": "pipx",
      "args": [
        "run",
        "--spec",
        "git+https://github.com/googleads/google-ads-mcp.git",
        "google-ads-mcp"
      ],
      "env": {
        "GOOGLE_APPLICATION_CREDENTIALS": "PATH_TO_CREDENTIALS_JSON",
        "GOOGLE_CLOUD_PROJECT": "YOUR_PROJECT_ID"
      }
    }
  }
}
```

> **Tip:** To pin a published PyPI release instead of tracking `main`, change `"git+https://github.com/googleads/google-ads-mcp.git"` to `"google-ads-mcp==X.Y.Z"`. Note that `stdio` mode stores the ADC file path in the client's config; prefer [Local Container Deployment](#local-container-deployment-docker--podman) if client configs are shared or synced across tools.

#### Manager Accounts (`login_customer_id`)

If you access client accounts through a Google Ads Manager Account (MCC), you can either:
1. Pass `login_customer_id` per tool call (takes precedence when provided), or
2. Set `GOOGLE_ADS_LOGIN_CUSTOMER_ID` in the server's `env` configuration as a default:
   ```json
   "env": {
     "GOOGLE_APPLICATION_CREDENTIALS": "PATH_TO_CREDENTIALS_JSON",
     "GOOGLE_CLOUD_PROJECT": "YOUR_PROJECT_ID",
     "GOOGLE_ADS_LOGIN_CUSTOMER_ID": "YOUR_MANAGER_CUSTOMER_ID"
   }
   ```

See [Google Ads API Call Structure (`login-customer-id`)](https://developers.google.com/google-ads/api/docs/concepts/call-structure#cid) for details.

#### Other MCP Clients (Claude Code, Cursor, VS Code)

The `mcpServers` JSON format works across standard MCP clients—place it in the client's configuration file (for example, `~/.claude/settings.json` for Claude Code, `.cursor/mcp.json` for Cursor, or `.vscode/mcp.json` for VS Code).

---

## Tools & Resources

### Available Tools

By default, tools are mounted with their category namespace prefix (`<namespace>_<tool>`). Namespaces and individual tools can be customized via `tools_config.yaml` (see [Configuring and Namespacing Tools](#configuring-and-namespacing-tools)).

| Default Tool Name | Namespace | Type | Description |
| :--- | :--- | :--- | :--- |
| `search_search` | `search` | Read | Queries Google Ads account data using GAQL (Google Ads Query Language). |
| `metadata_get_resource_metadata` | `metadata` | Read | Retrieves selectable, filterable, and sortable field metadata for a Google Ads API resource (e.g., `campaign`). |
| `customers_list_accessible_customers` | `customers` | Read | Lists customer IDs directly accessible to the authenticated user. |
| `keyword_planner_generate_keyword_ideas` | `keyword_planner` | Read | Generates keyword ideas from keywords and/or a URL, with volume history, competition and bid estimates. |
| `keyword_planner_get_historical_metrics` | `keyword_planner` | Read | Retrieves historical volume, competition and bids for up to 10,000 keywords. |
| `keyword_planner_get_keyword_forecast` | `keyword_planner` | Read | Returns available aggregate forecast metrics for hypothetical keywords and bids without creating entities. |
| `keyword_planner_search_geo_targets` | `keyword_planner` | Read | Finds geographic target IDs and canonical names, optionally filtered by country. |
| `assets_create_asset` | `assets` | Mutate | Creates Google Ads assets (`TEXT`, `IMAGE`, `YOUTUBE_VIDEO`, `SITELINK`, `CALLOUT`, `STRUCTURED_SNIPPET`, plus additional types via `extra_params`). Note: `image_asset_path` is local `stdio` only; use base64 `image_asset_data` over HTTP. |
| `assets_upload_video_asset` | `assets` | Mutate | Uploads a local video file to YouTube via a background task so it can be referenced by video assets (local `stdio` mode only). |
| `labels_manage_labels` | `labels` | Mutate | Creates, updates, and removes account labels. |
| `labels_manage_label_associations` | `labels` | Mutate | Creates and removes label associations on `CAMPAIGN`, `CUSTOMER`, `AD_GROUP`, and `AD_GROUP_CRITERION` resources. |

### Keyword Planner Research

These four tools use the existing server, client factory, authentication,
manager-account handling and audit middleware. They do not create or modify
campaigns, keywords, budgets, account settings, or persistent KeywordPlan
entities. No new credentials, OAuth flow, or runtime dependency is needed.

The bundled configuration enables the `keyword_planner` namespace. If you have
an existing custom tools configuration, explicitly add it to that configuration;
omitted namespaces stay disabled. Per-tool permissions and custom prefixes work
as for existing tools. For example, alongside your other namespace settings:

```yaml
namespaces:
  keyword_planner:
    enabled: true
    prefix: keyword_planner
    enabled_tools:
      - generate_keyword_ideas
      - get_historical_metrics
      - get_keyword_forecast
      - search_geo_targets
```

Use `keyword_planner: false` to disable the category, or `prefix: ""` to expose
the four unprefixed tool names. Existing namespace settings remain independent.

The following are MCP tool argument objects with synthetic example inputs.
Replace the customer ID with an accessible account; optionally add
`"login_customer_id": "YOUR_MANAGER_CUSTOMER_ID"` when accessing it through a
manager. An omitted manager ID retains the existing
`GOOGLE_ADS_LOGIN_CUSTOMER_ID` fallback.

**Find geographic targets** — `keyword_planner_search_geo_targets`:

```json
{
  "location_names": ["Vienna", "Graz"],
  "country_code": "AT",
  "locale": "de"
}
```

Returns `id`, `resource_name`, `name`, `canonical_name`, `country_code`,
`target_type` and `status` where available. This constants service does not
require a customer ID. A request accepts up to 25 location names.

**Generate ideas** — `keyword_planner_generate_keyword_ideas`:

```json
{
  "customer_id": "1234567890",
  "seed_keywords": ["space travel", "moon cruise"],
  "website_url": "https://example.com",
  "geo_target_ids": ["2840"],
  "language_id": "1000",
  "network": "GOOGLE_SEARCH",
  "page_size": 100
}
```

Provide 1–20 seed keywords, an HTTP(S) URL, or both. Keywords are nonblank and
at most 80 characters. `geo_target_ids` accepts up to 10 IDs or
`geoTargetConstants/ID` resource names; `language_id` accepts an ID or
`languageConstants/ID`. Omitted/empty geos mean worldwide; omitted language means
all languages. Set targeting explicitly for regional research. Network options
are `GOOGLE_SEARCH` (default) and `GOOGLE_SEARCH_AND_PARTNERS`.

Only one page is fetched per call (maximum `page_size`: 10,000). If
`next_page_token` is present, pass it as `page_token` with the same other
arguments after waiting at least one second. `total_size` is Google's result
estimate, when present. Optional `start_month`/`end_month` follow the historical
metrics format below.

**Retrieve historical metrics** — `keyword_planner_get_historical_metrics`:

```json
{
  "customer_id": "1234567890",
  "keywords": ["space travel", "moon cruise"],
  "geo_target_ids": ["2840"],
  "language_id": "1000",
  "network": "GOOGLE_SEARCH",
  "start_month": "2026-01",
  "end_month": "2026-10"
}
```

Accepts up to 10,000 keywords. Provide both inclusive `YYYY-MM` bounds or omit
both for Google's default past 12 months. Google documents up to four years of
search history and may return only the available subset of the requested range.
The tools never fill missing months or synthesize missing keyword rows. Google
can merge near-exact keywords; `close_variants` preserves that information.
Historical bid estimates are the returned top-of-page bid range, not a monthly
bid time series. Average CPC is requested for historical metrics where provided
by the API (Google marks this metric as legacy).

Both ideas and historical results contain `metrics.avg_monthly_searches`,
`monthly_search_volumes`, `competition`, `competition_index`,
`low_top_of_page_bid`, `high_top_of_page_bid`, and `average_cpc` when available.
Monthly entries contain `year`, named `month` (for example `JANUARY`), and
`monthly_searches`.

**Forecast hypothetical keywords** — `keyword_planner_get_keyword_forecast`:

```json
{
  "customer_id": "1234567890",
  "keywords": [
    {"text": "space travel", "match_type": "EXACT"},
    {"text": "moon cruise", "match_type": "PHRASE"}
  ],
  "geo_target_ids": ["2840"],
  "language_id": "1000",
  "start_date": "2027-01-01",
  "end_date": "2027-01-31",
  "bidding_strategy": "MANUAL_CPC",
  "max_cpc_bid_micros": 1500000,
  "daily_budget_micros": 10000000
}
```

Accepts up to 10,000 keyword objects. Match types are `EXACT` (default), `PHRASE`
and `BROAD`. Update the example dates for your call: the start must be in the
future and the end within one year, using the account's timezone. Date format
and ordering are checked locally; Google validates its timezone-specific
forecast horizon. `MANUAL_CPC` requires `max_cpc_bid_micros` and permits an
optional `daily_budget_micros`. `MAXIMIZE_CLICKS` requires
`daily_budget_micros` (daily target spend), with an optional
`max_cpc_bid_micros` ceiling. All bids and budgets are positive integer micros
in the account currency. Other bidding strategies are not exposed.

Forecasts call `KeywordPlanIdeaService.GenerateKeywordForecastMetrics` with an
in-memory campaign description. The response has `metrics_scope: "campaign"`:
it covers the supplied keyword set together, rather than inventing individual
keyword forecasts. **API v25/v26 expose clicks, cost and average CPC, but do not
expose impressions or CTR in this planless response.** Those fields return
`null` and appear in `unsupported_metrics`. No ratio is inferred without the
required source metrics. Forecast network selection is not exposed by this API.

**Output, versions and access restrictions**

- Every response includes the SDK-selected `api_version`. The dependency remains
  `google-ads>=33.0.0`; requests and services use the same client-selected version.
  Existing v25 imports and the client factory's version policy are unchanged.
- Monetary values retain integer `micros`, an exact decimal string `amount`, and
  `currency_code`, for example
  `{"micros":1234567,"amount":"1.234567","currency_code":"EUR"}`. The tools
  make one read-only customer currency lookup using the same client. Currency is
  `null` if absent, never assumed; permission failures fail the tool call clearly.
- Unavailable scalar metrics and money objects are `null`; explicitly returned
  optional zero values stay zero. Empty result/history lists remain empty.
- Google limits each of the three planning methods to one request per second per
  customer. This server conservatively shares one limiter across those methods
  per customer in each process. Concurrent/early calls receive a JSON
  `RATE_LIMITED` tool error with `retry_after_seconds`. Automatic RPC retries and
  implicit pagination are disabled. Multiple replicas or other applications
  sharing a customer require coordinated throttling; Google can still return
  quota errors. These calls also consume the project's daily operation quota.
- API availability depends on the OAuth user's account access, the manager
  hierarchy, project access level and permissible use. Google's current access
  guide lists planning services as restricted for Explorer access; Basic or
  Standard access with keyword-research permission is required for those
  services. Test-account responses do not validate production planning access.
  The existing server's credential and developer-token handling is preserved.
- API errors include enum codes and request IDs without echoing Google's free-text
  messages or request triggers. Check account permissions, `login_customer_id`,
  planning access and quota when a call fails. Existing server audit policy
  continues to apply to tool arguments; keep operational logs private.
- Mocked tests do not establish live API access. An authenticated test against an
  eligible account is required to validate live results.

**Live access test through the existing OAuth connection**

Run this procedure only after a separately approved release or test instance is
running this code. A production instance running an older image cannot expose
the new tools. Do not change the production OAuth client, signing key, callback
URL or token storage to run the test.

1. Keep OAuth secrets and any developer-token setting in the existing protected
   server environment. Use the existing authenticated MCP connector and refresh
   its tool list. Complete the normal Google sign-in only if prompted; never copy
   tokens into chat, shell commands, source files or a new SDK script. A standalone
   Python invocation can use ADC instead and would not test the connector's OAuth
   path.
2. Confirm all four `keyword_planner_*` tools appear. If a custom tools config is
   mounted or selected by `GOOGLE_ADS_MCP_TOOLS_CONFIG`, add `keyword_planner: true`
   alongside its existing namespaces. Leave its other permissions intact.
3. Use a privately supplied eligible customer ID, or select an account using
   `customers_list_accessible_customers`. Call
   `keyword_planner_generate_keyword_ideas` with the following arguments,
   replacing the placeholder privately. An existing manager-ID default is reused;
   add `login_customer_id` only if an explicit manager override is needed.

   ```json
   {
     "customer_id": "<CUSTOMER_ID>",
     "seed_keywords": ["space travel"],
     "geo_target_ids": ["2840"],
     "language_id": "1000",
     "network": "GOOGLE_SEARCH",
     "page_size": 1
   }
   ```

4. A successful response from that call validates authenticated
   `KeywordPlanIdeaService.GenerateKeywordIdeas` access for that account at that
   time, even if some metrics are unavailable. Successful customer listing,
   currency lookup, or `search_geo_targets` alone does not establish planning
   access. Record the tool name, returned `api_version` and success privately;
   keep customer identifiers, raw results and audit records out of the repository.
5. Wait at least 1.1 seconds between planning calls (or the returned
   `retry_after_seconds` when rate limited). To verify the other planning methods,
   use the historical and forecast examples above with the same account and
   targeting, generic keywords, and a valid future forecast period. These calls
   remain read-only; do not invoke any mutate tools during this check.
6. If access fails, inspect the returned enum codes and request ID privately.
   Verify the OAuth user's account access, the manager hierarchy, and Basic or
   Standard project access with keyword-research permission. Reporting access and
   an operational OAuth connection do not imply planning-service access. Do not
   enable request-body/debug logging or publish environment dumps to diagnose it.

Official references: [Keyword planning overview](https://developers.google.com/google-ads/api/docs/keyword-planning/overview),
[historical options](https://developers.google.com/google-ads/api/reference/rpc/v25/HistoricalMetricsOptions),
[planless forecasting](https://developers.google.com/google-ads/api/docs/keyword-planning/generate-forecast-metrics),
[forecast response fields](https://developers.google.com/google-ads/api/reference/rpc/v25/KeywordForecastMetrics),
[planning quotas](https://developers.google.com/google-ads/api/docs/best-practices/quotas#keyword_planning_service),
and [API access levels](https://developers.google.com/google-ads/api/docs/api-policy/access-levels).
The [third-party Keyword Planner MCP](https://github.com/ncosentino/google-keyword-planner-mcp)
was consulted for reference; this extension uses Google's Python SDK and the
existing server's authentication.

### Available Resources

| Resource URI | Description |
| :--- | :--- |
| `resource://discovery-document` | Google Ads API REST discovery document describing the API surface, resources, methods, and schemas. (Prefer `metadata_get_resource_metadata` when looking up specific queryable GAQL fields.) |
| `resource://metrics` | Reference documentation for reporting metrics in the Google Ads API. |
| `resource://segments` | Reference documentation for reporting segments in the Google Ads API. |
| `resource://release-notes` | Release notes for the latest version of the Google Ads API. |

---

## Configuration & Security

### Google Account Authorization

Remote OAuth uses the existing FastMCP OAuth proxy, Google's audience-pinned
token verifier, and an additional server-side Google account policy. Publishing
an External Google OAuth application removes Google's test-user gate; the MCP's
account policy remains enforced independently of that publishing status.

**Policy configuration and matching**

- `GOOGLE_ADS_MCP_ALLOWED_EMAILS`: comma-separated exact Google account emails.
  Entries are trimmed and compared case-insensitively. No wildcard, domain-wide,
  Gmail-dot or plus-address alias expansion is performed.
- `GOOGLE_ADS_MCP_ALLOWED_SUBJECTS`: comma-separated immutable Google `sub` IDs.
  Entries are trimmed, kept as opaque strings and compared case-sensitively.
  Never convert subject IDs to numbers.
- At least one variable must be configured and nonempty. When both are set, the
  validated email must appear in the email list **and** the validated subject
  must appear in the subject list. For one authorized account, configure one
  entry in each list. Multiple entries are sets, not positional email/subject
  pairs. Explicit empty values, empty CSV entries and malformed entries fail
  startup; completely unset an unused variable instead of setting it blank.
- Even with only one list, a valid ASCII email, a valid subject, a positive token
  lifetime and a verified-email claim are required. Only boolean `true` or the
  literal tokeninfo string `"true"` counts as verified; `"false"`, numbers and
  missing claims are denied.
- Identity comes from Google's HTTPS tokeninfo/userinfo verification of the
  upstream access token, with the expected OAuth application audience and all
  required scopes. Client IDs, request-supplied identity headers, login hints and
  unvalidated ID-token contents do not authorize a caller.
- Original Google tokeninfo/userinfo identity fields are cross-checked before
  authorization. Conflicting subjects/emails or an explicitly unverified flag
  are rejected instead of combining them into an apparently verified identity.
  Userinfo fallback must identify the same Google subject.
- Policy values are read at startup. Restart every replica to apply changes.
  Keep the values in private deployment configuration; never put real account
  identifiers into this public repository, screenshots, issue reports or chat.

**Enforcement and provider integration**

The provider uses `OAuthProxy`'s public `token_verifier` constructor argument and
the documented `_create_upstream_oauth_client` extension hook. This keeps the
same Google authorization/token endpoints, `/auth/callback`, `/authorize`,
`/token`, metadata, PKCE, consent/browser binding, DCR/CIMD, issuer/audience
checks, JWT signing, refresh rotation and storage layouts as `GoogleProvider`.
All eleven MCP tools and their input/output schemas are unchanged.

New Google code-exchange and refresh responses must pass the account policy
before FastMCP stores them. The verifier applies the policy again on every
authenticated MCP request, including tokens issued before hardening. The stock
claims-extraction hook runs after persistence, so it is insufficient as the
only completion check. The completion guard also makes one read-only access to
FastMCP's existing `_code_store` to validate in-progress legacy authorization
codes before consuming them or writing grants. Compatibility tests cover this
internal adapter and the OAuth routes on FastMCP 4.2.5 and 4.2.6. The dependency
is constrained to `>=4.2.5,<4.3`; re-run these tests before dependency upgrades,
and explicitly review the integration before allowing another minor series.
The test runner pins coverage 7.18.0; the previous 6.5 tracer crashed internally
while tracing modern asynchronous HTTP tests.

Remote Google Ads tools require request credentials and never use ADC as a
fallback. Local stdio keeps its existing ADC behavior. Infrastructure clients,
including Firestore OAuth/audit storage, retain their own ADC resolution.
This restriction does not globally disable ADC or remove any infrastructure
credentials.

**Required Coolify configuration**

Set these privately in the existing service's runtime environment:

| Variable | Production requirement |
| :--- | :--- |
| `GOOGLE_ADS_MCP_OAUTH_CLIENT_ID` | Keep the existing Google OAuth application client ID. |
| `GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET` | Keep the existing protected client secret. Both OAuth settings must be present together. |
| `GOOGLE_ADS_MCP_BASE_URL` | Keep the existing public HTTPS base URL and registered `/auth/callback` URI. |
| `GOOGLE_ADS_MCP_ALLOWED_EMAILS` | Set the exact authorized primary Google email privately. |
| `GOOGLE_ADS_MCP_ALLOWED_SUBJECTS` | Set the same account's verified Google subject privately after discovery below. |
| `GOOGLE_ADS_MCP_JWT_SIGNING_KEY` | Preserve the current value, including any existing secret-derived default, to retain existing tokens. |
| `GOOGLE_ADS_MCP_STORAGE_*` | Preserve backend, volume/path, database and encryption settings/keys. Use persistent protected storage. |

Keep any existing manager-ID, developer-token, tools-config and audit-storage
settings. Do not copy secret values into build arguments or source files.
OAuth storage should be encrypted. If an existing installation has encryption
disabled, plan an explicit tested storage transition instead of blindly changing
its decoding configuration during this release.

**Secure subject-ID discovery**

1. Keep Google's application in Testing with the existing approved test user
   while bootstrapping. In the protected deployment configuration, set only the
   exact approved email allowlist initially; leave the subject variable unset.
   This is a restricted bootstrap, not an unrestricted discovery mode.
2. After an explicitly approved deployment of the hardened image, sign in through
   the existing connector as that approved Google account. Run a read-only tool
   such as `keyword_planner_search_geo_targets` to produce a fresh successful
   authenticated audit event without needing a customer ID.
3. In the private server audit logs, locate that event and read `actor.sub` with
   `actor.auth_mode` equal to `oauth`. The event must come from this successful
   hardened, email-allowlisted login. That subject originates from validated
   Google identity, not from a submitted header or client ID. Audit events do not
   need to reveal the raw access token or email to perform this check.
4. Copy the subject directly into Coolify's private
   `GOOGLE_ADS_MCP_ALLOWED_SUBJECTS` value, retain the email list, and restart all
   replicas. Test the approved account again. Do not decode an unvalidated JWT,
   dump a token database, export environment values, create a public discovery
   endpoint, or paste the subject into this repository to discover it.

An existing private audit event may also identify the subject when its approved
Google identity is independently known. Fresh discovery under the hardened
email-only policy provides the clearest binding.

**Existing sessions and reauthorization**

The application does not migrate, enumerate, re-key or delete stored sessions
when this policy is introduced or rejects a caller. Existing authorized access
and refresh tokens remain usable with the same issuer, signing key and storage.
Normal FastMCP token rotation, expiry and explicitly requested revocation remain
unchanged. Unauthorized historical tokens are blocked at request/refresh time
even though their records remain in storage until normal expiry or explicit
operator action.

A legacy grant whose Google access token has expired may contact Google to
refresh it before the account can be freshly validated. An unauthorized refresh
response is rejected before updating the store or issuing MCP tokens. Re-login
is needed if Google has revoked/expired the grant, required identity claims are
unavailable, an in-progress code has expired, or an account is no longer allowed.
Changing only the allowlists does not require rotating signing/storage keys.

**Production release and rollback**

1. Obtain separate approval for push/release/deployment. Keep Google in Testing
   during validation. Record the current image identifier and preserve the
   existing protected environment and OAuth storage/volume configuration.
2. Build the image on a Docker-capable Linux host and run unit, security and smoke
   tests. Verify the configured image starts with valid policy and fails to start
   with missing/empty policy. No actual Docker build or live Google authentication
   is established by mocked unit tests.
3. Configure the approved email and, once known, subject privately. Restart every
   replica on the hardened image. Check an existing authorized session, a fresh
   authorized login, refresh, a disallowed account, and the eleven-tool catalog.
   Confirm unauthorized requests cannot trigger Ads API calls or ADC fallback.
4. Validate live Keyword Planner access using the existing OAuth procedure above.
   Publish Google's External application only after separate approval and after
   the server-side policy and denial checks succeed.
5. Prefer rollback to a previously tested hardened image while retaining the
   same policy, keys and current store. If reverting to an image without these
   controls is necessary, first stop or block public ingress. An older image
   ignores the allowlist variables. Returning Google to Testing alone must not
   be relied on to revoke existing grants. Restore the hardened controls before
   reopening the endpoint. Do not restore stale OAuth state during a routine
   code rollback because refresh-token rotation state may have advanced.

**Remaining limitations**

Authorization depends on Google's identity endpoints being available. Transport
failures, non-200 responses (including 429 and 5xx), malformed JSON and invalid
response types from either tokeninfo or userinfo deny access, even if the other
response has complete identity claims. There is no stale-authorization fallback.
Errors passed to the stock Google verifier are sanitized so transport diagnostics
cannot copy token or identity values into its logs or callback error page.

A normal authenticated request makes two sequential Google identity requests,
without caching successful authorization. Callback and authorization-code
completion each perform their own verification. Refresh adds a Google token
request and identity verification; transparent refresh can perform several
identity verifications within one MCP request. Each verification has a 20-second
overall deadline and 10-second HTTP operation timeouts. These are not a total
MCP-request deadline: refresh, storage and other request work add time. Fresh
HTTP clients per verification also add connection setup overhead. Production
latency and sustainable identity-service throughput have not been measured.

Google's [ID-token validation guidance](https://developers.google.com/identity/openid-connect/openid-connect#validatinganidtoken)
warns that tokeninfo can be throttled or intermittently unavailable. This server
retains FastMCP's opaque-access-token validation for session compatibility;
local ID-token signature validation is not a drop-in replacement for that flow.
No fixed tokeninfo/userinfo request allowance is assumed. The verifier performs
no automatic retries. Apply ingress rate/concurrency limits, monitor identity
429s/failures and authentication latency without logging tokens, and have clients
use bounded backoff instead of tight retry loops. A future connection pool or
short-lived verification cache requires a separate security review, including
revocation behavior, current-policy enforcement and strict per-token isolation.
Do not introduce a cache that permits requests during validation failures.

Policy changes require a restart. Public OAuth discovery and client
registration routes remain available as required by the existing flow, so use
appropriate ingress rate limits. Stored tokens remain accessible to trusted
server/storage administrators. Audit records intentionally contain Google
subjects and may contain customer IDs and operational arguments; they are
redacted, not anonymous. Emails, profile claims and raw OAuth tokens are excluded
from the actor record. Restrict log/storage readers and export destinations, and
configure retention for both stdout logs and persistent audit storage (the
audit-storage TTL does not control stdout retention). Keep HTTP wire/body and
framework debug logging disabled in production: inherited OAuth handlers can
log authorization-code/session identifiers, and arbitrary third-party debug
logging is outside the audit redactor. An account
allowlist does not restrict which Google Ads customers that account can access;
Google Ads roles and existing tool permissions still govern that access. This
change does not introduce customer-ID restrictions or make Google's `adwords`
scope read-only.

A rejected Google callback uses FastMCP's inherited token-exchange error page
(HTTP 500); no client authorization code or grant is issued. Denied MCP requests
and denied refresh grants return HTTP 401. This callback status is an inherited
error-handling limitation, not an indication that the account was authorized.

References: [Google identity claims](https://developers.google.com/identity/openid-connect/reference),
[Google app audience](https://support.google.com/cloud/answer/15549945?hl=en), and
[FastMCP OAuth proxy](https://gofastmcp.com/docs/servers/auth/oauth-proxy).

### Propose & Confirm Safety Workflow

All mutate tools (`assets_create_asset`, `assets_upload_video_asset`, `labels_manage_labels`, and `labels_manage_label_associations`) enforce a mandatory two-step safety workflow:

1. **Propose (`validate_only=True`, default)**: Validates the operation (including a Google Ads API `validate_only` dry run where supported) without committing changes. Returns human-readable `change_items` and a cryptographic `checksum` bound to the `customer_id` and parameters.
2. **Confirm (`validate_only=False`)**: After explicit user approval, pass the exact same parameters and `customer_id` along with the `checksum` from step 1. Missing or mismatched checksums are rejected before mutating the account.

### Configuring and Namespacing Tools

Use `tools_config.yaml` to selectively enable or disable tool categories/tools and customize namespace prefixes. A default configuration with all categories enabled is bundled with the package.

The server resolves `tools_config.yaml` in the following order:
1. Path specified by `GOOGLE_ADS_MCP_TOOLS_CONFIG`.
2. `./tools_config.yaml` in the current working directory.
3. The default `tools_config.yaml` bundled with the package.

If an explicitly configured file is missing or any resolved file is invalid, startup fails immediately.

```yaml
namespaces:
  # Enable category with default prefix -> "customers_list_accessible_customers"
  customers: true

  # Enable category with custom prefix -> "query_search"
  search: "query"

  # Fine-grained control over individual tools in a category
  metadata:
    enabled: true
    prefix: "metadata"
    enabled_tools:
      - get_resource_metadata: true

  # Disable mutate categories for a strictly read-only deployment
  labels: false
  assets: false
```

### Tool Call Auditability

Every tool invocation—including background worker runs via `TasksExtension`—is recorded by `AuditMiddleware`, which emits structured JSON events (`"tool_call"` and `"task_execution"`) to the `ads_mcp.audit` logger:

- **Actor (`actor`)**: Authentication mode (`oauth` or `adc`), opaque OAuth identifiers (`sub`, `client_id`, `scopes`), MCP `session_id` (per-request on sessionless MCP `2026-07-28` connections), and MCP `client_info`. Raw PII such as `email` and `name` is omitted.
- **Execution context**: Unique `audit_id`, tool name, MCP `call_id` (and `task_id` for background tasks), `received_at` UTC timestamp, `customer_id`, `login_customer_id`, `mutation_phase` (`READ`, `PROPOSE`, or `COMMIT`), `checksum`, `schema_hash`, `status` (`completed`, `empty`, `enqueued`, `error`, or `failed`), and `duration_ms`.
- **Redacted arguments**: `arguments` with binary/base64 media payloads and Google Ads sensitive/PII fields (in both `snake_case` and protobuf JSON `camelCase`) replaced with `REDACTED`.

Audit records can also be persisted to `filetree`, `redis`, `firestore`, or `memory` via the `GOOGLE_ADS_MCP_AUDIT_STORAGE_*` variables below. Stored records remain unencrypted redacted JSON by default so backends like Firestore stay queryable across OAuth secret rotations; set `GOOGLE_ADS_MCP_AUDIT_STORAGE_ENCRYPTION_KEY` to enable Fernet encryption with a dedicated HKDF salt isolated from OAuth token storage.

### Environment Variables Reference

#### Core & OAuth Proxy

| Variable | Description |
| :--- | :--- |
| `GOOGLE_ADS_LOGIN_CUSTOMER_ID` | Optional default Manager Account (MCC) customer ID when accessing client accounts through a manager. |
| `GOOGLE_ADS_MCP_TOOLS_CONFIG` | Optional path to a custom `tools_config.yaml` file. |
| `PORT` | HTTP listen port when running in Streamable HTTP mode (default: `8080`). |
| `GOOGLE_ADS_MCP_OAUTH_CLIENT_ID` | Google Cloud OAuth 2.0 Client ID. Setting both ID and Secret enables OAuth Proxy & Streamable HTTP mode. |
| `GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET` | Google Cloud OAuth 2.0 Client Secret. |
| `GOOGLE_ADS_MCP_ALLOWED_EMAILS` | Comma-separated exact Google emails. Required in remote OAuth mode unless subjects alone are configured; use both lists for production. Explicit empty values are invalid. |
| `GOOGLE_ADS_MCP_ALLOWED_SUBJECTS` | Comma-separated immutable Google subject IDs. When both lists are set, both must match. See the secure discovery procedure above. |
| `GOOGLE_ADS_MCP_BASE_URL` | Public base URL of the HTTP server (default: `http://localhost:8080`). |
| `GOOGLE_ADS_MCP_JWT_SIGNING_KEY` | Recommended for multi-instance or persistent HTTP deployments to sign FastMCP JWTs consistently. |
| `FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN` | Optional FastMCP setting (`true`/`false`). Disabled by default by this server because its catalog is static and idle `subscriptions/listen` streams keep request-billed serverless instances (such as Cloud Run) active. Set to `true` to opt in for clients that require `subscriptions/listen`. |

#### OAuth State & Audit Persistence

Both OAuth state storage (`GOOGLE_ADS_MCP_STORAGE_*`) and optional audit record storage (`GOOGLE_ADS_MCP_AUDIT_STORAGE_*`) support `filetree`, `redis`, `firestore`, and `memory` backends.

> **Optional backend extras:** Install `pip install "py-key-value-aio[redis]"` for Redis or `pip install "google-ads-mcp[firestore]"` for Firestore.

| OAuth Storage Variable | Audit Storage Equivalent | Description |
| :--- | :--- | :--- |
| `GOOGLE_ADS_MCP_STORAGE_TYPE` | `GOOGLE_ADS_MCP_AUDIT_STORAGE_TYPE` | Backend type: `filetree`, `redis`, `firestore`, or `memory`. |
| `GOOGLE_ADS_MCP_STORAGE_PATH` | `GOOGLE_ADS_MCP_AUDIT_STORAGE_PATH` | Directory path when using the `filetree` backend. |
| `GOOGLE_ADS_MCP_STORAGE_REDIS_URL` | `GOOGLE_ADS_MCP_AUDIT_STORAGE_REDIS_URL` | Redis connection URL (defaults to `redis://localhost:6379/0`). |
| `GOOGLE_ADS_MCP_STORAGE_FIRESTORE_PROJECT` | `GOOGLE_ADS_MCP_AUDIT_STORAGE_FIRESTORE_PROJECT` | GCP project for `firestore` (defaults to ADC project; setting this implicitly selects `firestore`). |
| `GOOGLE_ADS_MCP_STORAGE_FIRESTORE_DATABASE` | `GOOGLE_ADS_MCP_AUDIT_STORAGE_FIRESTORE_DATABASE` | Firestore database name (defaults to `(default)`). |
| `GOOGLE_ADS_MCP_STORAGE_ENCRYPTION_KEY` | `GOOGLE_ADS_MCP_AUDIT_STORAGE_ENCRYPTION_KEY` | Fernet key (or secret material) for encrypting stored records. OAuth storage falls back to JWT/OAuth secret; audit storage is unencrypted unless explicitly set. |
| `GOOGLE_ADS_MCP_STORAGE_DISABLE_ENCRYPTION` | `GOOGLE_ADS_MCP_AUDIT_STORAGE_DISABLE_ENCRYPTION` | Set to `true` to disable storage encryption. |
| — | `GOOGLE_ADS_MCP_AUDIT_STORAGE_TTL_SECONDS` | Optional retention TTL (in positive seconds) for persisted audit records. |

---

## Deployment

Remote and containerized deployments run in Streamable HTTP mode using the FastMCP OAuth Proxy (`GOOGLE_ADS_MCP_OAUTH_CLIENT_ID` and `GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET`).

### Local Container Deployment (Docker / Podman)

Running the server in a local rootless container isolates OAuth secrets and storage encryption keys from MCP client configurations.

1. **Build the image:**
   ```shell
   docker build --tag google-ads-mcp:latest .
   # or with Podman:
   podman build --tag localhost/google-ads-mcp:latest --file Dockerfile .
   ```

2. **Run with isolated secrets and persistent OAuth state:**
   Keep your `.env` file outside the repository with owner-only permissions, bind port `8080` strictly to `127.0.0.1` for local agents, and mount a dedicated volume for `filetree` OAuth state (`GOOGLE_ADS_MCP_STORAGE_PATH=/var/lib/google-ads-mcp`):

   ```shell
   docker run -d --name google-ads-mcp \
     -p 127.0.0.1:8080:8080 \
     --env-file /absolute/host/path/google-ads-mcp.env \
     -v google-ads-mcp-oauth:/var/lib/google-ads-mcp:rw \
     --read-only --security-opt no-new-privileges --cap-drop ALL \
     google-ads-mcp:latest
   ```

   For systemd/Podman Quadlet setups, the equivalent `.container` unit is:
   ```ini
   [Container]
   Image=localhost/google-ads-mcp:latest
   PublishPort=127.0.0.1:8080:8080
   EnvironmentFile=/absolute/host/path/google-ads-mcp.env
   Volume=google-ads-mcp-oauth.volume:/var/lib/google-ads-mcp:rw
   ReadOnly=true
   NoNewPrivileges=true
   DropCapability=all
   ```

#### HTTP Interoperability Notes

- **Stateful Streamable HTTP**: Keep stateful Streamable HTTP enabled (the default). It serves both MCP 2025 clients (`Mcp-Session-Id` + `GET` SSE) and MCP 2026 clients (sessionless `POST`). Do not enable FastMCP's `stateless_http` option on a shared endpoint, as it removes the legacy `GET` SSE channel.
- **`subscriptions/listen` (disabled by default)**: Because this server exposes a static tool and resource catalog and never publishes runtime change notifications, FastMCP's `subscriptions/listen` handler is disabled by default (`listChanged: false`, `resources.subscribe: false`). This avoids holding idle SSE streams open on serverless platforms like Cloud Run. Current MCP `2026-07-28` clients (including current Antigravity releases) respect these capability flags; older `modelcontextprotocol/go-sdk` clients (prior to v1.8.0) that fail during tool loading with HTTP `404` / `session not found` on `subscriptions/listen` can opt back in by setting `FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN=true`.
- **FastMCP 4 & OAuth callback compatibility**: The server targets `fastmcp>=4.2.5,<4.3` and `mcp[cli]>=2.0.0,<3`. The `Dockerfile` applies a version-guarded patch that stops advertising RFC 9207 `authorization_response_iss_parameter_supported` as mandatory for compatibility with Codex CLI OAuth callbacks, failing the build loudly if the upstream FastMCP target changes.

### Google Cloud Run Deployment

#### Prerequisites

1. A Google Cloud project with billing enabled.
2. The `gcloud` CLI authenticated and configured:
   ```shell
   gcloud config set project YOUR_PROJECT_ID
   ```

#### Step 1: Build and Push the Container Image

Create an Artifact Registry repository and build with Cloud Build (no local Docker required):

```shell
gcloud artifacts repositories create mcp-servers \
  --repository-format=docker \
  --location=us-central1

gcloud builds submit \
  --tag us-central1-docker.pkg.dev/YOUR_PROJECT_ID/mcp-servers/google-ads-mcp:latest .
```

> **Using Firestore for persistent OAuth/audit storage on Cloud Run:**
> 1. Install the Firestore extra in your `Dockerfile` (`RUN uv pip install --system ".[firestore]"`).
> 2. Provision a Firestore database in your GCP project and grant the Cloud Run service account `roles/datastore.user`.
> 3. Note that `py-key-value-aio`'s Firestore store filters expired entries on read without deleting them (and writes `expires_at` as a string rather than a native timestamp), so plan a periodic cleanup job for long-running deployments—or use Redis (`GOOGLE_ADS_MCP_STORAGE_TYPE=redis`), which expires keys natively.

#### Step 2: Deploy to Cloud Run

Deploy the service with your OAuth credentials, persistent JWT signing key, and storage backend. On first deploy, you can omit `GOOGLE_ADS_MCP_BASE_URL` until Cloud Run assigns your service URL, then update it:

```shell
gcloud run deploy google-ads-mcp \
  --image us-central1-docker.pkg.dev/YOUR_PROJECT_ID/mcp-servers/google-ads-mcp:latest \
  --platform managed \
  --region us-central1 \
  --allow-unauthenticated \
  --set-env-vars="GOOGLE_CLOUD_PROJECT=YOUR_PROJECT_ID,GOOGLE_ADS_MCP_OAUTH_CLIENT_ID=YOUR_CLIENT_ID,GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET=YOUR_CLIENT_SECRET,GOOGLE_ADS_MCP_ALLOWED_EMAILS=AUTHORIZED_GOOGLE_EMAIL,GOOGLE_ADS_MCP_BASE_URL=https://your-cloud-run-url.a.run.app,GOOGLE_ADS_MCP_JWT_SIGNING_KEY=YOUR_JWT_SIGNING_KEY,GOOGLE_ADS_MCP_STORAGE_TYPE=firestore"
```

Add `GOOGLE_ADS_LOGIN_CUSTOMER_ID=YOUR_MANAGER_CUSTOMER_ID` to `--set-env-vars` if your accounts are accessed via a manager account.

#### Step 3: Connect Your MCP Client

Point your MCP client at the Cloud Run `/mcp` endpoint:

```json
{
  "mcpServers": {
    "google-ads-mcp": {
      "serverUrl": "https://your-cloud-run-url.a.run.app/mcp"
    }
  }
}
```

---

## Try It Out

Launch your MCP client and verify that `google-ads-mcp` appears in the connected servers list. Try prompts such as:

- `What can the google-ads-mcp server do?`
- `What customers do I have access to?`
- `How many active campaigns do I have for customer ID 1234567890?`
- `How is my campaign performance this week for customer ID 1234567890?`

> **Tip:** Most tools require a `customer_id`. Including the customer ID directly in your prompt makes switching across multiple accounts faster.

---

## Contributing

Contributions are welcome! See the [Contributing Guide](CONTRIBUTING.md) to get started.
Project maintainers can find the Trusted Publishing and release workflow in the [Release Guide](docs/releasing.md).
