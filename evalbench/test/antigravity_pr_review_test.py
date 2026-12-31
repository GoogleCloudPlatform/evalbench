# Copyright 2026 Google LLC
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

"""Unit tests for .github/scripts/antigravity_pr_review.py."""

import asyncio
import base64
import importlib.util
import pathlib
import sys
import types
from unittest import mock

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _REPO_ROOT / ".github" / "scripts" / "antigravity_pr_review.py"

_SPEC = importlib.util.spec_from_file_location(
    "antigravity_pr_review",
    _SCRIPT_PATH,
)
assert _SPEC is not None and _SPEC.loader is not None
review_mod = importlib.util.module_from_spec(_SPEC)
sys.modules["antigravity_pr_review"] = review_mod
_SPEC.loader.exec_module(review_mod)


SAMPLE_PATCH = "\n".join([
    "@@ -10,4 +10,5 @@ def alpha():",
    " line10_ctx",
    "-line11_removed",
    "+line11_added",
    "+line12_added",
    " line13_ctx",
    "@@ -40,3 +41,3 @@ def beta():",
    " line40_ctx",
    "-line41_removed",
    "+line42_added",
    "\\ No newline at end of file",
])


def test_parse_unified_patch_tracks_hunks_and_annotations():
    idx = review_mod.parse_unified_patch(
        "evalbench/foo.py",
        SAMPLE_PATCH,
        status="modified",
        additions=3,
        deletions=2,
    )

    assert idx.hunk_id_for("RIGHT", 10) == 0
    assert idx.hunk_id_for("RIGHT", 11) == 0
    assert idx.hunk_id_for("RIGHT", 12) == 0
    assert idx.hunk_id_for("RIGHT", 13) == 0
    assert idx.hunk_id_for("LEFT", 11) == 0
    assert idx.hunk_id_for("RIGHT", 14) is None

    assert idx.hunk_id_for("RIGHT", 41) == 1
    assert idx.hunk_id_for("RIGHT", 42) == 1
    assert idx.hunk_id_for("LEFT", 41) == 1

    assert idx.right_changed_lines == frozenset({11, 12, 42})
    assert idx.left_changed_lines == frozenset({11, 41})

    assert "     |R  11| +line11_added" in idx.annotated_patch
    assert "L  11|     | -line11_removed" in idx.annotated_patch
    assert "L  10|R  10|  line10_ctx" in idx.annotated_patch


def test_parse_unified_patch_empty_binary():
    idx = review_mod.parse_unified_patch("assets/logo.png", "")
    assert idx.right_hunk_lines == {}
    assert idx.left_hunk_lines == {}
    assert "no textual patch" in idx.annotated_patch


def test_compute_reviewable_size_excludes_generated_and_vendored():
    pr_files = [
        {"filename": "evalbench/scorers/new.py", "additions": 120, "deletions": 10},
        {"filename": "uv.lock", "additions": 5000, "deletions": 4000},
        {"filename": "CHANGELOG.md", "additions": 50, "deletions": 0},
        {"filename": "evalbench/evalproto/eval_request_pb2.py", "additions": 300, "deletions": 100},
        {"filename": "datasets/bird/prompts.json", "additions": 800, "deletions": 200},
        {"filename": ".github/workflows/gemini-review.yml", "additions": 40, "deletions": 20},
    ]
    size = review_mod.compute_reviewable_size(pr_files)
    assert size.additions == 160
    assert size.deletions == 30
    assert size.total == 190
    assert set(size.excluded_files) == {
        "uv.lock",
        "CHANGELOG.md",
        "evalbench/evalproto/eval_request_pb2.py",
        "datasets/bird/prompts.json",
    }


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "/etc/passwd",
        "../secret.txt",
        "evalbench/../../secret.txt",
        "evalbench/./foo.py",
        "evalbench//foo.py",
        "evalbench\\foo.py",
        "evalbench/foo.py\x00.txt",
    ],
)
def test_validate_repo_relative_path_rejects_unsafe(bad_path):
    with pytest.raises(ValueError):
        review_mod.validate_repo_relative_path(bad_path)


