"""
Asta Tool Access Control System - Explicit Allowlist & Validation
All tool invocations must be validated before execution.
No arbitrary code execution, shell commands, or unrestricted operations.
"""
from typing import Dict, Any, List, Optional, Callable
from dataclasses import dataclass, field
from enum import Enum
import asyncio
import json
import re
import logging
import os
import time

logger = logging.getLogger(__name__)


class ToolCategory(Enum):
    READ_ONLY = "read_only"      # Safe reads (memory lookup, channel info)
    WRITE_MEMORY = "write_memory"  # Memory modifications
    CHANNEL_MOD = "channel_mod"    # Channel management
    ADMIN = "admin"                # Owner-only administrative actions
    SYSTEM = "system"              # System-level operations (restricted)
    SEARCH = "search"              # Web search tools


@dataclass
class ToolSchema:
    """Schema for tool validation."""
    name: str
    category: ToolCategory
    description: str
    parameters: Dict[str, Any]  # JSON schema for parameters
    required_permissions: int = 1  # Minimum permission level (1=USER, 3=OWNER)
    max_args: int = 10
    max_arg_length: int = 1000
    validator: Optional[Callable[[Dict[str, Any]], bool]] = None


class ToolRegistry:
    """Explicit allowlist of permitted tools with validation."""
    
    def __init__(self):
        self.tools: Dict[str, ToolSchema] = {}
        self._register_core_tools()
    
    def _register_core_tools(self):
        """Register all permitted tools with validation schemas."""
        
        # READ-ONLY TOOLS (USER level)
        self.register(ToolSchema(
            name="get_user_memory",
            category=ToolCategory.READ_ONLY,
            description="Get memory facts for a user",
            parameters={
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "pattern": "^\\d{17,20}$"}
                },
                "required": ["user_id"]
            },
            required_permissions=1,
            validator=lambda args: len(args.get("user_id", "")) <= 20
        ))
        
        self.register(ToolSchema(
            name="get_channel_memory",
            category=ToolCategory.READ_ONLY,
            description="Get channel summary memory",
            parameters={
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string", "pattern": "^\\d{17,20}$"}
                },
                "required": ["channel_id"]
            },
            required_permissions=1,
            validator=lambda args: len(args.get("channel_id", "")) <= 20
        ))
        
        self.register(ToolSchema(
            name="get_allowed_channels",
            category=ToolCategory.READ_ONLY,
            description="List all allowed channels",
            parameters={"type": "object", "properties": {}},
            required_permissions=1
        ))
        
        # WRITE MEMORY TOOLS (USER level - but validated)
        self.register(ToolSchema(
            name="save_user_fact",
            category=ToolCategory.WRITE_MEMORY,
            description="Save a fact about a user",
            parameters={
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "pattern": "^\\d{17,20}$"},
                    "fact_type": {"type": "string", "enum": ["facts", "likes", "dislikes", "inside_jokes", "relationship", "mood", "last_topics"]},
                    "content": {"type": "string", "maxLength": 500}
                },
                "required": ["user_id", "fact_type", "content"]
            },
            required_permissions=1,
            validator=lambda args: len(args.get("content", "")) <= 500
        ))
        
        # CHANNEL MOD TOOLS (OWNER level)
        self.register(ToolSchema(
            name="add_allowed_channel",
            category=ToolCategory.CHANNEL_MOD,
            description="Add a channel to allowed list",
            parameters={
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string", "pattern": "^\\d{17,20}$"},
                    "channel_name": {"type": "string", "maxLength": 100}
                },
                "required": ["channel_id", "channel_name"]
            },
            required_permissions=3,  # OWNER only
            validator=lambda args: len(args.get("channel_name", "")) <= 100
        ))
        
        self.register(ToolSchema(
            name="remove_allowed_channel",
            category=ToolCategory.CHANNEL_MOD,
            description="Remove a channel from allowed list",
            parameters={
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string", "pattern": "^\\d{17,20}$"}
                },
                "required": ["channel_id"]
            },
            required_permissions=3  # OWNER only
        ))
        
        # ADMIN TOOLS (OWNER level)
        self.register(ToolSchema(
            name="reset_user_memory",
            category=ToolCategory.ADMIN,
            description="Reset a user's memory (owner only)",
            parameters={
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "pattern": "^\\d{17,20}$"}
                },
                "required": ["user_id"]
            },
            required_permissions=3  # OWNER only
        ))
        
        self.register(ToolSchema(
            name="silence_channel",
            category=ToolCategory.ADMIN,
            description="Silence bot in channel (owner only)",
            parameters={
                "type": "object",
                "properties": {
                    "channel_id": {"type": "string", "pattern": "^\\d{17,20}$"},
                    "duration_seconds": {"type": "integer", "minimum": 60, "maximum": 86400}
                },
                "required": ["channel_id", "duration_seconds"]
            },
            required_permissions=3  # OWNER only
        ))
        
        # Register search tools
        _register_search_tools(self)

        # Register link fetcher tools (USER level)
        self.register(ToolSchema(
            name="fetch_anipirate_info",
            category=ToolCategory.SEARCH,
            description="Get info about AniPirate sites (anipirate.xyz, vyora.fun, animexia.site) and what each offers",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Title or site to look up", "minLength": 1, "maxLength": 200}
                },
                "required": ["query"]
            },
            required_permissions=1,
            validator=lambda args: len(args.get("query", "")) <= 200
        ))

        self.register(ToolSchema(
            name="fetch_vyora_info",
            category=ToolCategory.SEARCH,
            description="Search vyora.fun (via taizen.moe GraphQL) for where to watch a movie/TV/anime title",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Title to search for", "minLength": 1, "maxLength": 200}
                },
                "required": ["query"]
            },
            required_permissions=1,
            validator=lambda args: len(args.get("query", "")) <= 200
        ))

        self.register(ToolSchema(
            name="fetch_animexia_info",
            category=ToolCategory.SEARCH,
            description="Search animexia.site (via taizen.moe GraphQL) for where to watch an anime title",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Anime title to search for", "minLength": 1, "maxLength": 200}
                },
                "required": ["query"]
            },
            required_permissions=1,
            validator=lambda args: len(args.get("query", "")) <= 200
        ))
     
    def register(self, schema: ToolSchema):
        """Register a tool schema."""
        if schema.name in self.tools:
            raise ValueError(f"Tool already registered: {schema.name}")
        self.tools[schema.name] = schema
        logger.debug(f"Registered tool: {schema.name} (category: {schema.category.value})")
    
    def get_tool(self, name: str) -> ToolSchema:
        """Get tool schema by name."""
        return self.tools.get(name)
    
    def is_allowed(self, name: str) -> bool:
        """Check if tool is in allowlist."""
        return name in self.tools
    
    def get_allowed_tools(self, permission_level: int) -> List[str]:
        """Get list of tool names allowed for permission level."""
        return [
            name for name, schema in self.tools.items()
            if schema.required_permissions <= permission_level
        ]


