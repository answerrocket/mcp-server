"""Tool registry for managing MCP tools."""

import asyncio
import logging
from typing import List, Optional, Callable
from mcp.server import FastMCP

from mcp_server.skill_parameter import HydratedSkillConfig
from mcp_server.utils import ToolFactory, SkillService, RequestContextExtractor, ClientManager
from answer_rocket.client import AnswerRocketClient

def _flatten_nullable_schema(mcp: FastMCP, tool_name: str) -> None:
    """Rewrite `anyOf: [X, {"type": "null"}]` properties to plain `X`.

    Every Max skill parameter arrives with is_required=False, so ToolFactory wraps
    it in Optional[...] and pydantic emits a nullable union. Microsoft 365 Copilot's
    orchestrator rejects those unions during its own parameter validation and never
    dispatches the call -- observed 2026-08-05 as five ListToolsRequests and zero
    CallToolRequests, with Copilot reporting a "schema validation error".

    Dropping the null branch is safe: nothing is required, and
    ArgumentValidator.validate_skill_arguments already skips None values, so an
    omitted parameter behaves identically. Optional[...] is left intact on the
    Python signature, so a client that does send an explicit null still validates.
    """
    try:
        tool = mcp._tool_manager._tools[tool_name]
    except (AttributeError, KeyError):
        logging.warning(f"Could not flatten schema for {tool_name}: tool not found")
        return

    props = (tool.parameters or {}).get("properties")
    if not props:
        return

    for name, prop in props.items():
        branches = prop.get("anyOf")
        if not branches or len(branches) != 2:
            continue

        non_null = [b for b in branches if b.get("type") != "null"]
        if len(non_null) != 1:
            continue

        merged = dict(non_null[0])
        # Preserve the annotations pydantic hoisted to the wrapper level.
        for carried in ("description", "title"):
            if carried in prop and carried not in merged:
                merged[carried] = prop[carried]
        # A `default: null` contradicts the now non-nullable type -- drop it.
        if "default" in prop and prop["default"] is not None:
            merged["default"] = prop["default"]

        props[name] = merged