def test_validate_repo_relative_path_accepts_valid():
    assert (
        review_mod.validate_repo_relative_path("evalbench/scorers/score.py")
        == "evalbench/scorers/score.py"
    )


def test_prepare_review_comments_hunk_validation_and_rehoming():
    diff_index = {
        "evalbench/foo.py": review_mod.parse_unified_patch(
            "evalbench/foo.py",
            SAMPLE_PATCH,
        )
    }

    comments = [
        # Valid multi-line comment within hunk 0
        review_mod.InlineComment(
            path="evalbench/foo.py",
            start_line=11,
            line=12,
            side="RIGHT",
            severity="high",
            category="broken",
            body="Missing null check.",
            suggestion="if x is not None:\n    pass",
        ),
        # Valid LEFT deletion comment
        review_mod.InlineComment(
            path="evalbench/foo.py",
            line=41,
            side="LEFT",
            severity="medium",
            category="architecture",
            body="Removed registration entry.",
        ),
        # Cross-hunk start_line WITHOUT suggestion -> drops start_line, keeps line
        review_mod.InlineComment(
            path="evalbench/foo.py",
            start_line=11,
            line=42,
            side="RIGHT",
            severity="low",
            category="readability",
            body="Simplify helper.",
        ),
        # Cross-hunk start_line WITH suggestion -> re-homed to summary
        review_mod.InlineComment(
            path="evalbench/foo.py",
            start_line=11,
            line=42,
            side="RIGHT",
            severity="high",
            category="security",
            body="Unsafe command.",
            suggestion="safe_call()",
        ),
        # Out-of-hunk line -> re-homed
        review_mod.InlineComment(
            path="evalbench/foo.py",
            line=99,
            side="RIGHT",
            severity="critical",
            category="security",
            body="Credential leak outside hunk.",
        ),
        # Unknown file -> re-homed
        review_mod.InlineComment(
            path="evalbench/other.py",
            line=5,
            side="RIGHT",
            severity="medium",
            category="docs",
            body="Docs out of sync.",
        ),
    ]

    prepared = review_mod.prepare_review_comments(comments, diff_index)

    assert len(prepared.inline_payloads) == 3
    assert len(prepared.rehomed_comments) == 3

    by_line = {(c["line"], c["side"]): c for c in prepared.inline_payloads}
    assert by_line[(12, "RIGHT")]["start_line"] == 11
    assert by_line[(12, "RIGHT")]["start_side"] == "RIGHT"
    assert "```suggestion" in by_line[(12, "RIGHT")]["body"]

    assert "start_line" not in by_line[(42, "RIGHT")]
    assert "Nit: Simplify helper." in by_line[(42, "RIGHT")]["body"]

    assert by_line[(41, "LEFT")]["side"] == "LEFT"


def test_prepare_review_comments_budget_and_dedup():
    patch_lines = ["@@ -1,1 +1,25 @@"] + [f"+line_{i}" for i in range(1, 26)]
    diff_index = {
        "evalbench/big.py": review_mod.parse_unified_patch(
            "evalbench/big.py",
            "\n".join(patch_lines),
        )
    }

    comments = [
        # 10 critical comments -> ALL must be kept
        *[
            review_mod.InlineComment(
                path="evalbench/big.py",
                line=i,
                side="RIGHT",
                severity="critical",
                category="security",
                body=f"Critical defect #{i}",
            )
            for i in range(1, 11)
        ],
        # Duplicate of critical #1 -> must be deduplicated
        review_mod.InlineComment(
            path="evalbench/big.py",
            line=1,
            side="RIGHT",
            severity="critical",
            category="security",
            body="  Critical   defect #1 ",
        ),
        # 10 non-critical comments (5 high + 5 low) -> capped at 8 (all 5 high + 3 low)
        *[
            review_mod.InlineComment(
                path="evalbench/big.py",
                line=10 + i,
                side="RIGHT",
                severity="high",
                category="broken",
                body=f"High defect #{i}",
            )
            for i in range(1, 6)
        ],
        *[
            review_mod.InlineComment(
                path="evalbench/big.py",
                line=15 + i,
                side="RIGHT",
                severity="low",
                category="readability",
                body=f"Low nit #{i}",
            )
            for i in range(1, 6)
        ],
    ]

    prepared = review_mod.prepare_review_comments(comments, diff_index)
    assert len(prepared.inline_payloads) == 18  # 10 critical + 8 non-critical
    assert prepared.dropped_budget_count == 2
    assert prepared.rehomed_comments == []


