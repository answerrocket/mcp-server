"""A failed skill must surface as an error, not as an answer.

`skill_result.success` is True even when the run failed. Max signals failure two
other ways, and forwarding either as if it were an answer leaves the model holding
a prompt template with no facts -- which makes it fabricate one.

Payload shapes here are taken from real responses observed against a live Max agent.
"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from mcp_server.skill_parameter import SkillParameter, HydratedSkillConfig
from mcp_server.utils import ToolFactory


def _config():
    return HydratedSkillConfig(
        copilot_skill_id="csid",
        name="Metric Drivers",
        tool_description="drivers",
        detailed_description="drivers detailed",
        tool_name="metric_drivers",
        scheduling_only=False,
        dataset_id=None,
        parameters=[
            SkillParameter(
                name="metric", type_hint=str, description="metric",
                required=False, is_multi=False, metadata_field=None, constrained_values=None,
            ),
        ],
    )


async def _run_with(data):
    """Invoke the generated tool against a stubbed Max client returning `data`."""
    fn = ToolFactory.create_skill_tool_function(_config(), "http://x", "tok", "cop")

    client = MagicMock()
    client.can_connect.return_value = True
    client.skill.run.return_value = SimpleNamespace(success=True, error=[], data=data)

    context = MagicMock()
    context.info = AsyncMock()
    context.error = AsyncMock()

    with patch("mcp_server.utils.tool.ClientManager.create_client_from_context",
               return_value=client):
        return await fn(context=context, metric="Turnover")


async def test_failure_flag_is_surfaced_as_an_error():
    """Oxford Economics Explorer shape: __failure True, final_message None."""
    out = await _run_with({"__failure": True, "final_message": None})
    assert "failed" in out.lower()


async def test_failure_flag_includes_the_skill_message():
    """Metric Drivers shape: __failure True with an explanatory message."""
    out = await _run_with({
        "__failure": True,
        "final_message": "Please inform user that there was issue generating SQL.",
    })
    assert "failed" in out.lower()
    assert "issue generating SQL" in out


async def test_error_content_block_is_surfaced():
    """Earnings Report Explorer shape: the error lives only in content_blocks."""
    out = await _run_with({
        "final_message": "Respond in 2-3 sentences MAX. Refer to the linked documents.",
        "content_blocks": [{
            "title": "Error",
            "layout_json": json.dumps({
                "type": "Document",
                "children": [{
                    "type": "Paragraph",
                    "text": "<div><p>Error processing request: shapes (3072,) "
                            "and (1536,) not aligned</p></div>",
                }],
            }),
        }],
    })
    assert "failed" in out.lower()
    assert "not aligned" in out


async def test_present_but_none_final_message_is_not_returned_verbatim():
    """dict.get's default does not fire when the key exists with value None."""
    out = await _run_with({"final_message": None})
    assert out is not None
    assert "no message" in out.lower()


async def test_successful_skill_still_returns_its_message():
    out = await _run_with({"final_message": "Turnover grew 7.4% to EUR47.2M"})
    assert out == "Turnover grew 7.4% to EUR47.2M"


async def test_non_error_content_blocks_are_ignored():
    out = await _run_with({
        "final_message": "Turnover grew 7.4%",
        "content_blocks": [{"title": "Sources", "layout_json": "{}"}],
    })
    assert out == "Turnover grew 7.4%"
