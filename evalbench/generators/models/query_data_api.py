from .generator import QueryGenerator
import google.cloud.geminidataanalytics_v1beta as gda
import google.auth
import google.auth.transport.requests
import logging
import re
import requests
import threading
import urllib.parse
from requests.exceptions import HTTPError
from typing import Dict, Any
from google.api_core.exceptions import (
    ResourceExhausted,
    ServiceUnavailable,
    DeadlineExceeded,
)
from util.gcp import validate_gcp_location, validate_gcp_project_id
from util.rate_limit import ResourceExhaustedError

# Per-call gRPC deadline in seconds. The API may take a while to respond, but
# it must be bounded so a stalled server cannot block evaluation indefinitely.
_REQUEST_TIMEOUT_SECONDS = 300.0

# Default Production API Endpoint for Gemini Data Analytics
_DEFAULT_API_ENDPOINT = "geminidataanalytics.googleapis.com"

# Hosts that api_endpoint may resolve to. The config is client-supplied, and
# both the gRPC client and the REST path attach the server's ADC credentials
# to whatever host is configured, so an arbitrary value would let a caller
# redirect those credentials to a host they control (SSRF / token
# exfiltration). Only bare hostnames are accepted: no scheme, path, port or
# userinfo. Permitted shapes:
#   geminidataanalytics.googleapis.com                   (prod)
#   <prefix>-geminidataanalytics.googleapis.com          (autopush/staging)
#   <label>.geminidataanalytics.googleapis.com           (regional)
#   <prefix>-geminidataanalytics.sandbox.googleapis.com  (test environments)
# The sandbox form still requires the geminidataanalytics service label so
# that other teams' sandbox frontends (e.g. *-sqladmin.sandbox.googleapis.com)
# are not trusted.
_ALLOWED_API_ENDPOINT_RE = re.compile(
    r"^(?:[a-z0-9-]+\.)*(?:[a-z0-9-]*-)?geminidataanalytics"
    r"(?:\.sandbox)?\.googleapis\.com$"
)


def _validate_api_endpoint(endpoint: Any) -> str:
    """Returns the normalized endpoint host, or raises ValueError.

    The value is lowercased and stripped of surrounding whitespace, then
    matched in full against _ALLOWED_API_ENDPOINT_RE. Anything that is not a
    plain Google API hostname is rejected so that credentials are never sent
    to a caller-chosen host.
    """
    if not isinstance(endpoint, str):
        raise ValueError(
            f"Invalid api_endpoint {endpoint!r}: must be a hostname string"
        )
    host = endpoint.strip().lower()
    if not _ALLOWED_API_ENDPOINT_RE.fullmatch(host):
        raise ValueError(
            f"Invalid api_endpoint {endpoint!r}: must be a bare "
            "*.geminidataanalytics.googleapis.com or "
            "*.sandbox.googleapis.com hostname for the geminidataanalytics "
            "service"
        )
    return host


def _build_rest_url(
    api_endpoint: Any, project_id: Any, location: Any
) -> str:
    """Validates inputs and constructs the GDA QueryData REST URL.

    Re-validates host, project_id, and location right before URL construction
    (protecting against post-init mutation or bypassed __init__) and
    percent-encodes path segments to match OnePlatform REST transcoding.
    """
    host = _validate_api_endpoint(api_endpoint)
    validated_project = validate_gcp_project_id(project_id)
    validated_location = validate_gcp_location(location)
    encoded_project = urllib.parse.quote(validated_project, safe="")
    encoded_location = urllib.parse.quote(validated_location, safe="")
    return (
        f"https://{host}/v1beta/projects/{encoded_project}"
        f"/locations/{encoded_location}:queryData"
    )


# Shared default generation options settings. generate_debug_info is added
# only on the REST path: it is an unreleased field, absent from the SDK proto,
# so the typed client would reject it. It returns pipeline_debug_info, which we
# surface in the eval report.
_DEFAULT_GENERATION_OPTIONS = {
    "generate_query_result": True,
    "generate_natural_language_answer": False,
    "generate_explanation": True,
    "generate_disambiguation_question": True,
}


def _to_camel_case_dict(val: Any) -> Any:
    """Recursively converts snake_case keys in dicts/lists to lowerCamelCase for REST payloads."""
    if isinstance(val, dict):
        res = {}
        for key, value in val.items():
            if isinstance(key, str) and "_" in key:
                parts = [p for p in key.split("_") if p]
                if parts:
                    camel_key = parts[0].lower() + "".join(p.capitalize() for p in parts[1:])
                    if key.startswith("_"):
                        camel_key = "_" + camel_key
                else:
                    camel_key = key
            else:
                camel_key = key
            res[camel_key] = _to_camel_case_dict(value)
        return res
    elif isinstance(val, (list, tuple)):
        return [_to_camel_case_dict(item) for item in val]
    return val


def _format_result(
    generated_sql: Any,
    intent_explanation: Any,
    disambiguation_questions: Any,
    pipeline_debug_info: Any = None,
) -> Dict[str, Any]:
    """Formats raw API response fields into standard result format."""
    return {
        "generated_sql": generated_sql,
        "other": {
            "intent_explanation": (
                intent_explanation or ""
            ),
            "disambiguation_question": list(
                disambiguation_questions or []
            ),
            "pipeline_debug_info": pipeline_debug_info or {},
        },
    }