def test_format_inline_comment_body_dedupes_prefix_and_handles_nested_fences():
    comment = review_mod.InlineComment(
        path="docs/a.md",
        line=2,
        side="RIGHT",
        severity="low",
        category="docs",
        body="🟢 **[docs]** Clarify example.",
        suggestion="```bash\necho hi\n```",
    )
    rendered = review_mod.format_inline_comment_body(comment)
    assert rendered.startswith("🟢 **[docs]** Nit: Clarify example.")
    assert "````suggestion\n```bash\necho hi\n```\n````" in rendered


def test_parse_review_output_modes_and_loud_failure():
    valid_dict = {
        "verdict": "Ready to merge pending green CI.",
        "classification": ".github/workflows/",
        "key_findings": [],
        "static_checks": ["Checked workflow SHA pinning"],
        "ci_or_unverified": ["pycodestyle"],
        "inline_comments": [],
    }
    parsed = review_mod.parse_review_output(valid_dict)
    assert parsed.verdict == "Ready to merge pending green CI."

    fenced = (
        "Here is the review:\n```json\n"
        + review_mod.ReviewOutput.model_validate(valid_dict).model_dump_json()
        + "\n```"
    )
    parsed_fallback = review_mod.parse_review_output(None, fallback_text=fenced)
    assert parsed_fallback.classification == ".github/workflows/"

    with pytest.raises(review_mod.EmptyReviewError):
        review_mod.parse_review_output("   ", "  ")

    with pytest.raises(RuntimeError, match="no JSON object in agent text"):
        review_mod.parse_review_output(None, fallback_text="not json at all")


def test_review_summary_collapses_scope_and_lists_checks_separately():
    review = review_mod.ReviewOutput(
        verdict="Approve pending CI.",
        classification="EvalService, agent trials, docs",
        static_checks=["RPC error details", "  ", "Trial numbering\nand logs"],
        ci_or_unverified=["CI: `pytest`", "CI: `pycodestyle`"],
    )
    size = review_mod.ReviewableSize(additions=122, deletions=46, excluded_files=())
    body = review_mod.format_review_summary(review, size)

    visible, details = body.split("<details>")
    assert visible.strip() == (
        "## EvalBench review (static only)\n\n**Verdict:** Approve pending CI."
    )
    assert details.startswith("\n<summary>Scope and verification</summary>\n\n")
    assert "- **Areas:** EvalService, agent trials, docs" in details
    assert "- **Size:** ~168 hand-written lines (+122 / -46)" in details
    assert "**Static checks**\n\n- RPC error details\n- Trial numbering and logs" in details
    assert "**CI or unverified**\n\n- CI: `pytest`\n- CI: `pycodestyle`" in details
    assert details.endswith("\n\n</details>")


