# Copyright 2026 Google LLC.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Read-only Keyword Planner tools using the existing authenticated client.

Request types and services come from the same client/API version. Forecasts use
only GenerateKeywordForecastMetrics, never persistent KeywordPlan resources.
"""

from datetime import date
from decimal import Decimal
from functools import wraps
import json
import math
import re
from threading import Lock
import time
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from google.ads.googleads.errors import GoogleAdsException
from google.api_core import exceptions as api_errors
from google.auth.exceptions import GoogleAuthError
from mcp.types import ToolAnnotations
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    validate_call,
)

import ads_mcp.utils as utils

keyword_planner_mcp = FastMCP("keyword_planner")

Network = Literal["GOOGLE_SEARCH", "GOOGLE_SEARCH_AND_PARTNERS"]
KeywordText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
]
GeoTargets = Annotated[list[str | int], Field(max_length=10)]
PositiveMicros = Annotated[int, Field(gt=0, le=9223372036854775807)]
YearMonth = Annotated[str, Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")]


class ForecastKeyword(BaseModel):
    """One hypothetical keyword and its Google Ads match type."""

    model_config = ConfigDict(extra="forbid", strict=True)
    text: KeywordText
    match_type: Literal["EXACT", "PHRASE", "BROAD"] = "EXACT"


# Shared across users, manager headers and all three planning methods in this
# process. Fail fast rather than tying up MCP workers or silently retrying.
_planning_lock = Lock()
_planning_next: dict[str, float] = {}
_PLANNING_INTERVAL = 1.05
_TIMEOUT = 30


def _error(code: str, message: str, **details: Any) -> ToolError:
    return ToolError(
        json.dumps({"error": {"code": code, "message": message, **details}})
    )


def _handle_errors(fn):
    """Expose codes and request IDs without echoing private request contents."""

    @wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ValidationError as ex:
            raise _error(
                "INVALID_ARGUMENT",
                "Invalid Keyword Planner arguments.",
                issues=[
                    {
                        "path": ".".join(map(str, issue["loc"])),
                        "code": issue["type"],
                    }
                    for issue in ex.errors(include_input=False)
                ],
            ) from ex
        except GoogleAdsException as ex:
            codes = []
            for error in ex.failure.errors:
                # The API's free-text message and trigger can contain keywords,
                # URLs or account data. Only return the enum codes.
                for field, value in (
                    type(error.error_code).pb(error.error_code).ListFields()
                ):
                    codes.append(field.enum_type.values_by_number[value].name)
            retryable = any(
                "EXHAUSTED" in code or "TEMPORAR" in code for code in codes
            )
            raise _error(
                "GOOGLE_ADS_API_ERROR",
                "Keyword Planner request failed. Check account access, "
                "login_customer_id, API planning access and request arguments. "
                "For quota errors, wait before retrying.",
                api_error_codes=codes,
                request_id=ex.request_id,
                retryable=retryable,
            ) from ex
        except (api_errors.PermissionDenied, api_errors.Unauthenticated) as ex:
            raise _error(
                "PERMISSION_DENIED",
                "Check OAuth access, login_customer_id and API planning access.",
                retryable=False,
            ) from ex
        except api_errors.GoogleAPICallError as ex:
            retryable = isinstance(
                ex,
                (
                    api_errors.ResourceExhausted,
                    api_errors.TooManyRequests,
                    api_errors.ServiceUnavailable,
                    api_errors.DeadlineExceeded,
                ),
            )
            raise _error(
                type(ex).__name__,
                "Google Ads request failed; check arguments and access, or "
                "wait before retrying a transient or quota error.",
                retryable=retryable,
            ) from ex
        except GoogleAuthError as ex:
            raise _error(
                "AUTHENTICATION_ERROR",
                "Google Ads credentials are unavailable or expired. "
                "Use the server's existing authentication configuration.",
                retryable=False,
            ) from ex

    return wrapped


def _customer_id(value: str | int) -> str:
    if not re.fullmatch(
        r"(?:[0-9]{10}|[0-9]{3}-[0-9]{3}-[0-9]{4})", str(value).strip()
    ):
        raise _error("INVALID_ARGUMENT", "Customer IDs must have 10 digits.")
    return utils.clean_customer_id(value)


def _target(value: str | int, prefix: str) -> str:
    target_id = str(value).strip().removeprefix(prefix + "/")
    if (
        not re.fullmatch(r"[0-9]{1,19}", target_id)
        or not 0 < int(target_id) <= 9223372036854775807
    ):
        raise _error("INVALID_ARGUMENT", f"Expected a positive {prefix} ID.")
    return f"{prefix}/{int(target_id)}"


def _targeting(geo_target_ids, language_id):
    geos = list(
        dict.fromkeys(
            _target(value, "geoTargetConstants")
            for value in (geo_target_ids or [])
        )
    )
    language = (
        _target(language_id, "languageConstants")
        if language_id is not None
        else None
    )
    return geos, language


def _client(login_customer_id):
    # Passing None preserves the factory's environment/default manager handling.
    if login_customer_id is not None:
        _customer_id(login_customer_id)
    return utils.get_googleads_client(login_customer_id=login_customer_id)


def _service(client, name):
    return utils.get_googleads_service_from_client(client, name)


def _reserve_planning_request(customer_id: str) -> None:
    with _planning_lock:
        now = time.monotonic()
        expired = [cid for cid, until in _planning_next.items() if until <= now]
        for cid in expired:
            del _planning_next[cid]
        remaining = _planning_next.get(customer_id, now) - now
        if remaining > 0:
            raise _error(
                "RATE_LIMITED",
                "Keyword Planner permits one request per second per customer. "
                "Wait before retrying.",
                retryable=True,
                retry_after_seconds=math.ceil(remaining * 1000) / 1000,
            )
        _planning_next[customer_id] = now + _PLANNING_INTERVAL


def _planning_call(client, method_name, request):
    # Construct the service before reserving a slot so channel setup cannot
    # delay one request into the next request's slot.
    method = getattr(_service(client, "KeywordPlanIdeaService"), method_name)
    _reserve_planning_request(request.customer_id)
    return method(request=request, retry=None, timeout=_TIMEOUT)


def _api_version(message) -> str:
    return next(
        part
        for part in type(message).__module__.split(".")
        if re.fullmatch(r"v[0-9]+", part)
    )


def _value(message, name: str):
    """Respect optional protobuf presence, including explicitly returned zero."""
    pb = type(message).pb(message)
    field = pb.DESCRIPTOR.fields_by_name.get(name)
    if field is None:
        return None
    if field.has_presence:
        if not pb.HasField(name):
            return None
    elif name not in {f.name for f, _ in pb.ListFields()}:
        # A non-optional scalar at its default has no distinguishable presence.
        return None
    value = getattr(message, name)
    if field.enum_type:
        return (
            value.name if value.name not in ("UNKNOWN", "UNSPECIFIED") else None
        )
    return value


def _money(micros, currency_code):
    if micros is None:
        return None
    return {
        "micros": micros,
        "amount": format(Decimal(micros) / Decimal(1000000), ".6f"),
        "currency_code": currency_code,
    }


def _currency_code(client, customer_id):
    # Planning historical responses do not carry a currency. Resolve it from
    # the same authenticated customer instead of assuming USD or EUR.
    rows = _service(client, "GoogleAdsService").search(
        customer_id=customer_id,
        query="SELECT customer.currency_code FROM customer LIMIT 1",
        retry=None,
        timeout=_TIMEOUT,
    )
    return next((row.customer.currency_code or None for row in rows), None)


def _historical_options(request, start_month, end_month):
    if (start_month is None) != (end_month is None):
        raise _error(
            "INVALID_ARGUMENT", "Provide both start_month and end_month."
        )
    if start_month is None:
        return
    if start_month > end_month or start_month.startswith("0000"):
        raise _error("INVALID_ARGUMENT", "Invalid historical month range.")
    options = request.historical_metrics_options
    if "year_month_range" not in type(options).meta.fields:
        raise _error(
            "UNSUPPORTED_API_VERSION",
            "The selected API version does not support historical date ranges.",
        )
    for boundary, text in (("start", start_month), ("end", end_month)):
        year, month = map(int, text.split("-"))
        target = getattr(options.year_month_range, boundary)
        target.year = year
        # MonthOfYear reserves 0 and 1 for UNSPECIFIED and UNKNOWN.
        target.month = month + 1


def _historical_metrics(metrics, currency_code):
    output = {
        "avg_monthly_searches": _value(metrics, "avg_monthly_searches"),
        "competition": _value(metrics, "competition"),
        "competition_index": _value(metrics, "competition_index"),
        "monthly_search_volumes": [
            {
                "year": _value(month, "year"),
                "month": _value(month, "month"),
                "monthly_searches": _value(month, "monthly_searches"),
            }
            for month in metrics.monthly_search_volumes
        ],
    }
    for name in ("low_top_of_page_bid", "high_top_of_page_bid", "average_cpc"):
        output[name] = _money(_value(metrics, name + "_micros"), currency_code)
    return output


def _history_request(client, type_name, cid, geos, language, network):
    request = client.get_type(type_name)
    request.customer_id = cid
    request.geo_target_constants.extend(geos)
    if language is not None:
        request.language = language
    request.keyword_plan_network = getattr(
        client.enums.KeywordPlanNetworkEnum, network
    )
    return request


@keyword_planner_mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@_handle_errors
@validate_call(config=ConfigDict(strict=True))
def generate_keyword_ideas(
    customer_id: str | int,
    seed_keywords: (
        Annotated[list[KeywordText], Field(min_length=1, max_length=20)] | None
    ) = None,
    website_url: str | None = None,
    geo_target_ids: GeoTargets | None = None,
    language_id: str | int | None = None,
    network: Network = "GOOGLE_SEARCH",
    page_size: Annotated[int, Field(ge=1, le=10000)] = 100,
    page_token: str | None = None,
    start_month: YearMonth | None = None,
    end_month: YearMonth | None = None,
    login_customer_id: str | int | None = None,
) -> dict[str, Any]:
    """Research keyword ideas from 1–20 keywords, an HTTP(S) URL, or both.

    geo_target_ids accepts IDs or geoTargetConstants/ID; omitted means worldwide.
    language_id accepts an ID or languageConstants/ID; omitted means all languages.
    Returns one page and next_page_token; reuse identical inputs for later pages.
    Optional start_month/end_month use YYYY-MM. Monetary amounts use account
    currency and retain micros. Unavailable metrics are null. Research only.
    """
    cid = _customer_id(customer_id)
    geos, language = _targeting(geo_target_ids, language_id)
    if not seed_keywords and not website_url:
        raise _error(
            "INVALID_ARGUMENT", "Provide seed_keywords or website_url."
        )
    if website_url is not None:
        try:
            url = urlsplit(website_url)
            valid = (
                url.scheme in ("http", "https")
                and url.hostname
                and not url.username
                and not url.password
                and not any(char.isspace() for char in website_url)
            )
        except ValueError:
            valid = False
        if not valid:
            raise _error("INVALID_ARGUMENT", "Provide an HTTP(S) website URL.")
    client = _client(login_customer_id)
    request = _history_request(
        client, "GenerateKeywordIdeasRequest", cid, geos, language, network
    )
    if seed_keywords and website_url:
        request.keyword_and_url_seed.keywords.extend(seed_keywords)
        request.keyword_and_url_seed.url = website_url
    elif seed_keywords:
        request.keyword_seed.keywords.extend(seed_keywords)
    else:
        request.url_seed.url = website_url
    request.page_size = page_size
    if page_token:
        request.page_token = page_token
    _historical_options(request, start_month, end_month)
    currency = _currency_code(client, cid)
    pager = _planning_call(client, "generate_keyword_ideas", request)
    # Do not iterate the pager's results: that automatically fetches more pages
    # and would bypass the rate limiter. The first page is already fetched.
    page = next(pager.pages)
    return {
        "api_version": _api_version(request),
        "currency_code": currency,
        "results": [
            {
                "text": result.text,
                "close_variants": list(result.close_variants),
                "metrics": _historical_metrics(
                    result.keyword_idea_metrics, currency
                ),
            }
            for result in page.results
        ],
        "next_page_token": page.next_page_token or None,
        "total_size": _value(page, "total_size"),
    }


@keyword_planner_mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@_handle_errors
@validate_call(config=ConfigDict(strict=True))
def get_historical_metrics(
    customer_id: str | int,
    keywords: Annotated[
        list[KeywordText], Field(min_length=1, max_length=10000)
    ],
    geo_target_ids: GeoTargets | None = None,
    language_id: str | int | None = None,
    network: Network = "GOOGLE_SEARCH",
    start_month: YearMonth | None = None,
    end_month: YearMonth | None = None,
    login_customer_id: str | int | None = None,
) -> dict[str, Any]:
    """Research historical volume, competition and bid estimates for keywords.

    Omitted geos/language mean worldwide/all languages. Optional inclusive
    start_month/end_month use YYYY-MM; Google may return only available months.
    Google can merge close variants or omit keywords without available data.
    Monetary amounts use account currency and retain micros. Research only.
    """
    cid = _customer_id(customer_id)
    geos, language = _targeting(geo_target_ids, language_id)
    client = _client(login_customer_id)
    request = _history_request(
        client,
        "GenerateKeywordHistoricalMetricsRequest",
        cid,
        geos,
        language,
        network,
    )
    request.keywords.extend(keywords)
    _historical_options(request, start_month, end_month)
    request.historical_metrics_options.include_average_cpc = True
    currency = _currency_code(client, cid)
    response = _planning_call(
        client, "generate_keyword_historical_metrics", request
    )
    return {
        "api_version": _api_version(request),
        "currency_code": currency,
        "results": [
            {
                "text": result.text,
                "close_variants": list(result.close_variants),
                "metrics": _historical_metrics(
                    result.keyword_metrics, currency
                ),
            }
            for result in response.results
        ],
    }


@keyword_planner_mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@_handle_errors
@validate_call(config=ConfigDict(strict=True))
def get_keyword_forecast(
    customer_id: str | int,
    keywords: Annotated[
        list[ForecastKeyword], Field(min_length=1, max_length=10000)
    ],
    start_date: str,
    end_date: str,
    geo_target_ids: GeoTargets | None = None,
    language_id: str | int | None = None,
    bidding_strategy: Literal["MANUAL_CPC", "MAXIMIZE_CLICKS"] = "MANUAL_CPC",
    max_cpc_bid_micros: PositiveMicros | None = None,
    daily_budget_micros: PositiveMicros | None = None,
    login_customer_id: str | int | None = None,
) -> dict[str, Any]:
    """Forecast aggregate performance without creating any Google Ads entities.

    Each keyword has text and match_type (EXACT, PHRASE or BROAD). Dates must be
    YYYY-MM-DD, start in the future, and end within one year in account timezone.
    MANUAL_CPC requires max_cpc_bid_micros; daily_budget_micros is optional.
    MAXIMIZE_CLICKS requires daily_budget_micros; max_cpc_bid_micros is a ceiling.
    Bids/budgets are in account-currency micros. Omitted targeting is worldwide
    and all languages. v25/v26 return clicks, cost and average CPC at campaign
    level; impressions and CTR are unavailable and returned as null.
    """
    cid = _customer_id(customer_id)
    geos, language = _targeting(geo_target_ids, language_id)
    try:
        dates = [date.fromisoformat(value) for value in (start_date, end_date)]
        valid = (
            all(
                re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)
                for value in (start_date, end_date)
            )
            and dates[0] <= dates[1]
        )
    except ValueError:
        valid = False
    if not valid:
        raise _error(
            "INVALID_ARGUMENT", "Provide an ordered YYYY-MM-DD date range."
        )
    # Future/horizon validation belongs to Google, which knows the account's
    # timezone. The server/container timezone may differ by a calendar day.
    if bidding_strategy == "MANUAL_CPC" and max_cpc_bid_micros is None:
        raise _error(
            "INVALID_ARGUMENT", "MANUAL_CPC requires max_cpc_bid_micros."
        )
    if bidding_strategy == "MAXIMIZE_CLICKS" and daily_budget_micros is None:
        raise _error(
            "INVALID_ARGUMENT", "MAXIMIZE_CLICKS requires daily_budget_micros."
        )
    client = _client(login_customer_id)
    request = client.get_type("GenerateKeywordForecastMetricsRequest")
    request.customer_id = cid
    request.forecast_period.start_date = start_date
    request.forecast_period.end_date = end_date
    campaign = request.campaign
    campaign.geo_target_constants.extend(geos)
    if language:
        campaign.language_constants.append(language)
    if bidding_strategy == "MANUAL_CPC":
        bidding = campaign.bidding_strategy.manual_cpc_bidding_strategy
        bidding.max_cpc_bid_micros = max_cpc_bid_micros
        if daily_budget_micros is not None:
            bidding.daily_budget_micros = daily_budget_micros
    else:
        bidding = campaign.bidding_strategy.maximize_clicks_bidding_strategy
        bidding.daily_target_spend_micros = daily_budget_micros
        if max_cpc_bid_micros is not None:
            bidding.max_cpc_bid_ceiling_micros = max_cpc_bid_micros
    ad_group = client.get_type("ForecastAdGroup")
    for keyword in keywords:
        info = client.get_type("KeywordInfo")
        info.text = keyword.text
        info.match_type = getattr(
            client.enums.KeywordMatchTypeEnum, keyword.match_type
        )
        ad_group.keywords.append(info)
    campaign.ad_groups.append(ad_group)
    currency = _currency_code(client, cid)
    response = _planning_call(
        client, "generate_keyword_forecast_metrics", request
    )
    metrics = response.campaign_forecast_metrics
    return {
        "api_version": _api_version(request),
        "currency_code": currency,
        "forecast_period": {"start_date": start_date, "end_date": end_date},
        "metrics_scope": "campaign",
        "metrics": {
            "impressions": _value(metrics, "impressions"),
            "clicks": _value(metrics, "clicks"),
            "cost": _money(_value(metrics, "cost_micros"), currency),
            "average_cpc": _money(
                _value(metrics, "average_cpc_micros"), currency
            ),
            "ctr": _value(metrics, "ctr"),
        },
        "unsupported_metrics": [
            name
            for name in ("impressions", "ctr")
            if name not in type(metrics).meta.fields
        ],
    }


@keyword_planner_mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
@_handle_errors
@validate_call(config=ConfigDict(strict=True))
def search_geo_targets(
    location_names: Annotated[
        list[
            Annotated[
                str, StringConstraints(strip_whitespace=True, min_length=1)
            ]
        ],
        Field(min_length=1, max_length=25),
    ],
    country_code: Annotated[str, Field(pattern=r"^[A-Za-z]{2}$")] | None = None,
    locale: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1)
    ] = "en",
    login_customer_id: str | int | None = None,
) -> dict[str, Any]:
    """Find Google Ads geographic IDs by up to 25 location names.

    Optional country_code restricts suggestions to a two-letter ISO country.
    locale requests localized names; Google may fall back to English.
    No customer_id is required by this read-only constants service.
    """
    client = _client(login_customer_id)
    request = client.get_type("SuggestGeoTargetConstantsRequest")
    request.location_names.names.extend(location_names)
    request.locale = locale
    if country_code:
        request.country_code = country_code.upper()
    response = _service(
        client, "GeoTargetConstantService"
    ).suggest_geo_target_constants(
        request=request, retry=None, timeout=_TIMEOUT
    )
    return {
        "api_version": _api_version(request),
        "results": [
            {
                "id": _value(suggestion.geo_target_constant, "id"),
                "resource_name": suggestion.geo_target_constant.resource_name,
                "name": _value(suggestion.geo_target_constant, "name"),
                "canonical_name": _value(
                    suggestion.geo_target_constant, "canonical_name"
                ),
                "country_code": _value(
                    suggestion.geo_target_constant, "country_code"
                ),
                "target_type": _value(
                    suggestion.geo_target_constant, "target_type"
                ),
                "status": _value(suggestion.geo_target_constant, "status"),
            }
            for suggestion in response.geo_target_constant_suggestions
        ],
    }
