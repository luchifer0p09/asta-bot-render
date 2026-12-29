"""
Asta Tool Access Control System - Explicit Allowlist & Validation
All tool invocations must be validated before execution.
No arbitrary code execution, shell commands, or unrestricted operations.
"""
from typing import Dict, Any, List, Optional, Callable
from dataclasses import dataclass, field
from enum import Enum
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


# Permanent prompt enhancement: appended to every image request so action
# scenes read clearly (visible contact, sane anatomy) instead of melting
# into motion blur. Override/disable with IMAGE_PROMPT_SUFFIX env var.
IMAGE_PROMPT_SUFFIX = (
    ", static frozen-moment scene, side view, clear main subject in focus, "
    "correct anatomy and proportions, natural pose, hands and feet clearly visible, "
    "clean composition, balanced lighting, sharp focus, high detail, "
    "no motion blur, no distortion, no extra limbs, no text"
)


def generate_image(prompt: str, timeout: int = 120):
    """Generate an image: Cloudflare Workers AI (when CLOUDFLARE_ACCOUNT_ID
    + CLOUDFLARE_API_TOKEN are set) with free Pollinations as fallback.

    The user's prompt always gets IMAGE_PROMPT_SUFFIX appended (permanent
    quality/action enhancement). Returns (image_bytes, filename, provider)
    on success, (None, None, provider) on failure, where provider is
    "cloudflare" or "pollinations (cloudflare: <reason>)" — the reason
    (HTTP status / exception type / not configured) labels fallback images
    so the failure cause is visible in Discord. Cloudflare model via
    CLOUDFLARE_IMAGE_MODEL env (default "@cf/black-forest-labs/flux-2-klein-4b");
    Pollinations model via IMAGE_MODEL env (default "flux", alternating
    with "turbo" on retries). Slower is fine: retries wait out rate limits.
    """
    import base64
    import random
    import urllib.parse

    import requests

    prompt = (prompt or "").strip()[:300]
    if len(prompt) < 3:
        return None, None, "invalid prompt"
    _suffix = os.getenv("IMAGE_PROMPT_SUFFIX", IMAGE_PROMPT_SUFFIX)
    if _suffix:
        prompt = prompt.rstrip(",. ") + _suffix

    # Cloudflare Workers AI first when configured. Any failure (bad token,
    # no Workers AI permission, daily free quota exhausted) falls through
    # to Pollinations below. Never log the token. The account ID is a
    # public identifier (in every API URL), so it is the code default —
    # the blueprint value never reached the manually-created live service,
    # which left only the token as this service's required env var.
    _cf_tok = os.getenv("CLOUDFLARE_API_TOKEN")
    _cf_acct = os.getenv("CLOUDFLARE_ACCOUNT_ID") or "9be3e0ccef42bac6451f363776b4d73d"
    _cf_reason = "missing CLOUDFLARE_API_TOKEN" if not _cf_tok else "unknown"
    if _cf_acct and _cf_tok:
        _cf_model = os.getenv("CLOUDFLARE_IMAGE_MODEL", "@cf/black-forest-labs/flux-2-klein-4b")
        try:
            # FLUX.2 models (klein-4b, dev) require multipart form-data
            # ("prompt" field); older @cf image models (e.g. flux-1-schnell)
            # take plain JSON.
            if "flux-2" in _cf_model or "klein" in _cf_model:
                _cr = requests.post(
                    f"https://api.cloudflare.com/client/v4/accounts/{_cf_acct}/ai/run/{_cf_model}",
                    headers={"Authorization": f"Bearer {_cf_tok}"},
                    files={"prompt": (None, prompt)},
                    timeout=90,
                )
            else:
                _cr = requests.post(
                    f"https://api.cloudflare.com/client/v4/accounts/{_cf_acct}/ai/run/{_cf_model}",
                    headers={"Authorization": f"Bearer {_cf_tok}", "Content-Type": "application/json"},
                    json={"prompt": prompt, "steps": 4},
                    timeout=90,
                )
            if _cr.status_code == 200:
                _cd = _cr.json()
                _img = ((_cd.get("result") or {}).get("image") if _cd.get("success") else None)
                if _img:
                    _raw = base64.b64decode(_img)
                    if len(_raw) > 1000:
                        _ext = "png" if _raw[:8] == b"\x89PNG\r\n\x1a\n" else "jpg"
                        return _raw, f"asta-image.{_ext}", "cloudflare"
                _cf_reason = "no image data"
                logger.warning(f"cloudflare image: 200 but no image data (success={_cd.get('success')})")
            else:
                _cf_reason = f"HTTP {_cr.status_code}"
                logger.warning(f"cloudflare image attempt: status={_cr.status_code} model={_cf_model}")
        except Exception as _e:
            _cf_reason = type(_e).__name__
            logger.warning(f"cloudflare image failed: {type(_e).__name__} model={_cf_model}")

    url = "https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt)
    params = {
        "width": 1024,
        "height": 1024,
        "nologo": "true",
        "seed": random.randint(0, 999999),
    }
    # Alternate primary model with "turbo": when flux is busy (5xx), turbo
    # is often still available. 402/429 waits out the free-tier limit
    # (1 image per ~45s per network); 5xx gets a growing backoff.
    _models = [os.getenv("IMAGE_MODEL", "flux"), "turbo"]
    for _attempt in range(4):
        params["model"] = _models[_attempt % len(_models)]
        try:
            r = requests.get(url, params=params, headers={"User-Agent": "AstaBot/1.0"}, timeout=timeout)
            ctype = r.headers.get("content-type") or ""
            if r.status_code == 200 and ctype.startswith("image/") and len(r.content) > 1000:
                ext = "png" if "png" in ctype else "jpg"
                return r.content, f"asta-image.{ext}", f"pollinations (cloudflare: {_cf_reason})"
            logger.warning(f"generate_image attempt {_attempt} model={params['model']}: status={r.status_code} ctype={ctype}")
            if r.status_code in (402, 429):
                _wait = 45
                _m = re.search(r"[Rr]etry after (\d+)", r.text or "")
                if _m:
                    _wait = int(_m.group(1))
                elif r.headers.get("Retry-After", "").isdigit():
                    _wait = int(r.headers["Retry-After"])
                time.sleep(min(max(_wait + 2, 3), 90))
                continue
            if r.status_code in (500, 502, 503, 504):
                time.sleep(min(8 * (_attempt + 1), 30))
                continue
        except Exception as e:
            logger.warning(f"generate_image attempt {_attempt} failed: {type(e).__name__}: {e}")
        time.sleep(3)
    return None, None, f"failed (cloudflare: {_cf_reason})"