def test_review_summary_preserves_code_spans_but_escapes_html_in_prose():
    review = review_mod.ReviewOutput(
        verdict="Approve pending CI.",
        classification="`datasets/<name>/run_config.yaml`",
        static_checks=["Compare `list<T>` and `` `<name>` `` before </details>"],
        ci_or_unverified=["Unmatched ` before </details>", r"Escaped \`</details>`"],
    )
    size = review_mod.ReviewableSize(additions=1, deletions=0, excluded_files=())
    body = review_mod.format_review_summary(review, size)

    assert "`datasets/<name>/run_config.yaml`" in body
    assert "Compare `list<T>` and `` `<name>` `` before &lt;/details>" in body
    assert "Unmatched ` before &lt;/details>" in body
    assert r"Escaped \`&lt;/details>`" in body
    assert body.count("</details>") == 1


@pytest.mark.parametrize("note, expected", [
    (r"\\`foo` </details> `bar`", r"\\`foo` &lt;/details> `bar`"),
    (r"\`` `</details>`", r"\`` `&lt;/details>`"),
    (r"\\`a < b`", r"\\`a < b`"),
    (r"\</details>", "&lt;/details>"),
    (r"`a < b\` </details>", r"`a < b\` &lt;/details>"),
])
def test_detail_text_handles_escapes_outside_code_only(note, expected):
    assert review_mod._detail_text(note) == expected


def test_review_summary_omits_empty_checks_and_keeps_findings_visible():
    review = review_mod.ReviewOutput(
        verdict="Request changes.",
        classification="Scorers </details>",
        static_checks=["\n"],
    )
    comment = review_mod.InlineComment(
        path="scorer.py", line=12, severity="high", category="broken",
        body="Empty input causes division by zero.",
    )
    size = review_mod.ReviewableSize(additions=1, deletions=0, excluded_files=())
    body = review_mod.format_review_summary(review, size, rehomed_comments=[comment])

    assert comment.body in body.split("<details>")[0]
    assert body.count("</details>") == 1
    assert "Static checks" not in body
    assert "CI or unverified" not in body
    assert "test coverage" not in body
    assert "pycodestyle" not in body


def test_submit_review_enforces_comment_event_and_422_fallback():
    client = review_mod.GitHubClient(
        token="test-token",
        repository="GoogleCloudPlatform/evalbench",
    )
    review = review_mod.ReviewOutput(
        verdict="Blocking issue found.",
        classification="evalbench/scorers/",
        key_findings=[
            review_mod.KeyFinding(
                severity="critical",
                category="broken",
                summary="Division by zero when total is 0.",
            )
        ],
    )
    size = review_mod.ReviewableSize(additions=20, deletions=5, excluded_files=())
    prepared = review_mod.PreparedComments(
        inline_payloads=[
            {
                "path": "evalbench/scorers/a.py",
                "line": 12,
                "side": "RIGHT",
                "body": "🔴 **[broken]** Division by zero.",
            }
        ],
        rehomed_comments=[],
        dropped_budget_count=0,
    )

    # First verify GitHubClient.create_pull_request_review hardcodes event=COMMENT.
    with mock.patch.object(client, "_request_json", return_value={"id": 42}) as req_mock:
        client.create_pull_request_review(748, {"event": "APPROVE", "body": "hi"})
        sent_payload = req_mock.call_args.kwargs["payload"]
        assert sent_payload["event"] == "COMMENT"

    # Next verify HTTP 422 triggers summary-only fallback with folded findings.
    calls = []

    def fake_create(pr_number, payload):
        calls.append(payload)
        if len(calls) == 1:
            raise review_mod.GitHubAPIError(422, "Unprocessable Entity", "line invalid")
        return {"id": 999, "html_url": "https://github.com/org/repo/pull/748#pullrequestreview-999"}

    with mock.patch.object(client, "create_pull_request_review", side_effect=fake_create):
        result = review_mod.submit_review(
            client,
            pr_number=748,
            head_sha="abc123",
            review=review,
            reviewable_size=size,
            prepared=prepared,
        )

    assert len(calls) == 2
    assert "comments" in calls[0]
    assert "comments" not in calls[1]
    visible = calls[1]["body"].split("<details>")[0]
    assert "Division by zero when total is 0." in visible
    assert "### Inline Findings" in visible
    assert "evalbench/scorers/a.py:12" in visible
    assert result.fell_back_to_summary is True
    assert result.inline_posted_count == 0
    assert result.response["id"] == 999

    # Verify HTTP 500 fails loudly (no fallback).
    with mock.patch.object(
        client,
        "create_pull_request_review",
        side_effect=review_mod.GitHubAPIError(500, "Internal Server Error", "boom"),
    ):
        with pytest.raises(review_mod.GitHubAPIError):
            review_mod.submit_review(
                client,
                pr_number=748,
                head_sha="abc123",
                review=review,
                reviewable_size=size,
                prepared=prepared,
            )

    # Verify missing review id fails loudly.
    with mock.patch.object(client, "create_pull_request_review", return_value={}):
        with pytest.raises(RuntimeError, match="unexpected payload"):
            review_mod.submit_review(
                client,
                pr_number=748,
                head_sha="abc123",
                review=review,
                reviewable_size=size,
                prepared=prepared,
            )