class ToolRegistry:
    """Manages dynamic registration of skills as MCP tools.
    
    Tools are registered on-demand during each list_tools() call,
    supporting both context-based (remote) and static (local) copilot resolution.
    """
    
    def __init__(
        self, 
        mcp: FastMCP, 
        ar_url: str,
        ar_token: Optional[str] = None,
        copilot_id: Optional[str] = None,
    ):
        self.mcp = mcp
        self.ar_url = ar_url
        self.ar_token = ar_token
        self.copilot_id = copilot_id
        self._original_list_tools = None
        # Serialize the shared-tool-store mutation so concurrent list_tools() calls don't race.
        self._registration_lock = asyncio.Lock()
        # Short-lived per-copilot skill cache: copilot_id -> (expires_at, skill_configs).
        self._skill_cache: dict = {}
        self._skill_cache_ttl = 30.0
    
    def register_skills(self, skill_configs: List[HydratedSkillConfig]):
        """Register multiple skills as MCP tools."""
        for skill_config in skill_configs:
            try:
                self.register_skill(skill_config)
            except Exception as e:
                logging.error(f"Failed to register skill {skill_config.skill_name}: {e}")
    
    def register_skill(self, skill_config: HydratedSkillConfig):
        """Register a single skill as an MCP tool."""
        tool_func = ToolFactory.create_skill_tool_function(
            skill_config,
            self.ar_url,
            self.ar_token,
            self.copilot_id
        )
        
        annotations = ToolFactory.create_tool_annotations(skill_config)
        
        self.mcp.add_tool(
            tool_func,
            name=skill_config.tool_name,
            description=skill_config.detailed_description,
            annotations=annotations,
            structured_output=True
        )

        _flatten_nullable_schema(self.mcp, skill_config.tool_name)

        logging.info(f"Registered tool: {skill_config.tool_name}")
    
    def setup_dynamic_registration(self):
        """Set up dynamic tool registration."""
        self._original_list_tools = self.mcp.list_tools
        
        async def dynamic_list_tools():
            if not self.mcp:
                return []

            # Resolve the copilot BEFORE taking the lock (it reads request-scoped context).
            copilot_id = self._resolve_copilot_id()
            return await self._locked_list_tools(copilot_id)

        self.mcp._mcp_server.list_tools()(dynamic_list_tools)

    async def _locked_list_tools(self, copilot_id: Optional[str]):
        async with self._registration_lock:
            self.clear_tools()
            
            if not copilot_id:
                logging.error("No copilot_id available for tool registration")
                return await self._original_list_tools()
            
            await self._register_dynamic_tools(copilot_id)

            #self.register_refresh_tool()
            
            return await self._original_list_tools()
    
    def _resolve_copilot_id(self) -> Optional[str]:
        """Resolve copilot ID from request context or static configuration."""
        # in local mode, we use the copilot id from the static configuration
        if self.copilot_id:
            return self.copilot_id

        # in remote mode, we get the copilot id from the request context
        context = self.mcp.get_context()
        if context:
            copilot_id = RequestContextExtractor.extract_copilot_id(context)
            if copilot_id:
                return copilot_id

    async def _register_dynamic_tools(self, copilot_id: str):
        """Register tools dynamically for a specific copilot."""
        context = self.mcp.get_context()

        if context and not self.ar_url:
            # remote mode
            ar_url = str(context.request_context.request.base_url).rstrip("/")
            client = ClientManager.create_client_from_context(context, ar_url)
        else:
            # local mode
            if not self.ar_token:
                logging.error("AR token required for tool registration")
                return
            ar_url = self.ar_url
            client = AnswerRocketClient(ar_url, self.ar_token)
        
        if not client:
            logging.error("Failed to create AnswerRocket client")
            return

        skill_configs = self._get_skill_configs(client, copilot_id)

        if skill_configs:
            # Bind the static copilot id (None in remote mode) so tools resolve their
            # copilot from the request context at call time, not whoever registered them.
            temp_registry = ToolRegistry(
                mcp=self.mcp,
                ar_url=ar_url,
                ar_token=self.ar_token,
                copilot_id=self.copilot_id,
            )
            temp_registry.register_skills(skill_configs)
            

            logging.info(f"Registered {len(skill_configs)} skills for copilot {copilot_id}")
        else:
            logging.warning(f"No skills found for copilot {copilot_id}")

    def _get_skill_configs(self, client, copilot_id: str) -> List[HydratedSkillConfig]:
        """Fetch a copilot's skill configs via the cache (caller holds the lock)."""
        import time
        cached = self._skill_cache.get(copilot_id)
        if cached and cached[0] > time.monotonic():
            logging.info(f"Using cached skills for copilot {copilot_id}")
            return cached[1]

        skill_configs = SkillService.fetch_hydrated_reports(client, copilot_id)
        if skill_configs:
            self._skill_cache[copilot_id] = (time.monotonic() + self._skill_cache_ttl, skill_configs)
        return skill_configs
    

    async def send_tool_list_changed(self):
        """Send tool list changed notification."""
        context = self.mcp.get_context()
        if context and context._request_context:
            await context.session.send_tool_list_changed()
            logging.info("Sent tool list changed notification")
    
    def register_refresh_tool(self):
        """Register the tool to refresh the tool list."""
        async def refresh_tools() -> str:
            """Refresh the list of available tools by re-registering skills from the copilot.
            
            Use this tool when new skills have been added on the frontend but are not yet 
            visible in the tool list. This will fetch the latest skills for the current 
            copilot and update the available tools.
            
            Returns:
                str: Status message indicating success or failure of the refresh operation.
            """
            try:
                copilot_id = self._resolve_copilot_id()
                
                if not copilot_id:
                    return "No copilot ID available - unable to refresh tools. Please ensure you're authenticated and have access to a copilot."
                
                # Clear existing tools (except built-in ones)
                self.clear_tools()
                
                # Re-register the refresh tool so it's always available
                self.register_refresh_tool()
                
                # Register dynamic tools for the current copilot
                await self._register_dynamic_tools(copilot_id)
                
                # Send notification that tool list changed
                await self.send_tool_list_changed()
                
                return f"Successfully refreshed tools for copilot {copilot_id}. New tools should now be available to clients that support refreshing tools. Tell the user that currently Claude Code and Claude Desktop do not support this feature."
                
            except Exception as e:
                logging.error(f"Failed to refresh tools: {e}")
                return f"Error refreshing tools: {str(e)}. Please check the logs for more details."
        
        self.mcp.add_tool(
            refresh_tools,
            name="refresh_tools",
            description="Refresh the list of available tools by re-registering skills from the copilot. Use this when new skills have been added on the frontend but are not yet visible in the tool list.",
            structured_output=True
        )
        
        logging.info("Registered refresh_tools tool")
    
    def clear_tools(self):
        """Clear all registered tools."""
        if hasattr(self.mcp, '_tool_manager') and hasattr(self.mcp._tool_manager, '_tools'):
            self.mcp._tool_manager._tools.clear()
            logging.info("Cleared all tools from registry")