class ToolValidator:
    """Validates tool invocations before execution."""
    
    def __init__(self, registry: ToolRegistry):
        self.registry = registry
        self.invocation_log: list = []
        self.max_log_entries = 1000
    
    def validate_invocation(
        self,
        tool_name: str,
        arguments: dict,
        user_id: str,
        user_permission_level: int
    ) -> tuple[bool, str]:
        """
        Validate a tool invocation.
        Returns (is_valid, error_message).
        """
        # 1. Check tool exists in allowlist
        if not self.registry.is_allowed(tool_name):
            return False, f"Unknown tool: {tool_name}"
        
        schema = self.registry.get_tool(tool_name)
        
        # 2. Check permissions
        if user_permission_level < schema.required_permissions:
            return False, f"Insufficient permissions for tool: {tool_name} (requires level {schema.required_permissions}, has {user_permission_level})"
        
        # 3. Validate argument count
        if len(arguments) > schema.max_args:
            return False, f"Too many arguments for {tool_name} (max {schema.max_args})"
        
        # 3b. Check required parameters
        if hasattr(schema.parameters, 'get'):
            required = schema.parameters.get('required', [])
            for req in required:
                if req not in arguments:
                    return False, f"Missing required parameter: {req}"
        
        # 4. Validate argument lengths
        for key, value in arguments.items():
            if isinstance(value, str) and len(value) > schema.max_arg_length:
                return False, f"Argument '{key}' exceeds max length ({schema.max_arg_length})"
        
        # 5. Run custom validator if provided
        if schema.validator and not schema.validator(arguments):
            return False, f"Argument validation failed for {tool_name}"
        
        # 6. Sanitize arguments (prevent injection)
        sanitized = self._sanitize_arguments(arguments)
        if sanitized != arguments:
            return False, "Arguments contain invalid characters"
        
        return True, ""
    
    def _sanitize_arguments(self, args: dict) -> dict:
        """Sanitize arguments - reject dangerous patterns."""
        sanitized = {}
        dangerous_patterns = [
            r'__.*__',           # Python dunder methods
            r'eval\s*\(',        # eval()
            r'exec\s*\(',        # exec()
            r'import\s+',        # imports
            r'__import__',       # __import__
            r'subprocess',       # subprocess
            r'os\.system',       # os.system
            r'open\s*\(',        # file operations
            r'file\s*\(',        # file()
            r'input\s*\(',       # input()
            r'compile\s*\(',     # compile()
            r'getattr\s*\(',     # getattr
            r'setattr\s*\(',     # setattr
            r'delattr\s*\(',     # delattr
            r'globals\s*\(',     # globals()
            r'locals\s*\(',      # locals()
            r'vars\s*\(',        # vars()
        ]
        
        for key, value in args.items():
            if isinstance(value, str):
                # Check for dangerous patterns
                for pattern in dangerous_patterns:
                    if re.search(pattern, value, re.IGNORECASE):
                        logger.warning(f"Dangerous pattern detected in tool arg: {pattern}")
                        return {}  # Return empty to signal rejection
                
                # Limit length
                if len(value) > 5000:
                    return {}
                
                sanitized[key] = value
            elif isinstance(value, (int, float, bool)):
                sanitized[key] = value
            elif isinstance(value, list):
                # Validate list elements
                if len(value) > 100:
                    return {}
                sanitized[key] = [self._sanitize_value(v) for v in value]
            elif isinstance(value, dict):
                if len(value) > 20:
                    return {}
                sanitized[key] = {k: self._sanitize_value(v) for k, v in value.items()}
            else:
                sanitized[key] = value
        
        return sanitized
    
    def _sanitize_value(self, value):
        if isinstance(value, str):
            # Check dangerous patterns
            dangerous_patterns = [
                r'__.*__', r'eval\s*\(', r'exec\s*\(', r'import\s+',
                r'__import__', r'subprocess', r'os\.system'
            ]
            for pattern in dangerous_patterns:
                if re.search(pattern, value, re.IGNORECASE):
                    return ""
            return value[:5000] if len(value) > 5000 else value
        return value
    
    def log_invocation(
        self,
        tool_name: str,
        arguments: dict,
        user_id: str,
        success: bool,
        error: str = None
    ):
        """Log tool invocation for audit trail."""
        import time
        entry = {
            "timestamp": time.time(),
            "tool": tool_name,
            "user_id": user_id,
            "arguments": {k: (v[:100] if isinstance(v, str) else v) for k, v in arguments.items()},
            "success": success,
            "error": error
        }
        
        self.invocation_log.append(entry)
        if len(self.invocation_log) > self.max_log_entries:
            self.invocation_log = self.invocation_log[-self.max_log_entries:]
        
        logger.info(f"TOOL_INVOCATION: {tool_name} by {user_id} - {'SUCCESS' if success else 'FAILED'}: {error or 'OK'}")
    
    def get_recent_invocations(self, limit: int = 100) -> list:
        """Get recent tool invocations for audit."""
        return self.invocation_log[-limit:]


# Global instances
_tool_registry = None
_tool_validator = None