def test_strip_github_tokens_from_env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret_1")
    monkeypatch.setenv("GH_TOKEN", "ghs_secret_2")

    token = review_mod.strip_github_tokens_from_env()
    assert token == "ghs_secret_1"
    assert "GITHUB_TOKEN" not in review_mod.os.environ
    assert "GH_TOKEN" not in review_mod.os.environ

    with pytest.raises(RuntimeError, match="Missing GitHub token"):
        review_mod.strip_github_tokens_from_env()


def test_build_auth_kwargs():
    assert review_mod.build_auth_kwargs({"GEMINI_API_KEY": "key-1"}) == {
        "api_key": "key-1",
    }
    assert review_mod.build_auth_kwargs(
        {"GOOGLE_API_KEY": "key-2", "GEMINI_MODEL": "gemini-2.5-pro"}
    ) == {
        "api_key": "key-2",
        "model": "gemini-2.5-pro",
    }
    # Standard Vertex AI Mode must not also pass api_key (VertexEndpoint rejects both).
    assert review_mod.build_auth_kwargs(
        {
            "GOOGLE_GENAI_USE_VERTEXAI": "true",
            "GOOGLE_CLOUD_PROJECT": "my-proj",
            "GOOGLE_CLOUD_LOCATION": "us-central1",
            "GEMINI_API_KEY": "unused-when-standard-vertex",
        }
    ) == {
        "vertex": True,
        "project": "my-proj",
        "location": "us-central1",
    }
    # Vertex AI Express Mode works with api_key only.
    assert review_mod.build_auth_kwargs(
        {
            "GOOGLE_GENAI_USE_VERTEXAI": "true",
            "GEMINI_API_KEY": "vertex-express-key",
        }
    ) == {
        "vertex": True,
        "api_key": "vertex-express-key",
    }
    with pytest.raises(RuntimeError, match="No Gemini authentication configured"):
        review_mod.build_auth_kwargs({})


def test_readonly_github_tools_safety_and_ref_resolution():
    client = review_mod.GitHubClient(
        token="test-token",
        repository="GoogleCloudPlatform/evalbench",
    )
    diff_index = {
        "evalbench/foo.py": review_mod.parse_unified_patch(
            "evalbench/foo.py", SAMPLE_PATCH
        )
    }
    tools = {
        fn.__name__: fn
        for fn in review_mod.build_readonly_github_tools(
            client,
            head_sha="head1234",
            base_sha="base5678",
            diff_index=diff_index,
        )
    }

    # Path traversal is rejected locally without making an HTTP call.
    with mock.patch.object(client, "_request_json") as req_mock:
        err = tools["get_pr_file_contents"]("../etc/passwd")
        assert "Error reading" in err
        req_mock.assert_not_called()

    # Ref aliases ("head"/"base") resolve to explicit SHAs.
    with mock.patch.object(client, "get_file_contents", return_value="ok") as fetch_mock:
        assert tools["get_pr_file_contents"]("evalbench/foo.py", "head", 1, 50) == "ok"
        fetch_mock.assert_called_once_with(
            "evalbench/foo.py", "head1234", start_line=1, end_line=50
        )

    patch_text = tools["get_pr_file_patch"]("evalbench/foo.py")
    assert "R  11| +line11_added" in patch_text
    assert "not part of this pull request" in tools["get_pr_file_patch"]("missing.py")


