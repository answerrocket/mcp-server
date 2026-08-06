"""Tool generation: required params get no default; annotations reflect scheduling-only."""
import inspect

import pytest
from mcp.server.fastmcp.tools import Tool

from mcp_server.skill_parameter import SkillParameter, HydratedSkillConfig
from mcp_server.utils import ToolFactory


def _config(scheduling_only=False):
    return HydratedSkillConfig(
        copilot_skill_id="csid",
        name="Trend Analysis",
        tool_description="trend",
        detailed_description="trend detailed",
        tool_name="trend_analysis",
        scheduling_only=scheduling_only,
        dataset_id=None,
        parameters=[
            SkillParameter(
                name="metrics", type_hint=list, description="metrics",
                required=True, is_multi=True, metadata_field=None, constrained_values=None,
            ),
            SkillParameter(
                name="growth_type", type_hint=str, description="growth",
                required=False, is_multi=False, metadata_field=None, constrained_values=["Y/Y", "P/P"],
            ),
        ],
    )


def test_required_param_has_no_default_optional_has_none():
    fn = ToolFactory.create_skill_tool_function(_config(), "http://x", "tok", "cop")
    sig = inspect.signature(fn)
    assert sig.parameters["metrics"].default is inspect.Parameter.empty   # required
    assert sig.parameters["growth_type"].default is None                  # optional
    assert sig.parameters["context"].kind == inspect.Parameter.KEYWORD_ONLY


def test_annotations_read_only_for_non_scheduling():
    ann = ToolFactory.create_tool_annotations(_config(scheduling_only=False))
    assert ann.readOnlyHint is True
    ann2 = ToolFactory.create_tool_annotations(_config(scheduling_only=True))
    assert ann2.readOnlyHint is False


def _schema_for(params):
    """Build a tool from these params and return the JSON Schema a client would see."""
    config = HydratedSkillConfig(
        copilot_skill_id="csid",
        name="Trend Analysis",
        tool_description="trend",
        detailed_description="trend detailed",
        tool_name="trend_analysis",
        scheduling_only=False,
        dataset_id=None,
        parameters=params,
    )
    fn = ToolFactory.create_skill_tool_function(config, "http://x", "tok", "cop")
    return Tool.from_function(fn, name=config.tool_name).parameters["properties"]


def _unwrap(prop):
    """Optional[...] renders as anyOf[X, null]; return the non-null branch."""
    for branch in prop.get("anyOf", [prop]):
        if branch.get("type") != "null":
            return branch
    return prop


def test_constrained_multi_param_puts_enum_on_items_not_the_array():
    """A multi-valued constrained param must constrain its ITEMS.

    Emitting {"type": "array", "enum": [...strings...]} is unsatisfiable -- no array
    value can equal a string -- so any client that enforces JSON Schema rejects every
    possible argument. M365 Copilot hit exactly this and refused to dispatch any call.
    """
    props = _schema_for([
        SkillParameter(
            name="metrics", type_hint=list, description="metrics",
            required=False, is_multi=True, metadata_field=None,
            constrained_values=["Turnover", "Gross_Profit"],
        ),
    ])
    metrics = _unwrap(props["metrics"])

    assert metrics["type"] == "array"
    assert "enum" not in metrics, "enum on an array type is unsatisfiable"
    assert metrics["items"]["enum"] == ["Turnover", "Gross_Profit"]


def test_constrained_scalar_param_keeps_enum_on_the_property():
    props = _schema_for([
        SkillParameter(
            name="growth_type", type_hint=str, description="growth",
            required=False, is_multi=False, metadata_field=None,
            constrained_values=["Y/Y", "P/P"],
        ),
    ])
    growth = _unwrap(props["growth_type"])

    assert growth["type"] == "string"
    assert growth["enum"] == ["Y/Y", "P/P"]


def test_constrained_multi_param_accepts_a_valid_argument():
    """End-to-end guard: a realistic argument must validate against the schema.

    Skipped unless jsonschema is installed -- it is not a test dependency, and the two
    structural assertions above already cover the regression.
    """
    jsonschema = pytest.importorskip("jsonschema")

    props = _schema_for([
        SkillParameter(
            name="metrics", type_hint=list, description="metrics",
            required=False, is_multi=True, metadata_field=None,
            constrained_values=["Turnover", "Gross_Profit"],
        ),
    ])
    schema = {"type": "object", "properties": props}
    jsonschema.Draft202012Validator(schema).validate({"metrics": ["Turnover"]})
