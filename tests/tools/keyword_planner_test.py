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

"""Mocked RPC tests with real SDK messages, presence and MCP input validation."""

from concurrent.futures import ThreadPoolExecutor
import importlib
import importlib.util
import json
import unittest
from unittest.mock import MagicMock, patch

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from google.ads.googleads.client import GoogleAdsClient
from google.ads.googleads.errors import GoogleAdsException
from google.api_core import exceptions as api_errors
from google.auth.credentials import AnonymousCredentials
from google.auth.exceptions import RefreshError
from jsonschema import Draft202012Validator, ValidationError

from ads_mcp.config import ToolsConfig
from ads_mcp.coordinator import initialize_and_mount_tools
from ads_mcp.tools import keyword_planner as kp

NAMES = {
    "generate_keyword_ideas",
    "get_historical_metrics",
    "get_keyword_forecast",
    "search_geo_targets",
}


def sdk_client(version=None):
    # Anonymous credentials never access ADC, OAuth storage or the network.
    return GoogleAdsClient(
        credentials=AnonymousCredentials(),
        developer_token="synthetic-test-token",
        use_proto_plus=True,
        version=version,
    )


class TestKeywordPlanner(unittest.TestCase):
    def setUp(self):
        self.sdk = sdk_client()
        self.planner = MagicMock(
            spec_set=[
                "generate_keyword_ideas",
                "generate_keyword_historical_metrics",
                "generate_keyword_forecast_metrics",
            ]
        )
        self.geo = MagicMock(spec_set=["suggest_geo_target_constants"])
        self.ads = MagicMock(spec_set=["search"])
        self.ads.search.return_value = [
            self.message("GoogleAdsRow", customer={"currency_code": "EUR"})
        ]
        self.services = {
            "KeywordPlanIdeaService": self.planner,
            "GoogleAdsService": self.ads,
            "GeoTargetConstantService": self.geo,
        }
        self.client_factory = self.enterContext(
            patch.object(
                kp.utils, "get_googleads_client", return_value=self.sdk
            )
        )
        self.service_factory = self.enterContext(
            patch.object(
                kp.utils,
                "get_googleads_service_from_client",
                side_effect=lambda client, name: self.services[name],
            )
        )
        self.reserve = self.enterContext(
            patch.object(kp, "_reserve_planning_request")
        )
        self.set_ideas()
        self.planner.generate_keyword_historical_metrics.return_value = (
            self.message("GenerateKeywordHistoricalMetricsResponse")
        )
        self.planner.generate_keyword_forecast_metrics.return_value = (
            self.message("GenerateKeywordForecastMetricsResponse")
        )
        self.geo.suggest_geo_target_constants.return_value = self.message(
            "SuggestGeoTargetConstantsResponse"
        )

    def message(self, name, **values):
        message = self.sdk.get_type(name)
        for key, value in values.items():
            setattr(message, key, value)
        return message

    def set_ideas(self, **values):
        # A second page must never be fetched implicitly.
        page = self.message("GenerateKeywordIdeaResponse", **values)
        self.next_page = MagicMock(
            side_effect=AssertionError("Unexpected page fetch")
        )

        pagers = importlib.import_module(
            f"google.ads.googleads.{kp._api_version(page)}.services.services."
            "keyword_plan_idea_service.pagers"
        )
        self.planner.generate_keyword_ideas.return_value = (
            pagers.GenerateKeywordIdeasPager(
                method=self.next_page,
                request=self.sdk.get_type("GenerateKeywordIdeasRequest"),
                response=page,
                retry=None,
                timeout=30,
            )
        )

    def forecast(self, **overrides):
        args = {
            "customer_id": "1234567890",
            "keywords": [{"text": "space travel", "match_type": "EXACT"}],
            "start_date": "2027-01-01",
            "end_date": "2027-01-31",
            "max_cpc_bid_micros": 1500000,
        }
        return kp.get_keyword_forecast(**(args | overrides))

    def assert_rpc_options(self, method):
        self.assertEqual(method.call_args.kwargs["retry"], None)
        self.assertEqual(method.call_args.kwargs["timeout"], 30)

    def test_ideas_seed_variants(self):
        cases = [
            ({"seed_keywords": ["space travel"]}, "keyword_seed"),
            ({"website_url": "https://example.com"}, "url_seed"),
            (
                {
                    "seed_keywords": ["space travel"],
                    "website_url": "https://example.com",
                },
                "keyword_and_url_seed",
            ),
        ]
        for args, seed in cases:
            with self.subTest(seed=seed):
                self.set_ideas()
                kp.generate_keyword_ideas("123-456-7890", **args)
                request = self.planner.generate_keyword_ideas.call_args.kwargs[
                    "request"
                ]
                self.assertEqual(
                    type(request).pb(request).WhichOneof("seed"), seed
                )
                self.assertEqual(request.customer_id, "1234567890")
                self.assertEqual(
                    request.keyword_plan_network.name, "GOOGLE_SEARCH"
                )
                self.assertEqual(list(request.geo_target_constants), [])
                self.assertFalse(type(request).pb(request).HasField("language"))
                self.assert_rpc_options(self.planner.generate_keyword_ideas)

    def test_ideas_metrics_targeting_and_single_page(self):
        self.set_ideas(
            results=[
                {
                    "text": "space travel",
                    "close_variants": ["space travels"],
                    "keyword_idea_metrics": {
                        "avg_monthly_searches": 500,
                        "competition": "HIGH",
                        "competition_index": 75,
                        "low_top_of_page_bid_micros": 1234567,
                        "high_top_of_page_bid_micros": 4000000,
                        "monthly_search_volumes": [
                            {
                                "year": 2026,
                                "month": "JANUARY",
                                "monthly_searches": 0,
                            },
                            {"year": 2026, "month": "FEBRUARY"},
                        ],
                    },
                }
            ],
            next_page_token="synthetic-next-page",
            total_size=42,
        )
        result = kp.generate_keyword_ideas(
            "1234567890",
            seed_keywords=["space travel"],
            geo_target_ids=[2840, "geoTargetConstants/2840", "2124"],
            language_id="languageConstants/1000",
            network="GOOGLE_SEARCH_AND_PARTNERS",
            page_size=20,
            page_token="synthetic-previous-page",
            login_customer_id="987-654-3210",
            start_month="2026-01",
            end_month="2026-02",
        )
        request = self.planner.generate_keyword_ideas.call_args.kwargs[
            "request"
        ]
        self.assertEqual(
            list(request.geo_target_constants),
            ["geoTargetConstants/2840", "geoTargetConstants/2124"],
        )
        self.assertEqual(request.language, "languageConstants/1000")
        self.assertEqual(
            request.keyword_plan_network.name, "GOOGLE_SEARCH_AND_PARTNERS"
        )
        self.assertEqual(request.page_size, 20)
        self.assertEqual(request.page_token, "synthetic-previous-page")
        self.assertEqual(
            request.historical_metrics_options.year_month_range.start.month.name,
            "JANUARY",
        )
        self.client_factory.assert_called_once_with(
            login_customer_id="987-654-3210"
        )
        self.next_page.assert_not_called()
        self.assertEqual(result["next_page_token"], "synthetic-next-page")
        self.assertEqual(result["total_size"], 42)
        metrics = result["results"][0]["metrics"]
        self.assertEqual(metrics["avg_monthly_searches"], 500)
        self.assertEqual(metrics["competition"], "HIGH")
        self.assertEqual(metrics["competition_index"], 75)
        self.assertEqual(
            metrics["low_top_of_page_bid"],
            {"micros": 1234567, "amount": "1.234567", "currency_code": "EUR"},
        )
        self.assertEqual(
            metrics["monthly_search_volumes"][0]["monthly_searches"], 0
        )
        self.assertIsNone(
            metrics["monthly_search_volumes"][1]["monthly_searches"]
        )
        self.reserve.assert_called_once_with("1234567890")
        json.dumps(result, allow_nan=False)

    def test_historical_metrics_dates_presence_and_close_variants(self):
        self.planner.generate_keyword_historical_metrics.return_value = (
            self.message(
                "GenerateKeywordHistoricalMetricsResponse",
                results=[
                    {
                        "text": "space travel",
                        "close_variants": ["space travels"],
                        "keyword_metrics": {
                            "avg_monthly_searches": 0,
                            "competition_index": 0,
                            "low_top_of_page_bid_micros": 0,
                            "average_cpc_micros": 1000001,
                        },
                    },
                    {"text": "unknown term"},
                ],
            )
        )
        result = kp.get_historical_metrics(
            1234567890,
            ["space travel", "space travels", "unknown term"],
            geo_target_ids=[2840],
            language_id=1000,
            start_month="2025-12",
            end_month="2026-02",
        )
        request = (
            self.planner.generate_keyword_historical_metrics.call_args.kwargs[
                "request"
            ]
        )
        self.assertEqual(len(request.keywords), 3)
        self.assertEqual(
            request.historical_metrics_options.year_month_range.start.month.name,
            "DECEMBER",
        )
        self.assertEqual(
            request.historical_metrics_options.year_month_range.end.month.name,
            "FEBRUARY",
        )
        self.assertTrue(request.historical_metrics_options.include_average_cpc)
        metrics = result["results"][0]["metrics"]
        self.assertEqual(metrics["avg_monthly_searches"], 0)
        self.assertEqual(metrics["competition_index"], 0)
        self.assertEqual(metrics["low_top_of_page_bid"]["amount"], "0.000000")
        self.assertEqual(metrics["average_cpc"]["amount"], "1.000001")
        self.assertIsNone(metrics["high_top_of_page_bid"])
        self.assertEqual(
            result["results"][0]["close_variants"], ["space travels"]
        )
        missing = result["results"][1]["metrics"]
        for key in (
            "avg_monthly_searches",
            "competition",
            "competition_index",
            "low_top_of_page_bid",
        ):
            self.assertIsNone(missing[key])
        self.assert_rpc_options(
            self.planner.generate_keyword_historical_metrics
        )

    def test_forecast_manual_cpc_and_all_match_types(self):
        self.planner.generate_keyword_forecast_metrics.return_value = (
            self.message(
                "GenerateKeywordForecastMetricsResponse",
                campaign_forecast_metrics={
                    "clicks": 12.5,
                    "cost_micros": 24000001,
                    "average_cpc_micros": 1920000,
                },
            )
        )
        result = self.forecast(
            keywords=[
                {"text": "space travel", "match_type": match}
                for match in ("BROAD", "PHRASE", "EXACT")
            ],
            geo_target_ids=[2840],
            language_id=1000,
            daily_budget_micros=10000000,
        )
        request = (
            self.planner.generate_keyword_forecast_metrics.call_args.kwargs[
                "request"
            ]
        )
        self.assertEqual(request.forecast_period.start_date, "2027-01-01")
        self.assertEqual(request.forecast_period.end_date, "2027-01-31")
        self.assertEqual(
            list(request.campaign.geo_target_constants),
            ["geoTargetConstants/2840"],
        )
        self.assertEqual(
            list(request.campaign.language_constants),
            ["languageConstants/1000"],
        )
        self.assertEqual(
            [k.match_type.name for k in request.campaign.ad_groups[0].keywords],
            ["BROAD", "PHRASE", "EXACT"],
        )
        bid = request.campaign.bidding_strategy.manual_cpc_bidding_strategy
        self.assertEqual(bid.max_cpc_bid_micros, 1500000)
        self.assertEqual(bid.daily_budget_micros, 10000000)
        self.assertEqual(result["metrics_scope"], "campaign")
        self.assertEqual(result["metrics"]["clicks"], 12.5)
        self.assertEqual(result["metrics"]["cost"]["amount"], "24.000001")
        self.assertEqual(result["metrics"]["average_cpc"]["micros"], 1920000)
        self.assertIsNone(result["metrics"]["impressions"])
        self.assertIsNone(result["metrics"]["ctr"])
        self.assertEqual(result["unsupported_metrics"], ["impressions", "ctr"])
        self.assert_rpc_options(self.planner.generate_keyword_forecast_metrics)
        self.assertEqual(
            {call.args[1] for call in self.service_factory.call_args_list},
            {"GoogleAdsService", "KeywordPlanIdeaService"},
        )

    def test_forecast_maximize_clicks(self):
        self.forecast(
            bidding_strategy="MAXIMIZE_CLICKS", daily_budget_micros=5000000
        )
        request = (
            self.planner.generate_keyword_forecast_metrics.call_args.kwargs[
                "request"
            ]
        )
        bid = request.campaign.bidding_strategy.maximize_clicks_bidding_strategy
        self.assertEqual(bid.daily_target_spend_micros, 5000000)
        self.assertEqual(bid.max_cpc_bid_ceiling_micros, 1500000)

    def test_forecast_no_metrics_and_zero(self):
        result = self.forecast()
        self.assertTrue(
            all(value is None for value in result["metrics"].values())
        )
        self.planner.generate_keyword_forecast_metrics.return_value.campaign_forecast_metrics.clicks = (
            0
        )
        self.planner.generate_keyword_forecast_metrics.return_value.campaign_forecast_metrics.cost_micros = (
            0
        )
        result = self.forecast()
        self.assertEqual(result["metrics"]["clicks"], 0)
        self.assertEqual(result["metrics"]["cost"]["micros"], 0)
        self.assertIsNone(result["metrics"]["average_cpc"])

    def test_search_geo_targets(self):
        self.geo.suggest_geo_target_constants.return_value = self.message(
            "SuggestGeoTargetConstantsResponse",
            geo_target_constant_suggestions=[
                {
                    "geo_target_constant": {
                        "id": 1023191,
                        "resource_name": "geoTargetConstants/1023191",
                        "name": "Vienna",
                        "canonical_name": "Vienna,Austria",
                        "country_code": "AT",
                        "target_type": "City",
                        "status": "ENABLED",
                    }
                },
                {
                    "geo_target_constant": {
                        "resource_name": "geoTargetConstants/99999"
                    }
                },
            ],
        )
        result = kp.search_geo_targets(
            ["Vienna"],
            country_code="at",
            locale="de",
            login_customer_id=9876543210,
        )
        request = self.geo.suggest_geo_target_constants.call_args.kwargs[
            "request"
        ]
        self.assertEqual(request.country_code, "AT")
        self.assertEqual(request.locale, "de")
        self.assertEqual(list(request.location_names.names), ["Vienna"])
        self.assertEqual(result["results"][0]["id"], 1023191)
        self.assertEqual(
            result["results"][0]["canonical_name"], "Vienna,Austria"
        )
        self.assertEqual(result["results"][0]["target_type"], "City")
        self.assertEqual(result["results"][0]["status"], "ENABLED")
        self.assertIsNone(result["results"][1]["status"])
        self.client_factory.assert_called_once_with(
            login_customer_id=9876543210
        )
        self.ads.search.assert_not_called()
        self.reserve.assert_not_called()
        self.assert_rpc_options(self.geo.suggest_geo_target_constants)

    def test_invalid_ideas_inputs(self):
        cases = [
            {},
            {"seed_keywords": []},
            {"seed_keywords": [" "]},
            {"seed_keywords": ["x"] * 21},
            {"seed_keywords": "x"},
            {"website_url": "file:///private/file"},
            {"website_url": "https://user:password@example.com"},
            {"website_url": "https://example.com/with space"},
            {"website_url": "https://[invalid"},
            {"seed_keywords": ["x"], "page_size": 0},
            {"seed_keywords": ["x"], "page_size": 10001},
            {"seed_keywords": ["x"], "network": "UNKNOWN"},
        ]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(ToolError):
                kp.generate_keyword_ideas("1234567890", **args)
        self.planner.generate_keyword_ideas.assert_not_called()

    def test_invalid_historical_inputs(self):
        cases = [
            {"keywords": []},
            {"keywords": ["x"] * 10001},
            {"keywords": ["x" * 81]},
            {"customer_id": "abc1234567890"},
            {"customer_id": True},
            {"geo_target_ids": ["AT"]},
            {"geo_target_ids": ["9" * 100]},
            {"geo_target_ids": ["languageConstants/1000"]},
            {"geo_target_ids": [1] * 11},
            {"language_id": 0},
            {"login_customer_id": "bad"},
            {"start_month": "2026-01"},
            {"start_month": "2026-13", "end_month": "2026-14"},
            {"start_month": "2026-02", "end_month": "2026-01"},
            {"start_month": "0000-01", "end_month": "2026-01"},
        ]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(ToolError):
                kp.get_historical_metrics(
                    **({"customer_id": "1234567890", "keywords": ["x"]} | args)
                )
        self.planner.generate_keyword_historical_metrics.assert_not_called()
        self.ads.search.assert_not_called()

    def test_invalid_forecast_inputs(self):
        cases = [
            {"keywords": []},
            {"keywords": ["x"]},
            {"keywords": [{"text": "x", "match_type": "INVALID"}]},
            {"keywords": [{"text": "x", "bid": 1}]},
            {"start_date": "2027-02-01", "end_date": "2027-01-01"},
            {"start_date": "2027-02-30"},
            {"start_date": "20270101"},
            {"max_cpc_bid_micros": None},
            {"max_cpc_bid_micros": 0},
            {"max_cpc_bid_micros": -1},
            {"max_cpc_bid_micros": 1.5},
            {"max_cpc_bid_micros": 2**63},
            {"bidding_strategy": "MAXIMIZE_CLICKS"},
            {"bidding_strategy": "TARGET_CPA"},
        ]
        for args in cases:
            with self.subTest(args=args), self.assertRaises(ToolError):
                self.forecast(**args)
        self.planner.generate_keyword_forecast_metrics.assert_not_called()
        self.client_factory.assert_not_called()

    def test_invalid_geo_inputs(self):
        for args in (
            {"location_names": []},
            {"location_names": [" "]},
            {"location_names": ["x"] * 26},
            {"country_code": "AUT"},
            {"locale": ""},
        ):
            with self.subTest(args=args), self.assertRaises(ToolError):
                kp.search_geo_targets(**({"location_names": ["Vienna"]} | args))
        self.client_factory.assert_not_called()

    def test_permission_errors_all_four_tools(self):
        failure = self.message("GoogleAdsFailure")
        error = self.message("GoogleAdsError")
        error.message = "Private request data that must not be echoed"
        error.error_code.authorization_error = "USER_PERMISSION_DENIED"
        failure.errors.append(error)
        exception = GoogleAdsException(
            MagicMock(), None, failure, "synthetic-request-id"
        )
        calls = [
            (
                self.planner.generate_keyword_ideas,
                lambda: kp.generate_keyword_ideas(
                    "1234567890", seed_keywords=["x"]
                ),
            ),
            (
                self.planner.generate_keyword_historical_metrics,
                lambda: kp.get_historical_metrics("1234567890", ["x"]),
            ),
            (self.planner.generate_keyword_forecast_metrics, self.forecast),
            (
                self.geo.suggest_geo_target_constants,
                lambda: kp.search_geo_targets(["Vienna"]),
            ),
        ]
        for method, call in calls:
            method.side_effect = exception
            with (
                self.subTest(method=method),
                self.assertRaises(ToolError) as raised,
            ):
                call()
            result = json.loads(str(raised.exception))["error"]
            self.assertEqual(
                result["api_error_codes"], ["USER_PERMISSION_DENIED"]
            )
            self.assertEqual(result["request_id"], "synthetic-request-id")
            self.assertFalse(result["retryable"])
            self.assertNotIn("Private request data", str(raised.exception))
            method.side_effect = None

    def test_transport_quota_and_authentication_errors(self):
        for exception, retryable in (
            (api_errors.PermissionDenied("private"), False),
            (api_errors.ResourceExhausted("private"), True),
            (api_errors.DeadlineExceeded("private"), True),
            (RefreshError("private token"), False),
        ):
            self.client_factory.side_effect = exception
            with (
                self.subTest(exception=exception),
                self.assertRaises(ToolError) as raised,
            ):
                kp.search_geo_targets(["Vienna"])
            result = json.loads(str(raised.exception))["error"]
            self.assertEqual(result["retryable"], retryable)
            self.assertNotIn("private", str(raised.exception))

    def test_currency_lookup_errors_do_not_call_planner(self):
        self.ads.search.side_effect = api_errors.PermissionDenied(
            "private account"
        )
        with self.assertRaises(ToolError):
            kp.get_historical_metrics("1234567890", ["x"])
        self.planner.generate_keyword_historical_metrics.assert_not_called()

    def test_unknown_currency_is_not_invented_and_large_micros_are_exact(self):
        self.ads.search.return_value = []
        self.planner.generate_keyword_forecast_metrics.return_value.campaign_forecast_metrics.cost_micros = (
            9223372036854775807
        )
        result = self.forecast()
        self.assertIsNone(result["currency_code"])
        self.assertEqual(
            result["metrics"]["cost"],
            {
                "micros": 9223372036854775807,
                "amount": "9223372036854.775807",
                "currency_code": None,
            },
        )

    def test_supported_v25_and_v26_requests_use_matching_sdk_types(self):
        for version in ("v25", "v26"):
            if (
                importlib.util.find_spec(f"google.ads.googleads.{version}")
                is None
            ):
                continue  # SDK 33 provides v25; SDK 35 additionally provides v26.
            self.sdk = sdk_client(version)
            with self.subTest(version=version):
                self.set_ideas()
                self.planner.generate_keyword_historical_metrics.return_value = self.message(
                    "GenerateKeywordHistoricalMetricsResponse"
                )
                self.planner.generate_keyword_forecast_metrics.return_value = (
                    self.message("GenerateKeywordForecastMetricsResponse")
                )
                self.geo.suggest_geo_target_constants.return_value = (
                    self.message("SuggestGeoTargetConstantsResponse")
                )
                self.client_factory.return_value = self.sdk
                outputs = [
                    kp.generate_keyword_ideas(
                        "1234567890", seed_keywords=["x"]
                    ),
                    kp.get_historical_metrics("1234567890", ["x"]),
                    self.forecast(),
                    kp.search_geo_targets(["Vienna"]),
                ]
                self.assertTrue(
                    all(output["api_version"] == version for output in outputs)
                )