def test_is_excluded_from_reviewable_size_dotfile_safety():
    assert review_mod.is_excluded_from_reviewable_size("./uv.lock") is True
    assert review_mod.is_excluded_from_reviewable_size(".uv.lock") is False
    assert review_mod.is_excluded_from_reviewable_size(".github/workflows/gemini-review.yml") is False


def test_get_file_contents_empty_file_and_out_of_range_start_line():
    client = review_mod.GitHubClient(
        token="test-token",
        repository="GoogleCloudPlatform/evalbench",
    )
    with mock.patch.object(
        client,
        "_request_json",
        return_value={"encoding": "base64", "size": 0, "content": ""},
    ):
        result = client.get_file_contents("evalbench/__init__.py", "abc123")
        assert "empty file" in result

    encoded = base64.b64encode(b"line1\nline2\n").decode("ascii")
    with mock.patch.object(
        client,
        "_request_json",
        return_value={"encoding": "base64", "size": 12, "content": encoded},
    ):
        result = client.get_file_contents("evalbench/a.py", "abc123", start_line=10, end_line=20)
        assert "exceeds file length 2" in result


@pytest.mark.parametrize(
    "responses, expected_error",
    [
        ([], None),
        (["  "], None),
        (["", ""], "Empty response"),
        (["not JSON"], "no JSON object"),
    ],
)
def test_run_from_env_retries_only_empty_reviews(monkeypatch, tmp_path, responses, expected_error):
    summary_file = tmp_path / "step_summary.md"
    monkeypatch.setenv("REPOSITORY", "GoogleCloudPlatform/evalbench")
    monkeypatch.setenv("PULL_REQUEST_NUMBER", "748")
    monkeypatch.setenv("HEAD_SHA", "stale_sha_0000")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret_token")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(_REPO_ROOT))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    pr_data = {
        "title": "Fix scorer",
        "body": "Details",
        "base": {"ref": "main", "sha": "base_sha_1111"},
        "head": {"ref": "fix/scorer", "sha": "live_sha_2222"},
    }
    pr_files = [
        {
            "filename": "evalbench/foo.py",
            "status": "modified",
            "additions": 3,
            "deletions": 2,
            "patch": SAMPLE_PATCH,
        }
    ]
    fake_review = review_mod.ReviewOutput(
        verdict="Ready pending CI.",
        classification="evalbench/scorers/",
        inline_comments=[
            review_mod.InlineComment(
                path="evalbench/foo.py",
                line=11,
                side="RIGHT",
                severity="high",
                category="broken",
                body="Handle empty input.",
            )
        ],
    )

    observed_env_has_token = []
    submitted_payloads = []

    async def fake_run_agent(**kwargs):
        observed_env_has_token.append("GITHUB_TOKEN" in review_mod.os.environ)
        attempt = len(observed_env_has_token)
        if attempt <= len(responses):
            return review_mod.parse_review_output(None, responses[attempt - 1])
        return fake_review

    def fake_create_review(self, pr_number, payload):
        submitted_payloads.append((pr_number, payload))
        return {"id": 1234, "html_url": "https://github.com/org/repo/pull/748#pullrequestreview-1234"}

    with (
        mock.patch.object(review_mod.GitHubClient, "get_pull_request", return_value=pr_data),
        mock.patch.object(review_mod.GitHubClient, "list_pull_request_files", return_value=pr_files),
        mock.patch.object(review_mod.GitHubClient, "create_pull_request_review", fake_create_review),
        mock.patch.object(review_mod, "run_review_agent", side_effect=fake_run_agent),
    ):
        if expected_error:
            with pytest.raises(RuntimeError, match=expected_error):
                asyncio.run(review_mod.run_from_env())
            assert observed_env_has_token == [False] * len(responses)
            assert not submitted_payloads
            return
        exit_code = asyncio.run(review_mod.run_from_env())

    assert exit_code == 0
    assert observed_env_has_token == [False] * (1 + len(responses))
    assert len(submitted_payloads) == 1
    assert submitted_payloads[0][0] == 748
    assert submitted_payloads[0][1]["commit_id"] == "live_sha_2222"
    assert submitted_payloads[0][1]["event"] == "COMMENT"
    assert "Review ID:** `1234`" in summary_file.read_text(encoding="utf-8")