class QueryDataAPIGenerator(QueryGenerator):
    """
    Generator that calls the Google Cloud Gemini Data Analytics API
    (Query Data) to get SQL suggestions and metadata.
    """

    def __init__(self, querygenerator_config: Dict[str, Any]):
        super().__init__(querygenerator_config)
        self.name = "query_data_api"
        # Validated before the client is built so neither the gRPC client nor
        # the REST path can send ADC credentials to a caller-chosen host or
        # traverse out of the :queryData REST path.
        self.project_id = validate_gcp_project_id(
            querygenerator_config.get("project_id")
        )
        raw_location = querygenerator_config.get("location")
        self.location = validate_gcp_location(
            "global" if raw_location is None else raw_location
        )
        self.context = querygenerator_config.get("context", {})
        self.use_rest_api = querygenerator_config.get("use_rest_api", False)
        self.api_endpoint = _validate_api_endpoint(
            querygenerator_config.get("api_endpoint")
            or _DEFAULT_API_ENDPOINT
        )

        # Initialize credentials cache. Runner threads share this generator,
        # so the lock serializes credential creation and refresh.
        self._credentials = None
        self._auth_request = None
        self._credentials_lock = threading.Lock()

        # Initialize client
        # Authenticated via ADC automatically
        client_options = {"api_endpoint": self.api_endpoint}
        self.client = gda.DataChatServiceClient(
            client_options=client_options
        )

    def _get_access_token(self) -> str:
        """Returns a valid ADC access token, refreshing only when expired."""
        with self._credentials_lock:
            if self._credentials is None:
                self._credentials, _ = google.auth.default(
                    scopes=["https://www.googleapis.com/auth/cloud-platform"]
                )
                self._auth_request = google.auth.transport.requests.Request()

            if not self._credentials.valid or self._credentials.expired:
                self._credentials.refresh(self._auth_request)

            return self._credentials.token

    def generate_internal(self, prompt: str) -> Dict[str, Any]:
        """
        Generates SQL for the given prompt using the QueryData API.

        If use_rest_api is True, uses GDA REST HTTP API directly.
        Otherwise (default), uses GDA gRPC client library.
        """
        if self.use_rest_api:
            return self._query_data_rest(prompt)
        return self._query_data_client(prompt)

    def _query_data_client(self, prompt: str) -> Dict[str, Any]:
        """
        Executes query via GDA gRPC client library.
        """
        logger = logging.getLogger(__name__)
        validated_project = validate_gcp_project_id(self.project_id)
        validated_location = validate_gcp_location(self.location)
        try:
            parent = f"projects/{validated_project}/locations/{validated_location}"
            context_obj = gda.QueryDataContext(**self.context)
            gen_options = gda.GenerationOptions(**_DEFAULT_GENERATION_OPTIONS)

            request = gda.QueryDataRequest(
                parent=parent,
                prompt=prompt,
                context=context_obj,
                generation_options=gen_options
            )

            logger.info(
                f"Invoking QueryData API for project {validated_project}"
            )
            response = self.client.query_data(
                request=request, timeout=_REQUEST_TIMEOUT_SECONDS
            )

            return _format_result(
                getattr(response, "generated_query", None),
                getattr(response, "intent_explanation", ""),
                getattr(response, "disambiguation_questions", []),
            )

        except (ResourceExhausted, ServiceUnavailable, DeadlineExceeded) as e:
            raise ResourceExhaustedError(e)
        except Exception as e:
            logger.exception("Unhandled exception during QueryData API call")
            raise

    def _query_data_rest(self, prompt: str) -> Dict[str, Any]:
        """
        Fallback REST HTTP execution path for unreleased/private fields
        missing from PyPI SDK protos.
        """
        logger = logging.getLogger(__name__)
        url = _build_rest_url(self.api_endpoint, self.project_id, self.location)
        access_token = self._get_access_token()

        payload = {
            "prompt": prompt,
            "context": _to_camel_case_dict(self.context),
            "generationOptions": _to_camel_case_dict(
                {**_DEFAULT_GENERATION_OPTIONS, "generate_debug_info": True}
            ),
        }

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }

        logger.info(f"Invoking GDA REST API at {url}")
        resp = requests.post(
            url,
            json=payload,
            headers=headers,
            timeout=_REQUEST_TIMEOUT_SECONDS,
            allow_redirects=False,
        )

        if resp.status_code in (429, 503, 504):
            raise ResourceExhaustedError(
                f"GDA REST API rate limited / unavailable ({resp.status_code})"
            )

        # requests.Response.raise_for_status() only raises for 4xx/5xx, not 3xx;
        # guard with isinstance(..., int) because MagicMock responses in tests
        # may leave status_code unset.
        if isinstance(resp.status_code, int) and 300 <= resp.status_code < 400:
            raise HTTPError(
                f"Unexpected redirect ({resp.status_code}) from GDA REST API",
                response=resp,
            )

        resp.raise_for_status()
        data = resp.json()

        return _format_result(
            data.get("generatedQuery"),
            data.get("intentExplanation"),
            data.get("disambiguationQuestion"),
            data.get("pipelineDebugInfo"),
        )
