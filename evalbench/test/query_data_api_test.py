import concurrent.futures
import time
import unittest
from unittest.mock import patch, MagicMock
from requests.exceptions import HTTPError
from generators.models.query_data_api import QueryDataAPIGenerator
from google.api_core.exceptions import (
    ResourceExhausted,
    ServiceUnavailable,
    DeadlineExceeded,
)
from util.rate_limit import ResourceExhaustedError


class TestQueryDataAPIGenerator(unittest.TestCase):

    @patch('generators.models.query_data_api.gda')
    def test_init_sets_properties(self, mock_gda):
        mock_gda.DataChatServiceClient = MagicMock()
        config = {
            "project_id": "test-project",
            "location": "us-central1",
            "context": {"key": "value"}
        }
        generator = QueryDataAPIGenerator(config)
        self.assertEqual(generator.project_id, "test-project")
        self.assertEqual(generator.location, "us-central1")
        self.assertEqual(generator.context, {"key": "value"})
        self.assertEqual(
            generator.api_endpoint, "geminidataanalytics.googleapis.com"
        )
        self.assertEqual(generator.name, "query_data_api")
        mock_gda.DataChatServiceClient.assert_called_once_with(
            client_options={
                "api_endpoint": "geminidataanalytics.googleapis.com"
            }
        )

    @patch('generators.models.query_data_api.gda')
    def test_api_endpoint_accepts_google_hosts(self, mock_gda):
        mock_gda.DataChatServiceClient = MagicMock()
        for endpoint in [
            "geminidataanalytics.googleapis.com",
            "autopush-geminidataanalytics.googleapis.com",
            "staging-geminidataanalytics.googleapis.com",
            "us-central1.geminidataanalytics.googleapis.com",
            "test-geminidataanalytics.sandbox.googleapis.com",
            "autopush.geminidataanalytics.sandbox.googleapis.com",
        ]:
            with self.subTest(endpoint=endpoint):
                generator = QueryDataAPIGenerator({
                    "project_id": "p", "api_endpoint": endpoint,
                })
                self.assertEqual(generator.api_endpoint, endpoint)
                mock_gda.DataChatServiceClient.assert_called_with(
                    client_options={"api_endpoint": endpoint}
                )

    @patch('generators.models.query_data_api.gda')
    def test_api_endpoint_is_normalized(self, mock_gda):
        mock_gda.DataChatServiceClient = MagicMock()
        generator = QueryDataAPIGenerator({
            "project_id": "p",
            "api_endpoint": "  Autopush-GeminiDataAnalytics.googleapis.com \n",
        })
        self.assertEqual(
            generator.api_endpoint,
            "autopush-geminidataanalytics.googleapis.com",
        )

    @patch('generators.models.query_data_api.gda')
    def test_api_endpoint_rejects_untrusted_hosts(self, mock_gda):
        mock_gda.DataChatServiceClient = MagicMock()
        for endpoint in [
            # Arbitrary hosts.
            "attacker.example",
            "localhost",
            "169.254.169.254",
            # Suffix spoofing / lookalikes.
            "geminidataanalytics.googleapis.com.evil.example",
            "evilgeminidataanalytics.googleapis.com",
            "geminidataanalytics.googleapis.com.",
            "geminidataanalytics-googleapis.com",
            # Other Google APIs are still out of scope for this generator,
            # including their sandbox frontends.
            "sqladmin.googleapis.com",
            "sandbox.googleapis.com",
            "test-sqladmin.sandbox.googleapis.com",
            "geminidataanalytics.sqladmin.sandbox.googleapis.com",
            "geminidataanalytics-evil.sandbox.googleapis.com",
            "geminidataanalytics.evil.googleapis.com",
            # URL components that would break out of the f-string URL.
            "https://geminidataanalytics.googleapis.com",
            "geminidataanalytics.googleapis.com/evil",
            "geminidataanalytics.googleapis.com:8443",
            "geminidataanalytics.googleapis.com@attacker.example",
            "attacker.example#geminidataanalytics.googleapis.com",
            "attacker.example?geminidataanalytics.googleapis.com",
            "geminidataanalytics.googleapis.com\n.attacker.example",
            # Wrong types.
            123,
            ["geminidataanalytics.googleapis.com"],
        ]:
            with self.subTest(endpoint=endpoint):
                with self.assertRaises(ValueError):
                    QueryDataAPIGenerator({
                        "project_id": "p", "api_endpoint": endpoint,
                    })
        # No client may be constructed for a rejected endpoint.
        mock_gda.DataChatServiceClient.assert_not_called()

    @patch('generators.models.query_data_api.requests')
    @patch('generators.models.query_data_api.google.auth.default')
    @patch('generators.models.query_data_api.gda')
    def test_rest_path_never_reaches_untrusted_host(
        self, mock_gda, mock_auth_default, mock_requests
    ):
        mock_gda.DataChatServiceClient = MagicMock()
        with self.assertRaises(ValueError):
            QueryDataAPIGenerator({
                "project_id": "p",
                "use_rest_api": True,
                "api_endpoint": "attacker.example",
            })
        mock_auth_default.assert_not_called()
        mock_requests.post.assert_not_called()

    @patch('generators.models.query_data_api.gda')
    def test_project_id_and_location_accept_valid_identifiers(self, mock_gda):
        mock_gda.DataChatServiceClient = MagicMock()
        for project_id, location, expected_location in [
            ("test-project", "global", "global"),
            ("test-project", None, "global"),
            ("google.com:my-project", "us-central1", "us-central1"),
            ("google.com:1p-tank", "us", "us"),
            ("898603957982", "europe-west4", "europe-west4"),
        ]:
            with self.subTest(project_id=project_id, location=location):
                config = {"project_id": project_id}
                if location is not None:
                    config["location"] = location
                generator = QueryDataAPIGenerator(config)
                self.assertEqual(generator.project_id, project_id)
                self.assertEqual(generator.location, expected_location)

        # Explicit None for location in YAML also falls back to "global".
        generator = QueryDataAPIGenerator({
            "project_id": "test-project",
            "location": None,
        })
        self.assertEqual(generator.location, "global")

    @patch('generators.models.query_data_api.gda')
    def test_project_id_rejects_traversal_and_malformed_values(self, mock_gda):
        mock_gda.DataChatServiceClient = MagicMock()
        for bad_project_id in [
            "../v1alpha/projects/other-proj",
            "demo-proj/locations/global",
            "demo-proj?foo=bar",
            "demo-proj#frag",
            "demo-proj%2fother",
            "demo-proj:delete",
            "demo-proj\n",
            "",
            None,
            123,
        ]:
            with self.subTest(project_id=bad_project_id):
                with self.assertRaises(ValueError):
                    QueryDataAPIGenerator({"project_id": bad_project_id})
        mock_gda.DataChatServiceClient.assert_not_called()

    @patch('generators.models.query_data_api.gda')
    def test_location_rejects_traversal_and_malformed_values(self, mock_gda):
        mock_gda.DataChatServiceClient = MagicMock()
        for bad_location in [
            "global/dataAgents/victim-agent:delete?",
            "global/dataAgents/victim-agent:setIamPolicy#",
            "global/../../other-proj/locations/global/dataAgents/victim?",
            "global/../../../../v1/a2a/projects/other-proj/locations/global/agents/a1/v1/message:send#",
            "global:chat",
            "global?alt=json",
            "global#frag",
            "global%2f..",
            "",
            123,
        ]:
            with self.subTest(location=bad_location):
                with self.assertRaises(ValueError):
                    QueryDataAPIGenerator({
                        "project_id": "demo-proj",
                        "location": bad_location,
                    })
        mock_gda.DataChatServiceClient.assert_not_called()

    @patch('generators.models.query_data_api.requests')
    @patch('generators.models.query_data_api.google.auth.default')
    @patch('generators.models.query_data_api.gda')
    def test_rest_path_encodes_domain_scoped_project_and_disables_redirects(
        self, mock_gda, mock_auth_default, mock_requests
    ):
        mock_credentials = MagicMock()
        mock_credentials.token = "tok"
        mock_auth_default.return_value = (mock_credentials, "project-id")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"generatedQuery": "SELECT 1"}
        mock_requests.post.return_value = mock_resp

        generator = QueryDataAPIGenerator({
            "project_id": "google.com:my-proj",
            "location": "us-central1",
            "use_rest_api": True,
        })
        generator.generate_internal("Hello")

        mock_requests.post.assert_called_once()
        called_url = mock_requests.post.call_args.args[0]
        self.assertEqual(
            called_url,
            "https://geminidataanalytics.googleapis.com/v1beta/projects/"
            "google.com%3Amy-proj/locations/us-central1:queryData",
        )
        self.assertFalse(mock_requests.post.call_args.kwargs["allow_redirects"])

    @patch('generators.models.query_data_api.gda')
    def test_grpc_path_keeps_domain_scoped_project_unencoded(self, mock_gda):
        mock_client_instance = MagicMock()
        mock_gda.DataChatServiceClient.return_value = mock_client_instance

        generator = QueryDataAPIGenerator({
            "project_id": "google.com:my-proj",
            "location": "us-central1",
        })
        generator.generate_internal("Hello")

        self.assertEqual(
            mock_gda.QueryDataRequest.call_args.kwargs["parent"],
            "projects/google.com:my-proj/locations/us-central1",
        )

    @patch('generators.models.query_data_api.requests')
    @patch('generators.models.query_data_api.google.auth.default')
    @patch('generators.models.query_data_api.gda')
    def test_rest_path_blocks_post_init_mutation_before_fetching_credentials(
        self, mock_gda, mock_auth_default, mock_requests
    ):
        # Covers both post-init mutation and bypassing __init__ via __new__.
        for attrs in [
            {
                "api_endpoint": "geminidataanalytics.googleapis.com",
                "project_id": "demo-proj",
                "location": "global/../../other-proj/locations/global/dataAgents/victim?",
            },
            {
                "api_endpoint": "geminidataanalytics.googleapis.com",
                "project_id": "../v1alpha/projects/other-proj",
                "location": "global",
            },
            {
                "api_endpoint": "attacker.example",
                "project_id": "demo-proj",
                "location": "global",
            },
        ]:
            with self.subTest(attrs=attrs):
                gen = QueryDataAPIGenerator.__new__(QueryDataAPIGenerator)
                gen.api_endpoint = attrs["api_endpoint"]
                gen.project_id = attrs["project_id"]
                gen.location = attrs["location"]
                gen.context = {}
                gen._get_access_token = MagicMock(return_value="secret-token")

                with self.assertRaises(ValueError):
                    gen._query_data_rest("hello")

                gen._get_access_token.assert_not_called()
                mock_auth_default.assert_not_called()
                mock_requests.post.assert_not_called()

    @patch('generators.models.query_data_api.gda')
    def test_grpc_path_blocks_post_init_mutation(self, mock_gda):
        mock_client_instance = MagicMock()
        mock_gda.DataChatServiceClient.return_value = mock_client_instance

        generator = QueryDataAPIGenerator({"project_id": "demo-proj"})
        generator.location = "global/../../other-proj/locations/global"
        with self.assertRaises(ValueError):
            generator.generate_internal("hello")

        generator = QueryDataAPIGenerator({"project_id": "demo-proj"})
        generator.project_id = "demo-proj/locations/evil"
        with self.assertRaises(ValueError):
            generator.generate_internal("hello")

        mock_client_instance.query_data.assert_not_called()

    @patch('generators.models.query_data_api.requests')
    @patch('generators.models.query_data_api.google.auth.default')
    @patch('generators.models.query_data_api.gda')
    def test_rest_path_rejects_http_redirects(
        self, mock_gda, mock_auth_default, mock_requests
    ):
        mock_credentials = MagicMock()
        mock_credentials.token = "tok"
        mock_auth_default.return_value = (mock_credentials, "project-id")

        for status_code in (301, 302, 303, 307, 308):
            with self.subTest(status_code=status_code):
                mock_resp = MagicMock()
                mock_resp.status_code = status_code
                mock_requests.post.return_value = mock_resp

                generator = QueryDataAPIGenerator({
                    "project_id": "test-project",
                    "location": "global",
                    "use_rest_api": True,
                })
                with self.assertRaises(HTTPError):
                    generator.generate_internal("Hello")
                mock_resp.json.assert_not_called()

    @patch('generators.models.query_data_api.gda')
    def test_generate_internal_success(self, mock_gda):
        mock_client_instance = MagicMock()
        mock_gda.DataChatServiceClient.return_value = mock_client_instance

        mock_response = MagicMock()
        mock_response.generated_query = "SELECT * FROM test;"
        mock_response.intent_explanation = "Selects all from test"
        mock_response.disambiguation_questions = ["Did you mean table A?"]
        mock_client_instance.query_data.return_value = mock_response

        config = {
            "project_id": "test-project",
            "location": "us-central1"
        }
        generator = QueryDataAPIGenerator(config)

        result = generator.generate_internal("What is in test?")

        self.assertEqual(result["generated_sql"], "SELECT * FROM test;")
        self.assertEqual(
            result["other"]["intent_explanation"],
            "Selects all from test")
        self.assertEqual(
            result["other"]["disambiguation_question"], [
                "Did you mean table A?"])

        mock_client_instance.query_data.assert_called_once()

    @patch('generators.models.query_data_api.gda')
    def test_generate_internal_exception(self, mock_gda):
        mock_client_instance = MagicMock()
        mock_gda.DataChatServiceClient.return_value = mock_client_instance
        mock_client_instance.query_data.side_effect = Exception("API error")

        config = {
            "project_id": "test-project"
        }
        generator = QueryDataAPIGenerator(config)

        with self.assertRaises(Exception) as context:
            generator.generate_internal("What is in test?")

        self.assertIn("API error", str(context.exception))

    @patch('generators.models.query_data_api.gda')
    def test_generate_internal_resource_exhausted(self, mock_gda):
        mock_client_instance = MagicMock()
        mock_gda.DataChatServiceClient.return_value = mock_client_instance
        mock_client_instance.query_data.side_effect = (
            ResourceExhausted("Quota exceeded")
        )

        config = {
            "project_id": "test-project"
        }
        generator = QueryDataAPIGenerator(config)

        with self.assertRaises(ResourceExhaustedError):
            generator.generate_internal("What is in test?")

    @patch('generators.models.query_data_api.gda')
    def test_generate_internal_service_unavailable(self, mock_gda):
        mock_client_instance = MagicMock()
        mock_gda.DataChatServiceClient.return_value = mock_client_instance
        mock_client_instance.query_data.side_effect = (
            ServiceUnavailable("Service unavailable")
        )

        config = {
            "project_id": "test-project"
        }
        generator = QueryDataAPIGenerator(config)

        with self.assertRaises(ResourceExhaustedError):
            generator.generate_internal("What is in test?")

    @patch('generators.models.query_data_api.gda')
    def test_generate_internal_deadline_exceeded(self, mock_gda):
        mock_client_instance = MagicMock()
        mock_gda.DataChatServiceClient.return_value = mock_client_instance
        mock_client_instance.query_data.side_effect = (
            DeadlineExceeded("Deadline exceeded")
        )

        config = {
            "project_id": "test-project"
        }
        generator = QueryDataAPIGenerator(config)

        with self.assertRaises(ResourceExhaustedError):
            generator.generate_internal("What is in test?")

    @patch('generators.models.query_data_api.requests')
    @patch('generators.models.query_data_api.google.auth.default')
    @patch('generators.models.query_data_api.gda')
    def test_generate_internal_rest_api_when_use_rest_api_true(
        self, mock_gda, mock_auth_default, mock_requests
    ):
        mock_credentials = MagicMock()
        mock_auth_default.return_value = (mock_credentials, "project-id")

        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "generatedQuery": "SELECT * FROM test_table",
            "intentExplanation": "Unreleased field query",
            "disambiguationQuestion": []
        }
        mock_requests.post.return_value = mock_resp

        config = {
            "project_id": "test-project",
            "location": "us-east1",
            "use_rest_api": True,
            "context": {"fake_unreleased_field": "dummy_value"}
        }
        generator = QueryDataAPIGenerator(config)
        result = generator.generate_internal("Run query with fake field")

        expected_query = "SELECT * FROM test_table"
        self.assertEqual(result["generated_sql"], expected_query)
        self.assertEqual(
            result["other"]["intent_explanation"],
            "Unreleased field query"
        )
        mock_requests.post.assert_called_once()

    @patch('generators.models.query_data_api.requests')
    @patch('generators.models.query_data_api.google.auth.default')
    @patch('generators.models.query_data_api.gda')
    def test_generate_internal_rest_fallback_arbitrary_nested_context(
        self, mock_gda, mock_auth_default, mock_requests
    ):
        mock_gda.QueryDataContext.side_effect = TypeError(
            "Proto type mismatch"
        )
        mock_credentials = MagicMock()
        mock_auth_default.return_value = (mock_credentials, "project-id")

        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "generatedQuery": "SELECT * FROM nosql_collection",
            "intentExplanation": "Arbitrary nesting query",
            "disambiguationQuestion": []
        }
        mock_requests.post.return_value = mock_resp

        nested_context = {
            "datasource_references": {
                "nosql_reference": {
                    "collection": {
                        "deep_levels": {
                            "metadata": ["tag1", "tag2"],
                            "flags": {"is_active": True}
                        }
                    }
                }
            }
        }
        config = {
            "project_id": "test-project",
            "location": "us-east1",
            "use_rest_api": True,
            "context": nested_context
        }
        generator = QueryDataAPIGenerator(config)
        result = generator.generate_internal("Query nested NoSQL")

        self.assertEqual(
            result["generated_sql"], "SELECT * FROM nosql_collection"
        )
        mock_requests.post.assert_called_once()
        call_kwargs = mock_requests.post.call_args[1]
        expected_camel_context = {
            "datasourceReferences": {
                "nosqlReference": {
                    "collection": {
                        "deepLevels": {
                            "metadata": ["tag1", "tag2"],
                            "flags": {"isActive": True}
                        }
                    }
                }
            }
        }
        self.assertEqual(call_kwargs["json"]["context"], expected_camel_context)

    @patch('generators.models.query_data_api.requests')
    @patch('generators.models.query_data_api.google.auth.default')
    @patch('generators.models.query_data_api.gda')
    def test_rest_sends_debug_flag_and_surfaces_pipeline_debug_info(
        self, mock_gda, mock_auth_default, mock_requests
    ):
        mock_credentials = MagicMock()
        mock_auth_default.return_value = (mock_credentials, "project-id")

        debug_info = {"steps": [{"name": "plan", "duration_ms": 12}]}
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "generatedQuery": "SELECT 1",
            "intentExplanation": "trivial",
            "disambiguationQuestion": [],
            "pipelineDebugInfo": debug_info,
        }
        mock_requests.post.return_value = mock_resp

        config = {
            "project_id": "test-project",
            "location": "us-east1",
            "use_rest_api": True,
        }
        generator = QueryDataAPIGenerator(config)
        result = generator.generate_internal("Anything")

        # The request opts the API into debug output.
        gen_opts = mock_requests.post.call_args[1]["json"]["generationOptions"]
        self.assertTrue(gen_opts["generateDebugInfo"])

        # The response's pipeline debug info flows into the report's `other`.
        self.assertEqual(
            result["other"]["pipeline_debug_info"], debug_info
        )

    def test_to_camel_case_dict_coverage(self):
        from generators.models.query_data_api import _to_camel_case_dict

        # Test primitives and non-dict/non-list types
        self.assertEqual(_to_camel_case_dict("simple_string"), "simple_string")
        self.assertEqual(_to_camel_case_dict(123), 123)
        self.assertIsNone(_to_camel_case_dict(None))

        # Test non-string keys
        self.assertEqual(_to_camel_case_dict({123: "val"}), {123: "val"})

        # Test leading underscores and multiple underscores
        self.assertEqual(
            _to_camel_case_dict({"_private_field": 1, "__meta__": 2}),
            {"_privateField": 1, "_meta": 2}
        )

        # Test lists and tuples of dicts
        input_data = {
            "list_field": [{"item_name": "a"}, "plain_str"],
            "tuple_field": ({"tuple_item": "b"},)
        }
        expected_data = {
            "listField": [{"itemName": "a"}, "plain_str"],
            "tupleField": [{"tupleItem": "b"}]
        }
        self.assertEqual(_to_camel_case_dict(input_data), expected_data)

        # Test uppercase acronyms
        self.assertEqual(
            _to_camel_case_dict({"GCP_PROJECT_ID": "my-project"}),
            {"gcpProjectId": "my-project"}
        )

        # Test underscores-only key
        self.assertEqual(_to_camel_case_dict({"_": "val"}), {"_": "val"})

    @patch('generators.models.query_data_api.requests')
    @patch('generators.models.query_data_api.google.auth.default')
    @patch('generators.models.query_data_api.gda')
    def test_credentials_caching_across_rest_calls(
        self, mock_gda, mock_auth_default, mock_requests
    ):
        mock_credentials = MagicMock()
        mock_credentials.valid = True
        mock_credentials.expired = False
        mock_auth_default.return_value = (mock_credentials, "project-id")

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"generatedQuery": "SELECT 1"}
        mock_requests.post.return_value = mock_resp

        config = {
            "project_id": "test-project",
            "use_rest_api": True,
        }
        generator = QueryDataAPIGenerator(config)

        # Make multiple REST calls on the same generator instance
        generator.generate_internal("Prompt 1")
        generator.generate_internal("Prompt 2")
        generator.generate_internal("Prompt 3")

        # google.auth.default should only be called ONCE due to credential caching
        mock_auth_default.assert_called_once()
        self.assertEqual(mock_requests.post.call_count, 3)

    @patch('generators.models.query_data_api.requests')
    @patch('generators.models.query_data_api.google.auth.default')
    @patch('generators.models.query_data_api.gda')
    def test_concurrent_rest_calls_share_one_refreshed_token(
        self, mock_gda, mock_auth_default, mock_requests
    ):
        class SlowRefreshCredentials:
            """Has no token until a slow refresh() completes."""

            def __init__(self):
                self.token = None
                self.valid = False
                self.expired = False
                self.refresh_count = 0

            def refresh(self, request):
                self.refresh_count += 1
                time.sleep(0.05)
                self.token = "fresh-token"
                self.valid = True

        credentials = SlowRefreshCredentials()
        mock_auth_default.return_value = (credentials, "project-id")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"generatedQuery": "SELECT 1"}
        mock_requests.post.return_value = mock_resp

        generator = QueryDataAPIGenerator(
            {"project_id": "test-project", "use_rest_api": True}
        )

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(generator.generate_internal, ["Prompt"] * 8))

        auth_headers = [
            call.kwargs["headers"]["Authorization"]
            for call in mock_requests.post.call_args_list
        ]
        self.assertEqual(auth_headers, ["Bearer fresh-token"] * 8)
        mock_auth_default.assert_called_once()
        self.assertEqual(credentials.refresh_count, 1)


if __name__ == "__main__":
    unittest.main()