def test_is_restricted_filesystem_tool_args_blocks_wif_creds_and_escapes(tmp_path):
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    src_file = repo_root / "evalbench" / "main.py"
    src_file.parent.mkdir()
    src_file.write_text("print('ok')\n", encoding="utf-8")

    gha_creds = repo_root / "gha-creds-abc123.json"
    gha_creds.write_text('{"secret": true}\n', encoding="utf-8")

    custom_adc = repo_root / "custom_adc.json"
    custom_adc.write_text('{"token": "xyz"}\n', encoding="utf-8")

    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("nope\n", encoding="utf-8")

    symlink_escape = repo_root / "escape.txt"
    symlink_escape.symlink_to(outside_file)

    symlink_creds = repo_root / "alias.json"
    symlink_creds.symlink_to(gha_creds)

    cred_paths = review_mod.collect_credential_file_paths(
        {
            "GOOGLE_APPLICATION_CREDENTIALS": str(custom_adc),
            "GOOGLE_GHA_CREDS_PATH": str(gha_creds),
        }
    )

    # Allowed inside repo_root
    assert not review_mod.is_restricted_filesystem_tool_args(
        {"Path": str(src_file)},
        repo_root=repo_root,
        credential_paths=cred_paths,
    )
    assert not review_mod.is_restricted_filesystem_tool_args(
        {"SearchPath": "evalbench", "Query": "Comparator"},
        repo_root=repo_root,
        credential_paths=cred_paths,
    )

    # Blocked: gha-creds-* direct path, relative path, pattern, or symlink
    assert review_mod.is_restricted_filesystem_tool_args(
        {"Path": str(gha_creds)},
        repo_root=repo_root,
        credential_paths=cred_paths,
    )
    assert review_mod.is_restricted_filesystem_tool_args(
        {"Path": "gha-creds-abc123.json"},
        repo_root=repo_root,
        credential_paths=cred_paths,
    )
    assert review_mod.is_restricted_filesystem_tool_args(
        {"SearchDirectory": str(repo_root), "Pattern": "*gha-creds*"},
        repo_root=repo_root,
        credential_paths=cred_paths,
    )
    assert review_mod.is_restricted_filesystem_tool_args(
        {"Path": str(symlink_creds)},
        repo_root=repo_root,
        credential_paths=cred_paths,
    )

    # Blocked: GOOGLE_APPLICATION_CREDENTIALS custom path
    assert review_mod.is_restricted_filesystem_tool_args(
        {"Path": str(custom_adc)},
        repo_root=repo_root,
        credential_paths=cred_paths,
    )

    # Blocked: paths outside repo_root (including /tmp and symlink escapes)
    assert review_mod.is_restricted_filesystem_tool_args(
        {"Path": str(outside_file)},
        repo_root=repo_root,
        credential_paths=cred_paths,
    )
    assert review_mod.is_restricted_filesystem_tool_args(
        {"DirectoryPath": "/tmp"},
        repo_root=repo_root,
        credential_paths=cred_paths,
    )
    assert review_mod.is_restricted_filesystem_tool_args(
        {"Path": str(symlink_escape)},
        repo_root=repo_root,
        credential_paths=cred_paths,
    )
    assert review_mod.is_restricted_filesystem_tool_args(
        {"SearchPath": str(repo_root), "Query": "token", "no_ignore": True},
        repo_root=repo_root,
        credential_paths=cred_paths,
    )