def get_tool_registry() -> ToolRegistry:
    global _tool_registry
    if _tool_registry is None:
        _tool_registry = ToolRegistry()
    return _tool_registry


def get_tool_validator() -> ToolValidator:
    global _tool_validator
    if _tool_validator is None:
        _tool_validator = ToolValidator(get_tool_registry())
    return _tool_validator


def validate_tool_invocation(
    tool_name: str,
    arguments: dict,
    user_id: str,
    user_permission_level: int
) -> tuple[bool, str]:
    """Validate a tool invocation - main entry point."""
    validator = get_tool_validator()
    return validator.validate_invocation(tool_name, arguments, user_id, user_permission_level)


def log_tool_invocation(
    tool_name: str,
    arguments: dict,
    user_id: str,
    success: bool,
    error: str = None
):
    """Log tool invocation for audit."""
    get_tool_validator().log_invocation(tool_name, arguments, user_id, success, error)


def get_user_permission_level(user_id: str) -> int:
    """Get user permission level (1=USER, 3=OWNER)."""
    from asta_permissions import get_permission_manager
    pm = get_permission_manager()
    if pm.is_owner(user_id):
        return 3  # OWNER
    return 1  # USER


# ============================================================
# SEARCH TOOLS - Tavily (primary) + Serper (fallback)
# ============================================================

# Global search state for fallback logic
_search_state = {
    "tavily_failures": 0,
    "serper_failures": 0,
    "duckduckgo_failures": 0,
    "wikipedia_failures": 0,
    "last_tavily_failure": 0,
    "last_serper_failure": 0,
    "last_duckduckgo_failure": 0,
    "last_wikipedia_failure": 0,
    "circuit_breaker_threshold": 3,  # failures before switching
    "circuit_breaker_timeout": 300,  # 5 minutes
}

def _get_tavily_client():
    """Lazy-load Tavily client."""
    api_key = os.getenv("TAVILY_API_KEY")
    if not api_key:
        return None
    try:
        from tavily import TavilyClient
        return TavilyClient(api_key=api_key)
    except ImportError:
        logger.warning("tavily-python not installed")
        return None
    except Exception as e:
        logger.error(f"Failed to init Tavily client: {e}")
        return None


def _get_serper_client():
    """Lazy-load Serper client."""
    api_key = os.getenv("SERPER_API_KEY")
    if not api_key or api_key == "your_serper_api_key_here":
        return None
    # Serper uses simple HTTP requests, no special client needed
    return {"api_key": api_key, "base_url": "https://google.serper.dev/search"}


def _call_tavily_search(query: str, max_results: int = 5) -> dict:
    """Call Tavily search API over plain HTTP (no tavily-python package needed)."""
    api_key = os.getenv("TAVILY_API_KEY")
    if not api_key or "your_" in api_key or api_key.endswith("_here"):
        return {"error": "Tavily not configured", "success": False}
    try:
        import requests
        response = requests.post(
            "https://api.tavily.com/search",
            headers={"Content-Type": "application/json"},
            json={
                "api_key": api_key,
                "query": query,
                "max_results": max_results,
                "include_answer": True,
                "include_raw_content": False,
                "search_depth": "basic",
            },
            timeout=15,
        )
        if response.status_code == 200:
            return {"success": True, "data": response.json()}
        return {"error": f"Tavily HTTP {response.status_code}", "success": False}
    except Exception as e:
        logger.error(f"Tavily search error: {e}")
        return {"error": str(e), "success": False}


def _call_duckduckgo_search(query: str, max_results: int = 5) -> dict:
    """Keyless live web search via DuckDuckGo Lite (no API key required).

    Last-resort provider when Tavily/Serper keys are absent or failing, so
    live search works on the free tier with zero configuration.
    """
    try:
        import requests
        from html.parser import HTMLParser
        from urllib.parse import urlparse, parse_qs, unquote

        class _Parser(HTMLParser):
            """Parses both lite.duckduckgo.com (result-link/result-snippet)
            and html.duckduckgo.com (result__a/result__snippet) markup."""

            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.results = []
                self._title = None
                self._href = None
                self._capture = None
                self._capture_tag = None
                self._buf = []

            def _emit(self, snippet):
                if self._title:
                    href = self._href or ""
                    if href.startswith("//"):
                        href = "https:" + href
                    parsed = urlparse(href)
                    qs = parse_qs(parsed.query)
                    url = unquote(qs["uddg"][0]) if "uddg" in qs else href
                    self.results.append({"title": self._title, "url": url, "content": snippet})
                    self._title = None
                    self._href = None

            def handle_starttag(self, tag, attrs):
                attrs_d = dict(attrs)
                classes = (attrs_d.get("class") or "")
                if tag == "a" and ("result-link" in classes or "result__a" in classes):
                    self._capture = "title"
                    self._capture_tag = tag
                    self._buf = []
                    self._href = attrs_d.get("href") or ""
                elif (tag == "td" and "result-snippet" in classes) or "result__snippet" in classes:
                    self._capture = "snippet"
                    self._capture_tag = tag
                    self._buf = []

            def handle_data(self, data):
                if self._capture:
                    self._buf.append(data)

            def handle_endtag(self, tag):
                if self._capture == "title" and tag == self._capture_tag:
                    self._title = " ".join("".join(self._buf).split())
                    self._capture = None
                    self._capture_tag = None
                elif self._capture == "snippet" and tag == self._capture_tag:
                    snippet = " ".join("".join(self._buf).split())
                    self._capture = None
                    self._capture_tag = None
                    self._emit(snippet)

        # NOTE: some UA strings trigger DDG's HTTP-202 anti-bot page; a full
        # Chrome UA on lite, then the html endpoint, both work reliably.
        ua = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        }
        last_error = "DuckDuckGo returned no results"
        plain_ua = dict(ua, **{"User-Agent": "Mozilla/5.0"})
        for endpoint, hdrs in (
            ("https://lite.duckduckgo.com/lite/", ua),
            ("https://lite.duckduckgo.com/lite/", plain_ua),
            ("https://html.duckduckgo.com/html/", ua),
        ):
            try:
                response = requests.get(endpoint, params={"q": query}, headers=hdrs, timeout=15)
            except Exception as e:
                last_error = f"DuckDuckGo request failed: {e}"
                continue
            if response.status_code != 200:
                last_error = f"DuckDuckGo HTTP {response.status_code}"
                continue
            parser = _Parser()
            parser.feed(response.text or "")
            results = parser.results[:max_results]
            if results:
                return {"success": True, "data": {"query": query, "results": results}}
            last_error = "DuckDuckGo returned no results"
        return {"error": last_error, "success": False}
    except Exception as e:
        logger.error(f"DuckDuckGo search error: {e}")
        return {"error": str(e), "success": False}