class TestPlanningRateLimit(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(kp._planning_next, {}, clear=True))

    def test_customer_is_shared_across_methods_and_expires(self):
        with patch.object(
            kp.time, "monotonic", side_effect=[100, 100.2, 100.2, 101.05]
        ):
            kp._reserve_planning_request("1234567890")
            with self.assertRaises(ToolError) as raised:
                kp._reserve_planning_request("1234567890")
            error = json.loads(str(raised.exception))["error"]
            self.assertEqual(error["code"], "RATE_LIMITED")
            self.assertGreater(error["retry_after_seconds"], 0)
            kp._reserve_planning_request("9876543210")
            kp._reserve_planning_request("1234567890")
        self.assertLessEqual(len(kp._planning_next), 2)

    def test_concurrent_requests_allow_one(self):
        def reserve(_):
            try:
                kp._reserve_planning_request("1234567890")
                return True
            except ToolError:
                return False

        with patch.object(kp.time, "monotonic", return_value=100):
            with ThreadPoolExecutor(max_workers=8) as executor:
                outcomes = list(executor.map(reserve, range(16)))
        self.assertEqual(sum(outcomes), 1)


class TestKeywordPlannerRegistration(unittest.IsolatedAsyncioTestCase):
    async def test_default_registration_schemas_and_annotations(self):
        with patch(
            "ads_mcp.config.ToolsConfig.load", return_value=ToolsConfig()
        ):
            parent = FastMCP("Test Parent")
            initialize_and_mount_tools(parent)
        tools = {tool.name: tool for tool in await parent.list_tools()}
        for name in NAMES:
            tool = tools["keyword_planner_" + name]
            self.assertTrue(tool.annotations.read_only_hint)
            self.assertNotIn("validate_only", tool.parameters["properties"])
            Draft202012Validator.check_schema(tool.parameters)
        # All existing categories still mount alongside the new namespace.
        for name in (
            "search_search",
            "metadata_get_resource_metadata",
            "assets_create_asset",
            "assets_upload_video_asset",
            "labels_manage_labels",
            "labels_manage_label_associations",
        ):
            self.assertIn(name, tools)

    async def test_configuration_disable_prefix_and_tool_permissions(self):
        configs = [
            ({"keyword_planner": False}, set()),
            ({"search": True}, set()),
            (
                {
                    "keyword_planner": {
                        "prefix": "research",
                        "enabled_tools": [
                            "get_historical_metrics",
                            {"search_geo_targets": True},
                            {"get_keyword_forecast": False},
                        ],
                    }
                },
                {
                    "research_get_historical_metrics",
                    "research_search_geo_targets",
                },
            ),
            ({"keyword_planner": {"prefix": ""}}, NAMES),
        ]
        for namespaces, expected in configs:
            # Mounting filters singleton sub-servers in place. Restore them so
            # permission tests cannot disable tools for later tests.
            with (
                self.subTest(config=namespaces),
                patch.dict(kp.keyword_planner_mcp.local_provider._components),
                patch(
                    "ads_mcp.config.ToolsConfig.load",
                    return_value=ToolsConfig({"namespaces": namespaces}),
                ),
            ):
                parent = FastMCP("Test Parent")
                initialize_and_mount_tools(parent)
                names = {tool.name for tool in await parent.list_tools()}
                self.assertEqual(names - {"search_search"}, expected)

    async def test_schema_rejects_bad_lists_and_match_type(self):
        tools = {
            tool.name: tool
            for tool in await kp.keyword_planner_mcp.list_tools()
        }
        cases = [
            (
                "generate_keyword_ideas",
                {"customer_id": "1234567890", "seed_keywords": "x"},
            ),
            (
                "get_historical_metrics",
                {"customer_id": "1234567890", "keywords": []},
            ),
            (
                "get_keyword_forecast",
                {
                    "customer_id": "1234567890",
                    "keywords": [{"text": "x", "match_type": "INVALID"}],
                    "start_date": "2027-01-01",
                    "end_date": "2027-01-31",
                },
            ),
            (
                "search_geo_targets",
                {"location_names": [], "country_code": "AUT"},
            ),
        ]
        for name, args in cases:
            with self.subTest(name=name), self.assertRaises(ValidationError):
                Draft202012Validator(tools[name].parameters).validate(args)

    async def test_mcp_call_returns_structured_results(self):
        sdk = sdk_client()
        service = MagicMock(
            spec_set=[
                "suggest_geo_target_constants",
                "generate_keyword_ideas",
                "generate_keyword_historical_metrics",
                "generate_keyword_forecast_metrics",
                "search",
            ]
        )
        service.search.return_value = []
        service.suggest_geo_target_constants.return_value = sdk.get_type(
            "SuggestGeoTargetConstantsResponse"
        )
        service.generate_keyword_historical_metrics.return_value = sdk.get_type(
            "GenerateKeywordHistoricalMetricsResponse"
        )
        service.generate_keyword_forecast_metrics.return_value = sdk.get_type(
            "GenerateKeywordForecastMetricsResponse"
        )
        page = sdk.get_type("GenerateKeywordIdeaResponse")
        pagers = importlib.import_module(
            f"google.ads.googleads.{kp._api_version(page)}.services.services."
            "keyword_plan_idea_service.pagers"
        )
        service.generate_keyword_ideas.return_value = (
            pagers.GenerateKeywordIdeasPager(
                method=MagicMock(
                    side_effect=AssertionError("Unexpected page fetch")
                ),
                request=sdk.get_type("GenerateKeywordIdeasRequest"),
                response=page,
            )
        )
        with (
            patch.object(kp.utils, "get_googleads_client", return_value=sdk),
            patch.object(
                kp.utils,
                "get_googleads_service_from_client",
                return_value=service,
            ),
            patch.object(kp, "_reserve_planning_request"),
        ):
            async with Client(kp.keyword_planner_mcp) as client:
                for name, arguments in (
                    ("search_geo_targets", {"location_names": ["Vienna"]}),
                    (
                        "generate_keyword_ideas",
                        {
                            "customer_id": "1234567890",
                            "seed_keywords": ["space travel"],
                        },
                    ),
                    (
                        "get_historical_metrics",
                        {
                            "customer_id": "1234567890",
                            "keywords": ["space travel"],
                        },
                    ),
                    (
                        "get_keyword_forecast",
                        {
                            "customer_id": "1234567890",
                            "keywords": [{"text": "space travel"}],
                            "start_date": "2027-01-01",
                            "end_date": "2027-01-31",
                            "max_cpc_bid_micros": 1500000,
                        },
                    ),
                ):
                    with self.subTest(tool=name):
                        result = await client.call_tool(name, arguments)
                        data = result.structured_content
                        if name == "get_keyword_forecast":
                            self.assertEqual(data["metrics_scope"], "campaign")
                            self.assertIsNone(data["metrics"]["impressions"])
                        else:
                            self.assertEqual(data["results"], [])


if __name__ == "__main__":
    unittest.main()