def test_system_instructions_and_skill_list_all_review_references():
    refs_dir = _REPO_ROOT / "skills" / "evalbench-review" / "references"
    ref_files = sorted(p.name for p in refs_dir.glob("*.md"))
    assert ref_files, "Expected at least one reference checklist in skills/evalbench-review/references/"

    skill_text = (_REPO_ROOT / "skills" / "evalbench-review" / "SKILL.md").read_text(encoding="utf-8")
    instructions = review_mod.build_system_instructions()

    for name in ref_files:
        assert f"references/{name}" in skill_text, f"{name} missing from SKILL.md"
        assert name in instructions, f"{name} missing from build_system_instructions()"


def test_build_agent_config_sets_api_retry_config(monkeypatch, tmp_path):
    class _FakeEnum:
        AUTONOMOUS = "autonomous"
        VIEW_FILE = types.SimpleNamespace(value="view_file")
        LIST_DIR = types.SimpleNamespace(value="list_dir")
        SEARCH_DIR = types.SimpleNamespace(value="search_dir")
        FIND_FILE = types.SimpleNamespace(value="find_file")
        FINISH = types.SimpleNamespace(value="finish")

    class _Recorder:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    agy_mod = types.ModuleType("google.antigravity")
    agy_mod.AgentBehavior = _FakeEnum
    agy_mod.BuiltinTools = _FakeEnum
    agy_mod.CapabilitiesConfig = _Recorder
    agy_mod.LocalAgentConfig = _Recorder

    policy_mod = types.SimpleNamespace(
        deny_all=lambda: ("deny_all",),
        deny=lambda *args, **kwargs: ("deny", args, kwargs),
        allow=lambda name: ("allow", name),
    )
    hooks_mod = types.ModuleType("google.antigravity.hooks")
    hooks_mod.policy = policy_mod

    types_mod = types.ModuleType("google.antigravity.types")
    types_mod.BudgetConfig = _Recorder
    types_mod.ModelAPIRetryConfig = _Recorder
    types_mod.RetryConfig = _Recorder

    google_mod = sys.modules.get("google") or types.ModuleType("google")
    monkeypatch.setitem(sys.modules, "google", google_mod)
    monkeypatch.setattr(google_mod, "antigravity", agy_mod, raising=False)
    monkeypatch.setitem(sys.modules, "google.antigravity", agy_mod)
    monkeypatch.setitem(sys.modules, "google.antigravity.hooks", hooks_mod)
    monkeypatch.setitem(sys.modules, "google.antigravity.types", types_mod)

    config = review_mod.build_agent_config(
        repo_root=tmp_path,
        app_data_dir=str(tmp_path / "app"),
        save_dir=str(tmp_path / "save"),
        tools=[],
        auth_kwargs={"api_key": "test-key"},
        credential_paths=(),
    )

    api_retry = config.kwargs["retry_config"].kwargs["api_retry"]
    assert api_retry.kwargs == {"max_retries": review_mod.MAX_API_RETRIES}


def test_main_emits_escaped_github_error_annotation(monkeypatch, capsys):
    async def _fail():
        raise RuntimeError("boom 50%\r\n::add-mask::secret")

    monkeypatch.setattr(review_mod, "run_from_env", _fail)

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert review_mod.main() == 1
    assert capsys.readouterr().out == (
        "::error title=EvalBench PR review failed::"
        "RuntimeError: boom 50%25%0D%0A::add-mask::secret\n"
    )

    monkeypatch.delenv("GITHUB_ACTIONS")
    assert review_mod.main() == 1
    assert capsys.readouterr().out == ""