def _call_wikipedia_search(query: str, max_results: int = 5) -> dict:
    """Keyless factual search via the Wikipedia API (reliable, no bot walls).

    Fallback when DuckDuckGo is throttling (HTTP 202) or unreachable.
    """
    try:
        import html as _html
        import requests
        from urllib.parse import quote

        response = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "list": "search",
                "srsearch": query,
                "srlimit": max_results,
                "format": "json",
            },
            headers={"User-Agent": "AstaBot/1.0 (Discord bot web search)"},
            timeout=15,
        )
        if response.status_code != 200:
            return {"error": f"Wikipedia HTTP {response.status_code}", "success": False}
        items = ((response.json() or {}).get("query") or {}).get("search") or []
        results = []
        for item in items:
            title = item.get("title") or ""
            if not title:
                continue
            snippet = _html.unescape(re.sub(r"<[^>]+>", "", item.get("snippet") or ""))
            snippet = " ".join(snippet.split())
            url = "https://en.wikipedia.org/wiki/" + quote(title.replace(" ", "_"), safe="/")
            results.append({"title": title, "url": url, "content": snippet})
        if not results:
            return {"error": "Wikipedia returned no results", "success": False}
        return {"success": True, "data": {"query": query, "results": results}}
    except Exception as e:
        logger.error(f"Wikipedia search error: {e}")
        return {"error": str(e), "success": False}


def _call_serper_search(query: str, max_results: int = 5) -> dict:
    """Call Serper search API."""
    serper = _get_serper_client()
    if not serper:
        return {"error": "Serper not configured", "success": False}
    
    try:
        import requests
        response = requests.post(
            serper["base_url"],
            headers={"X-API-KEY": serper["api_key"], "Content-Type": "application/json"},
            json={"q": query, "num": max_results},
            timeout=15
        )
        if response.status_code == 200:
            return {"success": True, "data": response.json()}
        else:
            return {"error": f"Serper HTTP {response.status_code}", "success": False}
    except Exception as e:
        logger.error(f"Serper search error: {e}")
        return {"error": str(e), "success": False}


def _check_circuit_breaker(provider: str) -> bool:
    """Check if provider circuit breaker is open."""
    global _search_state
    now = time.time()
    if provider == "tavily":
        if _search_state["tavily_failures"] >= _search_state["circuit_breaker_threshold"]:
            if now - _search_state["last_tavily_failure"] < _search_state["circuit_breaker_timeout"]:
                return True  # Circuit open
            else:
                # Reset after timeout
                _search_state["tavily_failures"] = 0
    elif provider == "serper":
        if _search_state["serper_failures"] >= _search_state["circuit_breaker_threshold"]:
            if now - _search_state["last_serper_failure"] < _search_state["circuit_breaker_timeout"]:
                return True
            else:
                _search_state["serper_failures"] = 0
    elif provider == "duckduckgo":
        if _search_state["duckduckgo_failures"] >= _search_state["circuit_breaker_threshold"]:
            if now - _search_state["last_duckduckgo_failure"] < _search_state["circuit_breaker_timeout"]:
                return True
            else:
                _search_state["duckduckgo_failures"] = 0
    elif provider == "wikipedia":
        if _search_state["wikipedia_failures"] >= _search_state["circuit_breaker_threshold"]:
            if now - _search_state["last_wikipedia_failure"] < _search_state["circuit_breaker_timeout"]:
                return True
            else:
                _search_state["wikipedia_failures"] = 0
    return False


def _record_failure(provider: str):
    """Record a failure for circuit breaker."""
    global _search_state
    now = time.time()
    if provider == "tavily":
        _search_state["tavily_failures"] += 1
        _search_state["last_tavily_failure"] = time.time()
    elif provider == "serper":
        _search_state["serper_failures"] += 1
        _search_state["last_serper_failure"] = time.time()
    elif provider == "duckduckgo":
        _search_state["duckduckgo_failures"] += 1
        _search_state["last_duckduckgo_failure"] = time.time()
    elif provider == "wikipedia":
        _search_state["wikipedia_failures"] += 1
        _search_state["last_wikipedia_failure"] = time.time()


def _record_success(provider: str):
    """Record success, reset failure count."""
    global _search_state
    if provider == "tavily":
        _search_state["tavily_failures"] = 0
    elif provider == "serper":
        _search_state["serper_failures"] = 0
    elif provider == "duckduckgo":
        _search_state["duckduckgo_failures"] = 0
    elif provider == "wikipedia":
        _search_state["wikipedia_failures"] = 0