async def generate_voice(text: str, voice: str = None):
    """Generate speech audio (mp3 bytes) via edge-tts free voices.

    Voice: explicit arg > script-based (Hindi/Bangla male voices) >
    ASTA_VOICE env > en-US-EmmaNeural. Returns (bytes, filename) or (None, None).
    """
    import edge_tts

    text = " ".join((text or "").split())[:400]
    if len(text) < 2:
        return None, None

    def _script_candidates(t):
        # Bangla/Hindi script -> native voices first (bn-IN-AnanyaNeural no
        # longer exists in edge-tts; the two male bn voices below do).
        if any("\u0900" <= c <= "\u097f" for c in t):
            return ["hi-IN-MadhurNeural"]
        if any("\u0980" <= c <= "\u09ff" for c in t):
            return ["bn-BD-PradeepNeural", "bn-IN-BashkarNeural"]
        return []

    # Precedence: explicit arg > script voice > ASTA_VOICE env > default.
    # (Render sets ASTA_VOICE to the English voice — it must not shadow
    # the Hindi/Bangla voices for non-English script text.)
    candidates = (
        ([voice] if voice else [])
        + _script_candidates(text)
        + ([os.getenv("ASTA_VOICE")] if os.getenv("ASTA_VOICE") else [])
        + ["en-US-EmmaNeural"]
    )
    candidates = list(dict.fromkeys(candidates))
    for vce in candidates:
        try:
            data = bytearray()
            async for chunk in edge_tts.Communicate(text, vce).stream():
                if chunk["type"] == "audio":
                    data.extend(chunk["data"])
            if len(data) > 1000:
                return bytes(data), "asta-voice.mp3"
            logger.warning(f"generate_voice voice={vce}: only {len(data)} bytes")
        except Exception as e:
            logger.warning(f"generate_voice voice={vce} failed: {type(e).__name__}: {e}")
    return None, None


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