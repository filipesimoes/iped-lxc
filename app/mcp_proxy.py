import json
from typing import Any, Dict, List, Optional


def _collect_request_item_metadata(
    item: Any,
    methods: List[str],
    tools: List[str],
    resources: List[str],
    prompts: List[str],
) -> None:
    if not isinstance(item, dict):
        return
    method = item.get("method")
    if isinstance(method, str) and method:
        methods.append(method)
        params = item.get("params")
        if isinstance(params, dict):
            if method == "tools/call":
                tool_name = params.get("name")
                if isinstance(tool_name, str) and tool_name:
                    tools.append(tool_name)
            elif method == "resources/read":
                uri = params.get("uri")
                if isinstance(uri, str) and uri:
                    resources.append(uri)
            elif method == "prompts/get":
                prompt_name = params.get("name")
                if isinstance(prompt_name, str) and prompt_name:
                    prompts.append(prompt_name)


def extract_mcp_request_metadata(raw_body: bytes) -> Dict[str, Any]:
    """
    Safely extracts non-sensitive JSON-RPC metadata from an MCP request body
    for audit logging. Never extracts arguments, tokens, or evidence text.
    """
    if not raw_body or not raw_body.strip():
        return {}

    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"malformed": True}

    methods: List[str] = []
    tools: List[str] = []
    resources: List[str] = []
    prompts: List[str] = []
    batch_size: Optional[int] = None

    if isinstance(parsed, list):
        batch_size = len(parsed)
        for item in parsed:
            _collect_request_item_metadata(item, methods, tools, resources, prompts)
    elif isinstance(parsed, dict):
        _collect_request_item_metadata(parsed, methods, tools, resources, prompts)

    meta: Dict[str, Any] = {}
    if batch_size is not None:
        meta["batch_size"] = batch_size
    if methods:
        meta["methods"] = methods
    if tools:
        meta["tools"] = tools
    if resources:
        meta["resources"] = resources
    if prompts:
        meta["prompts"] = prompts
    return meta


def _collect_response_item_metadata(
    item: Any,
    error_codes: List[Any],
) -> bool:
    if not isinstance(item, dict):
        return False
    err = item.get("error")
    if isinstance(err, dict) and "code" in err:
        error_codes.append(err["code"])
    result = item.get("result")
    if isinstance(result, dict) and result.get("isError") is True:
        return True
    return False


def extract_mcp_response_metadata(status_code: int, body_bytes: bytes) -> Dict[str, Any]:
    """
    Safely inspects an MCP HTTP response for JSON-RPC protocol errors (error.code)
    or tool errors (result.isError). Never reads or logs result.content[].text.
    """
    if status_code == 202 or not body_bytes or not body_bytes.strip():
        return {
            "error": status_code >= 400,
            "error_codes": [],
            "tool_error": False,
        }

    try:
        parsed = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {
            "error": status_code >= 400,
            "error_codes": [],
            "tool_error": False,
        }

    error_codes: List[Any] = []
    tool_error = False

    if isinstance(parsed, list):
        for item in parsed:
            if _collect_response_item_metadata(item, error_codes):
                tool_error = True
    elif isinstance(parsed, dict):
        tool_error = _collect_response_item_metadata(parsed, error_codes)

    return {
        "error": (status_code >= 400) or bool(error_codes) or tool_error,
        "error_codes": error_codes,
        "tool_error": tool_error,
    }


def format_mcp_audit_log(
    *,
    vmid: Any,
    http_method: str,
    status_code: int,
    latency_ms: float,
    req_meta: Dict[str, Any],
    resp_meta: Dict[str, Any],
) -> str:
    """
    Formats a structured key=value audit log line with safe MCP metadata only.
    """
    parts = [
        f"vmid={vmid}",
        f"http={http_method.upper()}",
        f"status={status_code}",
        f"latency_ms={latency_ms:.1f}",
    ]

    if req_meta.get("malformed"):
        parts.append("malformed=true")
    if "batch_size" in req_meta:
        parts.append(f"batch_size={req_meta['batch_size']}")
    if req_meta.get("methods"):
        parts.append(f"method={','.join(req_meta['methods'])}")
    if req_meta.get("tools"):
        parts.append(f"tool={','.join(req_meta['tools'])}")
    if req_meta.get("resources"):
        parts.append(f"resource={','.join(req_meta['resources'])}")
    if req_meta.get("prompts"):
        parts.append(f"prompt={','.join(req_meta['prompts'])}")

    parts.append(f"error={str(bool(resp_meta.get('error', False))).lower()}")
    if resp_meta.get("error_codes"):
        codes_str = ",".join(str(c) for c in resp_meta["error_codes"])
        parts.append(f"error_codes={codes_str}")
    if resp_meta.get("tool_error"):
        parts.append("tool_error=true")

    return "MCP proxy " + " ".join(parts)