def web_search(query: str, max_results: int = 5) -> dict:
    """
    Search the web with automatic fallback: Tavily -> Serper -> DuckDuckGo Lite -> Wikipedia (keyless).
    
    Returns:
        dict: {"success": bool, "data": dict, "provider": str, "error": str}
    """
    if not query or not query.strip():
        return {"success": False, "error": "Empty query"}
    
    query = query.strip()
    max_results = min(max(1, max_results), 10)
    
    # Try Tavily first (primary)
    if not _check_circuit_breaker("tavily"):
        logger.info(f"[SEARCH] Trying Tavily for: {query[:50]}...")
        result = _call_tavily_search(query, max_results)
        if result.get("success"):
            _record_success("tavily")
            return {"success": True, "data": result["data"], "provider": "tavily"}
        else:
            _record_failure("tavily")
            logger.warning(f"Tavily failed: {result.get('error')}")
    
    # Fallback to Serper
    if not _check_circuit_breaker("serper"):
        logger.info(f"[SEARCH] Falling back to Serper for: {query[:50]}...")
        result = _call_serper_search(query, max_results)
        if result.get("success"):
            _record_success("serper")
            return {"success": True, "data": result["data"], "provider": "serper"}
        else:
            _record_failure("serper")
            logger.warning(f"Serper failed: {result.get('error')}")

    # Keyless fallback: DuckDuckGo Lite (always available, no API key needed)
    if not _check_circuit_breaker("duckduckgo"):
        logger.info(f"[SEARCH] Falling back to DuckDuckGo Lite for: {query[:50]}...")
        result = _call_duckduckgo_search(query, max_results)
        if result.get("success"):
            _record_success("duckduckgo")
            return {"success": True, "data": result["data"], "provider": "duckduckgo"}
        else:
            _record_failure("duckduckgo")
            logger.warning(f"DuckDuckGo failed: {result.get('error')}")

    # Keyless factual fallback: Wikipedia API (when DuckDuckGo is throttling)
    if not _check_circuit_breaker("wikipedia"):
        logger.info(f"[SEARCH] Falling back to Wikipedia for: {query[:50]}...")
        result = _call_wikipedia_search(query, max_results)
        if result.get("success"):
            _record_success("wikipedia")
            return {"success": True, "data": result["data"], "provider": "wikipedia"}
        else:
            _record_failure("wikipedia")
            logger.warning(f"Wikipedia failed: {result.get('error')}")

    # All providers failed (circuit open or network error)
    return {"success": False, "error": "Search unavailable right now"}


def web_search_tool(arguments: dict, user_id: str, user_permission_level: int) -> tuple[bool, str, dict]:
    """
    Tool handler for web_search.
    Returns (success, error_message, result_dict).
    """
    # Validate arguments
    if not isinstance(arguments, dict):
        return False, "Arguments must be a dictionary", {}
    
    query = arguments.get("query", "").strip()
    if not query:
        return False, "Query parameter 'query' is required", {}
    
    max_results = arguments.get("max_results", 5)
    if not isinstance(max_results, int) or max_results < 1 or max_results > 10:
        return False, "max_results must be integer 1-10", {}
    
    # Check permissions (USER level = 1)
    if user_permission_level < 1:
        return False, "Insufficient permissions for web search", {}
    
    # Execute search
    result = web_search(query=arguments["query"], max_results=max_results)
    
    if result.get("success"):
        # Log successful invocation
        log_tool_invocation("web_search", {"query": arguments["query"], "max_results": max_results}, 
                           "user_id", True)
        return True, "", {"data": result["data"], "provider": result["provider"]}
    else:
        log_tool_invocation("web_search", {"query": arguments.get("query", "")}, 
                           "user_id", False, result.get("error", "Search failed"))
        return False, result.get("error", "Search failed"), {}


# ============================================================
# IMAGE GENERATION TOOL - Cloudflare Workers AI + Pollinations
# ============================================================

import base64
import mimetypes

_CLOUDFLARE_IMAGE_MODEL = os.getenv("CLOUDFLARE_IMAGE_MODEL", "@cf/black-forest-labs/flux-2-klein-4b")
_POLLINATIONS_MODELS = ["flux", "flux-realism", "turbo"]


