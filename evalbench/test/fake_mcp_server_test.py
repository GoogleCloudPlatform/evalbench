import os
import sys

import pytest
import yaml

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from util.fake_mcp_server import _build_tools

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_build_tools_defaults_annotations_to_none():
    tools = _build_tools([{"name": "ping", "description": "Ping"}])
    assert len(tools) == 1
    assert tools[0].annotations is None


def test_build_tools_forwards_annotations():
    tools = _build_tools([{
        "name": "list_instances",
        "description": "List instances",
        "annotations": {"readOnlyHint": True},
    }])
    assert tools[0].annotations is not None
    assert tools[0].annotations.readOnlyHint is True


@pytest.mark.parametrize("bad_annotations", ["read-only", ["readOnlyHint"]])
def test_build_tools_rejects_non_dict_annotations(bad_annotations):
    with pytest.raises(ValueError, match="annotations must be a mapping"):
        _build_tools([{"name": "list_instances", "annotations": bad_annotations}])


def test_codex_sandbox_model_marks_list_instances_read_only():
    model_path = os.path.join(
        _REPO_ROOT, "datasets", "model_configs", "codex_cli_sandbox_model.yaml"
    )
    with open(model_path, encoding="utf-8") as f:
        config = yaml.safe_load(f)
    tools = _build_tools(config["fake_mcp_tools"]["cloud-sql"])
    assert len(tools) == 1
    assert tools[0].name == "list_instances"
    assert tools[0].annotations is not None
    assert tools[0].annotations.readOnlyHint is True