def _env_seconds(name: str, default: float) -> float:
    try:
        return max(1.0, float(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return float(default)


# Hard caps so a slow media provider can never hang a reply indefinitely.
_IMAGE_TOTAL_TIMEOUT = _env_seconds("IMAGE_TOTAL_TIMEOUT", 30)
_IMAGE_REQUEST_TIMEOUT = _env_seconds("IMAGE_REQUEST_TIMEOUT", 25)
_VOICE_TIMEOUT = _env_seconds("VOICE_TIMEOUT", 20)


def _generate_image_cloudflare(prompt: str, timeout: float = None) -> dict:
    """Generate image via Cloudflare Workers AI (multipart form for flux-2 models)."""
    account_id = os.getenv("CLOUDFLARE_ACCOUNT_ID")
    api_token = os.getenv("CLOUDFLARE_API_TOKEN")
    if not account_id or not api_token:
        return {"success": False, "error": "Cloudflare not configured (missing CLOUDFLARE_ACCOUNT_ID or CLOUDFLARE_API_TOKEN)"}
    
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{_CLOUDFLARE_IMAGE_MODEL}"
    headers = {"Authorization": f"Bearer {api_token}"}
    
    try:
        import requests
        # Cloudflare Workers AI for flux-2 models expects multipart form-data
        files = {"prompt": (None, prompt)}
        req_timeout = timeout if timeout is not None else _IMAGE_REQUEST_TIMEOUT
        r = requests.post(url, headers=headers, files=files, timeout=max(1.0, req_timeout))
        if r.status_code == 200:
            data = r.json()
            if data.get("success") and data.get("result"):
                # Cloudflare returns base64 image in result.image
                img_b64 = data["result"].get("image")
                if img_b64:
                    return {"success": True, "image_base64": img_b64, "provider": "cloudflare"}
            return {"success": False, "error": f"Cloudflare API error: {data.get('errors', data)}"}
        return {"success": False, "error": f"Cloudflare HTTP {r.status_code}: {r.text[:200]}"}
    except Exception as e:
        return {"success": False, "error": f"Cloudflare exception: {e}"}


def _generate_image_pollinations(prompt: str, deadline: float = None) -> dict:
    """Generate image via Pollinations (free, watermarked, 1 req/45s per IP)."""
    end_at = deadline if deadline is not None else time.time() + _IMAGE_TOTAL_TIMEOUT
    last_error = "all models exhausted or rate limited"
    try:
        import requests
        for model in _POLLINATIONS_MODELS:
            remaining = end_at - time.time()
            if remaining <= 1.0:
                last_error = "timed out"
                break
            url = f"https://image.pollinations.ai/prompt/{requests.utils.quote(prompt)}"
            params = {"model": model, "width": 1024, "height": 1024, "nologo": "true", "private": "true"}
            with requests.get(url, params=params, timeout=min(remaining, _IMAGE_REQUEST_TIMEOUT), stream=True) as r:
                if r.status_code == 200 and "image" in (r.headers.get("Content-Type") or ""):
                    img_bytes = r.content
                    if img_bytes:
                        img_b64 = base64.b64encode(img_bytes).decode()
                        return {"success": True, "image_base64": img_b64, "provider": f"pollinations:{model}"}
                    last_error = "empty response"
                elif r.status_code in (402, 429):
                    # Rate limited: try the next model once instead of sleeping 45-60s.
                    last_error = f"HTTP {r.status_code} rate limited"
                else:
                    last_error = f"HTTP {r.status_code}"
        return {"success": False, "error": f"Pollinations: {last_error}"}
    except Exception as e:
        return {"success": False, "error": f"Pollinations exception: {e}"}


def generate_image(prompt: str) -> dict:
    """
    Generate an image. Cloudflare Workers AI primary, Pollinations fallback.
    Returns {"success": bool, "image_base64": str, "provider": str} or {"success": False, "error": str}.
    Total time is hard-capped by _IMAGE_TOTAL_TIMEOUT.
    """
    if not prompt or not prompt.strip():
        return {"success": False, "error": "Empty prompt"}
    
    deadline = time.time() + _IMAGE_TOTAL_TIMEOUT
    # Cloudflare primary
    cf_timeout = min(_IMAGE_REQUEST_TIMEOUT, max(1.0, deadline - time.time()))
    result = _generate_image_cloudflare(prompt.strip(), timeout=cf_timeout)
    if result.get("success"):
        return result
    if time.time() >= deadline - 1.0:
        return {"success": False, "error": "Image generation timed out"}
    
    # Pollinations fallback (bounded by the same overall deadline)
    logger.warning(f"Cloudflare image gen failed: {result.get('error')}; trying Pollinations...")
    result = _generate_image_pollinations(prompt.strip(), deadline=deadline)
    return result


def generate_image_tool(arguments: dict, user_id: str, user_permission_level: int) -> tuple[bool, str, dict]:
    """
    Tool handler for generate_image.
    Returns (success, error_message, result_dict) where result_dict contains image_base64 and provider.
    """
    if not isinstance(arguments, dict):
        return False, "Arguments must be a dictionary", {}
    
    prompt = arguments.get("prompt", "").strip()
    if not prompt:
        return False, "Prompt parameter 'prompt' is required", {}
    
    if user_permission_level < 1:
        return False, "Insufficient permissions for image generation", {}
    
    result = generate_image(prompt)
    
    if result.get("success"):
        log_tool_invocation("generate_image", {"prompt": prompt}, user_id, True)
        try:
            import tempfile
            img_bytes = base64.b64decode(result["image_base64"])
            if img_bytes.startswith(b"\xff\xd8\xff"):
                suffix = ".jpg"
            elif img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP":
                suffix = ".webp"
            else:
                suffix = ".png"
            fd, path = tempfile.mkstemp(prefix="asta-image-", suffix=suffix)
            with os.fdopen(fd, "wb") as f:
                f.write(img_bytes)
            return True, "", {"file_path": path, "provider": result["provider"]}
        except Exception as e:
            logger.warning(f"generate_image: failed to save image file: {e}")
            return False, "Image generation failed", {}
    else:
        log_tool_invocation("generate_image", {"prompt": prompt}, user_id, False, result.get("error"))
        return False, result.get("error", "Image generation failed"), {}


# ============================================================
# VOICE GENERATION TOOL - edge-tts
# ============================================================

import tempfile

_VOICE_MAP = {
    "en": "en-US-ChristopherNeural",    # English male (default)
    "en-f": "en-US-EmmaNeural",          # English female
    "hi": "hi-IN-MadhurNeural",          # Hindi male (Devanagari script)
    "bn": "bn-BD-PradeepNeural",         # Bangla male (Bengali script)
    "ja": "ja-JP-KeitaNeural",           # Japanese male
    "ko": "ko-KR-InJoonNeural",          # Korean male
    "zh": "zh-CN-YunxiNeural",           # Chinese male
}


def _detect_voice_lang(text: str) -> str:
    """Detect language for voice from text script (same logic as reply language)."""
    if not text:
        return "en"
    if re.search(r"[\u0900-\u097F]", text):  # Devanagari = Hindi
        return "hi"
    if re.search(r"[\u0980-\u09FF]", text):  # Bengali = Bangla
        return "bn"
    if re.search(r"[\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF]", text):  # Japanese
        return "ja"
    if re.search(r"[\uAC00-\uD7AF]", text):  # Korean
        return "ko"
    if re.search(r"[\u4E00-\u9FFF]", text):  # Chinese
        return "zh"
    return "en"


async def _generate_voice_edge_tts(text: str, voice: str = None) -> dict:
    """Generate voice mp3 via edge-tts, return file path. Hard-capped by _VOICE_TIMEOUT."""
    if not voice:
        lang = _detect_voice_lang(text)
        voice = _VOICE_MAP.get(lang, "en-US-ChristopherNeural")
    tmp_path = None
    try:
        import edge_tts
        # Create temp file
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
            tmp_path = tmp.name
        communicate = edge_tts.Communicate(text, voice)
        await asyncio.wait_for(communicate.save(tmp_path), timeout=_VOICE_TIMEOUT)
        if not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
            raise RuntimeError("edge-tts produced no audio")
        return {"success": True, "file_path": tmp_path, "voice": voice}
    except asyncio.TimeoutError:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return {"success": False, "error": f"edge-tts timed out after {_VOICE_TIMEOUT:.0f}s"}
    except Exception as e:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return {"success": False, "error": f"edge-tts error: {e}"}


async def generate_voice(text: str, voice: str = None) -> dict:
    """
    Generate voice mp3 via edge-tts.
    Returns {"success": True, "file_path": str, "voice": str} or {"success": False, "error": str}.
    """
    if not text or not text.strip():
        return {"success": False, "error": "Empty text"}
    if len(text) > 400:
        return {"success": False, "error": "Text too long (max 400 chars)"}
    return await _generate_voice_edge_tts(text.strip(), voice)


async def generate_voice_tool(arguments: dict, user_id: str, user_permission_level: int) -> tuple[bool, str, dict]:
    """
    Tool handler for generate_voice.
    Returns (success, error_message, result_dict) with file_path and voice used.
    """
    if not isinstance(arguments, dict):
        return False, "Arguments must be a dictionary", {}
    
    text = arguments.get("text", "").strip()
    if not text:
        return False, "Text parameter 'text' is required", {}
    
    if user_permission_level < 1:
        return False, "Insufficient permissions for voice generation", {}
    
    voice = arguments.get("voice")
    if voice:
        # Accept known voices case-insensitively ("en-us-emmaneural").
        _known = {v.lower(): v for v in _VOICE_MAP.values()}
        _canonical = _known.get(str(voice).strip().lower())
        if _canonical:
            voice = _canonical
        else:
            # Unknown override: still deliver the requested audio using the
            # auto-detected default voice instead of failing the whole request.
            logger.warning(f"generate_voice: unknown voice {voice!r}; using auto-detected voice")
            voice = None
    
    result = await generate_voice(text, voice)
    
    if result.get("success"):
        log_tool_invocation("generate_voice", {"text": text, "voice": result.get("voice")}, user_id, True)
        return True, "", {"file_path": result["file_path"], "voice": result["voice"]}
    else:
        log_tool_invocation("generate_voice", {"text": text}, user_id, False, result.get("error"))
        return False, result.get("error", "Voice generation failed"), {}


# ============================================================
# LINK FETCHER TOOLS - AniPirate sites
# ============================================================

TAIZEN_GRAPHQL_URL = "https://taizen.moe/api/graphql"

_MEDIA_SEARCH_QUERY = """
query MediaSearch($search: String!) {
  Media(search: $search, type: ANIME) {
    id
    idMal
    title { romaji english native }
    type
    format
    status
    episodes
    season
    seasonYear
    description
    coverImage { large medium }
    genres
    synonyms
    streamingEpisodes { title url site }
    siteUrl
    meanScore
    popularity
  }
}
"""


def _taizen_search(query: str) -> dict:
    """Query taizen.moe GraphQL for a title's streaming info."""
    try:
        import requests
        r = requests.post(
            TAIZEN_GRAPHQL_URL,
            json={"query": _MEDIA_SEARCH_QUERY, "variables": {"search": query}},
            timeout=15,
        )
        if r.status_code != 200:
            return {"success": False, "error": f"taizen.moe HTTP {r.status_code}"}
        data = r.json()
        if data.get("errors"):
            return {"success": False, "error": str(data["errors"])[:200]}
        media = data.get("data", {}).get("Media")
        if not media:
            return {"success": False, "error": "No results found"}
        return {"success": True, "data": media}
    except Exception as e:
        return {"success": False, "error": str(e)[:200]}


def _format_streaming_info(media: dict, site_name: str) -> dict:
    """Format taizen.moe Media result into a watch-info dict."""
    if not media:
        return {}

    title_obj = media.get("title") or {}
    title = title_obj.get("english") or title_obj.get("romaji") or "Unknown"

    # Collect unique streaming sites from episodes
    stream_sites = {}
    for ep in (media.get("streamingEpisodes") or []):
        site = ep.get("site")
        url = ep.get("url")
        if site and url:
            stream_sites.setdefault(site, []).append(url)

    # Build summary of where to watch
    watch_summary_parts = []
    for site, urls in stream_sites.items():
        watch_summary_parts.append(f"{site}: {urls[0]}")

    return {
        "title": title,
        "type": media.get("type", "ANIME"),
        "format": media.get("format", "TV"),
        "status": media.get("status", "UNKNOWN"),
        "episodes": media.get("episodes"),
        "season": media.get("season"),
        "seasonYear": media.get("seasonYear"),
        "description": (media.get("description") or "")[:300],
        "genres": media.get("genres") or [],
        "coverImage": (media.get("coverImage") or {}).get("large"),
        "siteUrl": media.get("siteUrl"),
        "meanScore": media.get("meanScore"),
        "popularity": media.get("popularity"),
        "streamingSites": stream_sites,
        "watchSummary": "; ".join(watch_summary_parts) if watch_summary_parts else "No streaming links found",
    }


def fetch_anipirate_info(query: str) -> dict:
    """
    Get info about AniPirate sites (anipirate.xyz, vyora.fun, animexia.site)
    and what each offers. Returns known site info from the directory.
    """
    q = (query or "").strip().lower()

    # Known AniPirate sites from directory (system prompt knowledge)
    sites = {
        "anipirate.xyz": {
            "name": "AniPirate",
            "url": "https://anipirate.xyz/",
            "description": "Main AniPirate index/hub — directory of 253+ entries and 256 guides to ad-free anime, movie, and streaming sites, apps, and tools. Updated daily.",
            "best_for": "Finding where to watch anything — always start here.",
        },
        "vyora.fun": {
            "name": "Vyora",
            "url": "https://vyora.fun/",
            "description": "Movies, TV, and anime streaming site built by Taj, with trending/movies/TV/anime sections, watchlist saving and continue-watching.",
            "best_for": "Watching movies, TV shows, and anime with a watchlist.",
        },
        "animexia.site": {
            "name": "Animexia",
            "url": "https://animexia.site/",
            "description": "Ad-free anime site made by Taj: subtitled and dubbed series and films, follow new episodes, save favorites, resume where you left off.",
            "best_for": "Ad-free anime streaming with favorites and resume.",
        },
        "app.anipirate.xyz": {
            "name": "AniPirate App",
            "url": "https://app.anipirate.xyz/",
            "description": "AniPirate web app interface.",
            "best_for": "App-based access to AniPirate directory.",
        },
        "imgdb.xyz": {
            "name": "ImgDB",
            "url": "https://imgdb.xyz/",
            "description": "Image database related to AniPirate.",
            "best_for": "Image lookups.",
        },
    }

    # Filter sites matching the query
    results = []
    for domain, info in sites.items():
        if not q or q in domain or q in info["name"].lower() or q in info["description"].lower():
            results.append(info)

    if not results:
        results = [sites["anipirate.xyz"]]

    return {
        "success": True,
        "provider": "anipirate_directory",
        "data": {
            "query": query,
            "sites": results,
            "default": "https://anipirate.xyz/",
            "note": "AniPirate is a directory of ad-free streaming sites. Always point people to anipirate.xyz first when they ask where to find something.",
        },
    }


def fetch_vyora_info(query: str) -> dict:
    """
    Search vyora.fun (via taizen.moe GraphQL) for where to watch a movie/TV/anime title.
    Returns streaming availability info.
    """
    result = _taizen_search(query)
    if not result.get("success"):
        return result
    media = result["data"]
    info = _format_streaming_info(media, "vyora.fun")
    info["site"] = "vyora.fun"
    info["siteUrl"] = "https://vyora.fun/"
    return {"success": True, "provider": "vyora.fun", "data": info}


def fetch_animexia_info(query: str) -> dict:
    """
    Search animexia.site (via taizen.moe GraphQL) for where to watch an anime title.
    Returns streaming availability info.
    """
    result = _taizen_search(query)
    if not result.get("success"):
        return result
    media = result["data"]
    info = _format_streaming_info(media, "animexia.site")
    info["site"] = "animexia.site"
    info["siteUrl"] = "https://animexia.site/"
    return {"success": True, "provider": "animexia.site", "data": info}


def fetch_anipirate_info_tool(arguments: dict, user_id: str, user_permission_level: int) -> tuple[bool, str, dict]:
    """Tool handler for fetch_anipirate_info."""
    if not isinstance(arguments, dict):
        return False, "Arguments must be a dictionary", {}
    query = arguments.get("query", "").strip()
    if not query:
        return False, "Query parameter 'query' is required", {}
    if user_permission_level < 1:
        return False, "Insufficient permissions", {}
    result = fetch_anipirate_info(query)
    if result.get("success"):
        log_tool_invocation("fetch_anipirate_info", {"query": query}, user_id, True)
        return True, "", {"data": result["data"], "provider": result["provider"]}
    log_tool_invocation("fetch_anipirate_info", {"query": query}, user_id, False, result.get("error", "Failed"))
    return False, result.get("error", "Failed"), {}


def fetch_vyora_info_tool(arguments: dict, user_id: str, user_permission_level: int) -> tuple[bool, str, dict]:
    """Tool handler for fetch_vyora_info."""
    if not isinstance(arguments, dict):
        return False, "Arguments must be a dictionary", {}
    query = arguments.get("query", "").strip()
    if not query:
        return False, "Query parameter 'query' is required", {}
    if user_permission_level < 1:
        return False, "Insufficient permissions", {}
    result = fetch_vyora_info(query)
    if result.get("success"):
        log_tool_invocation("fetch_vyora_info", {"query": query}, user_id, True)
        return True, "", {"data": result["data"], "provider": result["provider"]}
    log_tool_invocation("fetch_vyora_info", {"query": query}, user_id, False, result.get("error", "Failed"))
    return False, result.get("error", "Failed"), {}


def fetch_animexia_info_tool(arguments: dict, user_id: str, user_permission_level: int) -> tuple[bool, str, dict]:
    """Tool handler for fetch_animexia_info."""
    if not isinstance(arguments, dict):
        return False, "Arguments must be a dictionary", {}
    query = arguments.get("query", "").strip()
    if not query:
        return False, "Query parameter 'query' is required", {}
    if user_permission_level < 1:
        return False, "Insufficient permissions", {}
    result = fetch_animexia_info(query)
    if result.get("success"):
        log_tool_invocation("fetch_animexia_info", {"query": query}, user_id, True)
        return True, "", {"data": result["data"], "provider": result["provider"]}
    log_tool_invocation("fetch_animexia_info", {"query": query}, user_id, False, result.get("error", "Failed"))
    return False, result.get("error", "Failed"), {}


# Register the web search tool
def _register_search_tools(registry):
    """Register search tools in the tool registry."""
    from asta_tools import ToolSchema, ToolCategory
    
    registry.register(ToolSchema(
        name="web_search",
        category=ToolCategory.SEARCH,
        description="Search the web for current information using Tavily (primary) with Serper fallback",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query", "minLength": 1, "maxLength": 500},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5}
            },
            "required": ["query"]
        },
        required_permissions=1,  # USER level
        validator=lambda args: len(args.get("query", "")) <= 500
    ))
    logger.info("Registered web_search tool with Tavily (primary) + Serper (fallback)")

    # Register image generation tool
    registry.register(ToolSchema(
        name="generate_image",
        category=ToolCategory.SEARCH,
        description="Generate an image using Cloudflare Workers AI (primary) or Pollinations (fallback). Returns a direct image URL.",
        parameters={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Image generation prompt", "minLength": 1, "maxLength": 500}
            },
            "required": ["prompt"]
        },
        required_permissions=1,  # USER level
        validator=lambda args: len(args.get("prompt", "")) <= 500
    ))
    logger.info("Registered generate_image tool (Cloudflare Workers AI primary + Pollinations fallback)")

    # Register voice generation tool
    registry.register(ToolSchema(
        name="generate_voice",
        category=ToolCategory.SEARCH,
        description="Generate a voice message (mp3) using edge-tts. Trigger: 'Asta voice(text to turn Voice)'. Auto-detects language from text script.",
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to speak (max 400 chars)", "minLength": 1, "maxLength": 400},
                "voice": {"type": "string", "description": "Optional specific voice (e.g., en-US-ChristopherNeural, hi-IN-MadhurNeural, bn-BD-PradeepNeural)", "maxLength": 50}
            },
            "required": ["text"]
        },
        required_permissions=1,
        validator=lambda args: len(args.get("text", "")) <= 400
    ))
    logger.info("Registered generate_voice tool (edge-tts, auto language detection)")