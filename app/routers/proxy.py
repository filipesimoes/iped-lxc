import logging
import time
from typing import List, Optional
from urllib.parse import quote
from fastapi import APIRouter, Body, HTTPException, Request, status, Path, Query
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask
import httpx
from app.config import settings
from app.mcp_proxy import (
    extract_mcp_request_metadata,
    extract_mcp_response_metadata,
    format_mcp_audit_log,
)
from app.redis_state import get_session, refresh_session
from app.schemas import (
    AncestorsV2Response,
    ApiError,
    BookmarkApplyQueryV2Request,
    BookmarkCommentV2Request,
    BookmarkCreateV2Request,
    BookmarkInfoV2,
    BookmarkItemsV2Request,
    BookmarkMutationV2Response,
    BookmarksListV2Response,
    DocsV2Request,
    FacetsV2Request,
    FacetsV2Response,
    ParentDocV2Response,
    SearchV2Request,
    SearchV2Response,
    TextPageV2Response,
)

logger = logging.getLogger(__name__)

router = APIRouter()

EXCLUDED_REQUEST_HEADERS = {"host", "content-length", "x-api-key", "authorization"}
PUBLIC_IPED_GET_PATHS = {"health", "v2/health"}

# Shared long-lived async HTTP client to prevent port/socket exhaustion
# Timeout is set to 10 minutes (600s) to allow long-running forensic operations
http_client = httpx.AsyncClient(timeout=600.0)


def _is_public_iped_request(method: str, path: str) -> bool:
    normalized_method = method.upper()
    if normalized_method == "OPTIONS":
        return True
    return normalized_method == "GET" and path.strip("/") in PUBLIC_IPED_GET_PATHS


async def _forward_request(
    token: str,
    path: str,
    request: Request,
    override_accept: Optional[str] = None
) -> Response:
    """
    Validates token, refreshes session TTL (sliding window), 
    and proxies requests to the target LXC container IPED instance.
    """
    # 1. Validate session token
    session = get_session(token)
    if not session:
        logger.warning(f"Unauthorized proxy attempt with invalid/expired token: {token}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has expired or token is invalid."
        )
        
    # 2. Refresh the TTL on proxy access (sliding window timeout)
    refresh_session(token)
    
    lxc_ip = session.get("lxc_ip")
    if not lxc_ip:
        logger.error(f"Session data corrupted: lxc_ip is missing for token: {token}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Session configuration error: LXC IP is missing."
        )
        
    # 3. Formulate the destination URL
    # Combine internal IP, IPED API port, route path, and query parameters
    query_string = request.url.query
    destination_url = f"http://{lxc_ip}:{settings.IPED_API_PORT}/{path}"
    if query_string:
        destination_url = f"{destination_url}?{query_string}"
        
    logger.info(f"Proxying request: {request.method} /{path} -> {destination_url}")
    
    # 4. Read the incoming request headers and filter out control/auth fields
    # Host header must be omitted to let HTTPX generate the correct one for the target
    # Content-Length is omitted because HTTPX will calculate it based on the parsed body
    # X-API-Key and Authorization from the external client must never leak to the IPED container
    headers = {
        k: v for k, v in request.headers.items() 
        if k.lower() not in EXCLUDED_REQUEST_HEADERS
    }
    if override_accept:
        headers = {k: v for k, v in headers.items() if k.lower() != "accept"}
        headers["Accept"] = override_accept
        
    is_public_request = _is_public_iped_request(request.method, path)
    iped_api_key = session.get("iped_api_key")
    if not is_public_request and iped_api_key:
        headers["Authorization"] = f"Bearer {iped_api_key}"


    
    # 5. Read body content
    body = await request.body()
    
    # 6. Build the proxy request
    proxy_request = http_client.build_request(
        method=request.method,
        url=destination_url,
        headers=headers,
        content=body
    )
    
    # 7. Forward and stream the response
    try:
        proxy_response = await http_client.send(proxy_request, stream=True)
    except httpx.ConnectError as e:
        logger.error(f"LXC IPED container at {lxc_ip} is unreachable: {e}")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Container is unreachable. The IPED API instance may be starting or offline."
        )
    except httpx.TimeoutException as e:
        logger.error(f"Timeout forwarding request to LXC IPED container at {lxc_ip}: {e}")
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Gateway Timeout: Upstream IPED API did not respond in time."
        )
    except Exception as e:
        logger.error(f"Error forwarding request to container: {e}")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Bad Gateway: Failed to forward request. {e}"
        )
        
    # 8. Preserve 401 Unauthorized responses cleanly without exposing credentials in logs
    response_headers = {
        k: v for k, v in proxy_response.headers.items()
        if k.lower() not in ["content-length", "connection"]
    }

    if proxy_response.status_code == status.HTTP_204_NO_CONTENT:
        await proxy_response.aclose()
        return Response(
            status_code=status.HTTP_204_NO_CONTENT,
            headers=response_headers,
        )

    if proxy_response.status_code == status.HTTP_401_UNAUTHORIZED:
        body_bytes = await proxy_response.aread()
        await proxy_response.aclose()
        if not any(k.lower() == "www-authenticate" for k in response_headers):
            response_headers["WWW-Authenticate"] = "Bearer"
        logger.warning(
            "Upstream IPED API returned 401 Unauthorized for %s /%s (VMID: %s).",
            request.method,
            path,
            session.get("vmid"),
        )
        return Response(
            content=body_bytes,
            status_code=proxy_response.status_code,
            headers=response_headers,
            media_type=proxy_response.headers.get("content-type"),
        )

    # 9. Return StreamingResponse
    # Content-Length is filtered out from response because Uvicorn uses chunked transfer
    # encoding for StreamingResponse, and Content-Length presence causes parser issues.
    # Connection is filtered out to let uvicorn negotiate connection lifecycle.
    return StreamingResponse(
        proxy_response.aiter_raw(),
        status_code=proxy_response.status_code,
        headers=response_headers,
        media_type=proxy_response.headers.get("content-type"),
        background=BackgroundTask(proxy_response.aclose),
    )


async def _forward_mcp_request(
    token: str,
    request: Request,
) -> Response:
    """
    Proxies MCP Streamable HTTP requests (/mcp) to the target LXC container's
    native IPED MCP server, preserving HTTP status semantics (200, 202, 405,
    401, 403), MCP headers, and raw JSON-RPC payloads while recording safe
    structured audit logs.
    """
    start_time = time.perf_counter()

    # 1. Validate session token
    session = get_session(token)
    if not session:
        logger.warning("Unauthorized MCP proxy attempt with invalid/expired session token.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has expired or token is invalid."
        )

    # 2. Refresh the TTL on proxy access (sliding window timeout)
    refresh_session(token)

    lxc_ip = session.get("lxc_ip")
    if not lxc_ip:
        logger.error("Session data corrupted: lxc_ip is missing for MCP request (vmid=%s).", session.get("vmid"))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Session configuration error: LXC IP is missing."
        )

    # 3. Formulate destination URL
    query_string = request.url.query
    destination_url = f"http://{lxc_ip}:{settings.IPED_API_PORT}/mcp"
    if query_string:
        destination_url = f"{destination_url}?{query_string}"

    # 4. Forward safe headers (Content-Type, Accept, MCP-Protocol-Version, Mcp-Session-Id, etc.)
    # Strip host, content-length, x-api-key, and external authorization
    headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in EXCLUDED_REQUEST_HEADERS
    }
    iped_api_key = session.get("iped_api_key")
    if request.method.upper() != "OPTIONS" and iped_api_key:
        headers["Authorization"] = f"Bearer {iped_api_key}"

    # 5. Read raw request body verbatim (no Pydantic parsing so malformed JSON reaches IPED for -32700)
    body = await request.body()
    req_meta = extract_mcp_request_metadata(body) if request.method.upper() == "POST" else {}

    # 6. Build and send upstream request
    proxy_request = http_client.build_request(
        method=request.method,
        url=destination_url,
        headers=headers,
        content=body,
    )

    try:
        proxy_response = await http_client.send(proxy_request, stream=True)
    except httpx.ConnectError as e:
        logger.error("LXC IPED container at %s is unreachable for MCP: %s", lxc_ip, e)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Container is unreachable. The IPED API instance may be starting or offline."
        )
    except httpx.TimeoutException as e:
        logger.error("Timeout forwarding MCP request to LXC IPED container at %s: %s", lxc_ip, e)
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Gateway Timeout: Upstream IPED API did not respond in time."
        )
    except Exception as e:
        logger.error("Error forwarding MCP request to container: %s", e)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Bad Gateway: Failed to forward request. {e}"
        )

    # 7. Preserve response headers (Content-Type, MCP-Protocol-Version, Allow, etc.)
    response_headers = {
        k: v for k, v in proxy_response.headers.items()
        if k.lower() not in {"content-length", "connection", "transfer-encoding"}
    }
    if request.method.upper() == "POST":
        # Never cache POST /mcp responses
        response_headers = {
            k: v for k, v in response_headers.items()
            if k.lower() != "cache-control"
        }
        response_headers["Cache-Control"] = "no-store"

    status_code = proxy_response.status_code

    # 8. Handle 202 Accepted (and 204 No Content) with empty body — never attempt JSON parse
    if status_code in (status.HTTP_202_ACCEPTED, status.HTTP_204_NO_CONTENT):
        await proxy_response.aclose()
        latency_ms = (time.perf_counter() - start_time) * 1000.0
        resp_meta = extract_mcp_response_metadata(status_code, b"")
        logger.info(
            format_mcp_audit_log(
                vmid=session.get("vmid"),
                http_method=request.method,
                status_code=status_code,
                latency_ms=latency_ms,
                req_meta=req_meta,
                resp_meta=resp_meta,
            )
        )
        return Response(
            status_code=status_code,
            headers=response_headers,
        )

    body_bytes = await proxy_response.aread()
    await proxy_response.aclose()
    latency_ms = (time.perf_counter() - start_time) * 1000.0

    # 9. Preserve 401 Unauthorized cleanly without leaking credentials
    if status_code == status.HTTP_401_UNAUTHORIZED:
        if not any(k.lower() == "www-authenticate" for k in response_headers):
            response_headers["WWW-Authenticate"] = "Bearer"
        logger.warning(
            "Upstream IPED MCP returned 401 Unauthorized for %s /mcp (vmid=%s, latency_ms=%.1f).",
            request.method,
            session.get("vmid"),
            latency_ms,
        )
        return Response(
            content=body_bytes,
            status_code=status_code,
            headers=response_headers,
            media_type=proxy_response.headers.get("content-type"),
        )

    # 10. Log safe structured audit metadata and return raw response verbatim
    resp_meta = extract_mcp_response_metadata(status_code, body_bytes)
    logger.info(
        format_mcp_audit_log(
            vmid=session.get("vmid"),
            http_method=request.method,
            status_code=status_code,
            latency_ms=latency_ms,
            req_meta=req_meta,
            resp_meta=resp_meta,
        )
    )
    return Response(
        content=body_bytes,
        status_code=status_code,
        headers=response_headers,
        media_type=proxy_response.headers.get("content-type"),
    )


@router.api_route(
    "/{token}/mcp",
    methods=["POST", "GET", "DELETE", "OPTIONS"],
    summary="IPED Native MCP Server (Streamable HTTP)",
    responses={
        200: {"description": "JSON-RPC 2.0 response (including protocol errors and tool isError results)"},
        202: {"description": "Accepted (empty body for JSON-RPC notifications or notification-only batches)"},
        401: {"description": "Unauthorized"},
        403: {"description": "Forbidden"},
        405: {"description": "Method Not Allowed (Allow: POST for stateless MCP server)"},
    },
)
async def proxy_mcp(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
):
    """
    Transparent MCP Streamable HTTP endpoint forwarding JSON-RPC 2.0 requests
    directly to IPED's native stateless `/mcp` server.
    """
    return await _forward_mcp_request(token, request)


@router.get("/{token}/health", summary="Check IPED API v1 health")
async def get_health(
    request: Request,
    token: str = Path(..., description="The session token for the container instance")
):
    """
    Checks the health status of the IPED API v1 endpoint inside the container.
    """
    return await _forward_request(token, "health", request)


@router.get("/{token}/v2/health", summary="Check IPED API v2 health")
async def get_v2_health(
    request: Request,
    token: str = Path(..., description="The session token for the container instance")
):
    """
    Checks the health status of the IPED API v2 endpoint inside the container.
    """
    return await _forward_request(token, "v2/health", request)


@router.get("/{token}/sources", summary="Retrieve all forensic sources")
async def get_sources(
    request: Request,
    token: str = Path(..., description="The session token for the container instance")
):
    """
    Lists the forensic image sources loaded in the IPED instance.
    """
    return await _forward_request(token, "sources", request)


@router.get("/{token}/sources/{sourceID}/docs/{doc_id}", summary="Get properties of a specific document")
async def get_document(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: str = Path(..., description="The ID of the forensic source"),
    doc_id: str = Path(..., description="The document unique identifier"),
    field: str = Query(None, description="Optional specific field to retrieve from the document")
):
    """
    Retrieves metadata/properties for a single document, or optionally a specific field value.
    """
    return await _forward_request(token, f"sources/{sourceID}/docs/{doc_id}", request)


@router.get("/{token}/sources/{sourceID}/docs/{doc_id}/content", summary="Stream raw document content")
async def get_document_content(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: str = Path(..., description="The ID of the forensic source"),
    doc_id: str = Path(..., description="The document unique identifier")
):
    """
    Downloads or streams the binary content of the specified document.
    """
    return await _forward_request(token, f"sources/{sourceID}/docs/{doc_id}/content", request, override_accept="*/*")


@router.get("/{token}/sources/{sourceID}/docs/{doc_id}/text", summary="Stream extracted text content")
async def get_document_text(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: str = Path(..., description="The ID of the forensic source"),
    doc_id: str = Path(..., description="The document unique identifier")
):
    """
    Downloads or streams the text content extracted from the document.
    """
    return await _forward_request(token, f"sources/{sourceID}/docs/{doc_id}/text", request, override_accept="*/*")


@router.get("/{token}/sources/{sourceID}/docs/{doc_id}/thumb", summary="Stream document thumbnail")
async def get_document_thumb(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: str = Path(..., description="The ID of the forensic source"),
    doc_id: str = Path(..., description="The document unique identifier")
):
    """
    Downloads or streams the JPEG thumbnail of the specified document.
    """
    return await _forward_request(token, f"sources/{sourceID}/docs/{doc_id}/thumb", request, override_accept="*/*")


@router.get("/{token}/search", summary="Search documents (v1)")
async def search(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    q: Optional[str] = Query(None, description="Search query string"),
    sourceID: Optional[str] = Query(None, description="Filter by source ID"),
    sort: Optional[str] = Query(None, description="Sort parameter (comma-separated fields, prefix with '-' for descending)")
):
    """
    Executes a v1 search query against index documents, with optional source filtering and sorting.
    """
    return await _forward_request(token, "search", request)


# --- IPED Web API v2 Endpoints ---

@router.post("/{token}/v2/search", summary="Paginated top-K search (v2)")
async def search_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    payload: Optional[SearchV2Request] = Body(default=None, description="Search parameters")
):
    """
    Top-K search across loaded cases with structured filters, sorting, cursor pagination, and selective field projection.
    """
    return await _forward_request(token, "v2/search", request)


@router.post("/{token}/v2/docs", summary="Multi-case batch document retrieval (v2)")
async def get_docs_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    payload: DocsV2Request = Body(..., description="Batch document references and fields to project")
):
    """
    Multi-case batch document retrieval with DocValues-first selective field projection.
    """
    return await _forward_request(token, "v2/docs", request)


@router.get("/{token}/v2/schema/fields", summary="Discover consolidated field schema (v2)")
async def get_schema_fields_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: Optional[str] = Query(None, description="Optional sourceID to restrict schema inspection to a single case")
):
    """
    Discovers the consolidated field schema across loaded cases or a single source.
    """
    return await _forward_request(token, "v2/schema/fields", request)


@router.get("/{token}/v2/categories/tree", summary="Get hierarchical category tree (v2)")
async def get_categories_tree_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: Optional[str] = Query(None, description="Optional sourceID to return category tree for a single case")
):
    """
    Returns the hierarchical category tree with precomputed item counts.
    """
    return await _forward_request(token, "v2/categories/tree", request)


@router.get("/{token}/v2/stats", summary="Get aggregated case statistics (v2)")
async def get_stats_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    topCategories: Optional[int] = Query(None, description="Maximum number of top leaf categories to return (default 10)")
):
    """
    Returns aggregated statistics and metadata for all loaded cases.
    """
    return await _forward_request(token, "v2/stats", request)


# --- IPED Web API v2 (Phase 2) Endpoints ---

@router.post(
    "/{token}/v2/facets",
    summary="Compute DocValues facets (v2)",
    responses={
        200: {"model": FacetsV2Response, "description": "Computed facet counts and range buckets"},
        400: {"model": ApiError, "description": "Invalid query, filter, facet field, scale, or range"},
        404: {"model": ApiError, "description": "One or more requested sourceIDs were not found"},
    },
)
async def compute_facets_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    payload: FacetsV2Request = Body(..., description="Facet query and field specifications")
):
    """
    Computes DocValues facet counts and numeric/date ranges for a query without loading stored fields.
    Allowed in --read-only mode.
    """
    return await _forward_request(token, "v2/facets", request)


@router.get(
    "/{token}/v2/sources/{sourceID}/docs/{doc_id}/children",
    summary="List direct children of a document (v2)",
    responses={
        200: {"model": SearchV2Response, "description": "Paginated list of direct child documents"},
        400: {"model": ApiError, "description": "Invalid limit, sort, or cursor"},
        404: {"model": ApiError, "description": "Source or document not found"},
    },
)
async def get_document_children_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: str = Path(..., description="The ID of the forensic source"),
    doc_id: int = Path(..., description="The document unique identifier"),
    limit: Optional[int] = Query(None, description="Maximum number of hits per page"),
    cursor: Optional[str] = Query(None, description="Opaque pagination cursor"),
    sort: Optional[List[str]] = Query(None, description="Sort specification (comma-separated or repeated)"),
    fields: Optional[List[str]] = Query(None, description="Fields to return per hit (comma-separated or repeated)"),
    includeBookmarks: Optional[bool] = Query(None, description="Include bookmarks and selected status per hit"),
):
    """
    Lists direct children (PARENTID:<id>) of a document within the same source.
    """
    encoded_source = quote(sourceID, safe="")
    return await _forward_request(token, f"v2/sources/{encoded_source}/docs/{doc_id}/children", request)


@router.get(
    "/{token}/v2/sources/{sourceID}/docs/{doc_id}/parent",
    summary="Get immediate parent of a document (v2)",
    responses={
        200: {"model": ParentDocV2Response, "description": "Immediate parent document (or null if root)"},
        404: {"model": ApiError, "description": "Source or document not found"},
    },
)
async def get_document_parent_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: str = Path(..., description="The ID of the forensic source"),
    doc_id: int = Path(..., description="The document unique identifier"),
    fields: Optional[List[str]] = Query(None, description="Fields to return for parent hit"),
    includeBookmarks: Optional[bool] = Query(None, description="Include bookmarks and selected status"),
):
    """
    Returns the immediate parent of a document via PARENTID DocValues.
    """
    encoded_source = quote(sourceID, safe="")
    return await _forward_request(token, f"v2/sources/{encoded_source}/docs/{doc_id}/parent", request)


@router.get(
    "/{token}/v2/sources/{sourceID}/docs/{doc_id}/ancestors",
    summary="Get ancestor chain of a document (v2)",
    responses={
        200: {"model": AncestorsV2Response, "description": "Bottom-up ancestor chain [parent, ..., root]"},
        404: {"model": ApiError, "description": "Source or document not found"},
    },
)
async def get_document_ancestors_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: str = Path(..., description="The ID of the forensic source"),
    doc_id: int = Path(..., description="The document unique identifier"),
    fields: Optional[List[str]] = Query(None, description="Fields to return per ancestor hit"),
    includeBookmarks: Optional[bool] = Query(None, description="Include bookmarks and selected status"),
):
    """
    Returns the bottom-up ancestor chain of a document: [immediateParent, ..., root].
    """
    encoded_source = quote(sourceID, safe="")
    return await _forward_request(token, f"v2/sources/{encoded_source}/docs/{doc_id}/ancestors", request)


@router.get(
    "/{token}/v2/sources/{sourceID}/docs/{doc_id}/duplicates",
    summary="List duplicate items sharing the same hash (v2)",
    responses={
        200: {"model": SearchV2Response, "description": "Paginated list of duplicate documents"},
        400: {"model": ApiError, "description": "Invalid limit, sort, or cursor"},
        404: {"model": ApiError, "description": "Source or document not found"},
    },
)
async def get_document_duplicates_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: str = Path(..., description="The ID of the forensic source"),
    doc_id: int = Path(..., description="The document unique identifier"),
    sources: Optional[List[str]] = Query(None, description="Optional sourceIDs to restrict search (cross-case by default)"),
    limit: Optional[int] = Query(None, description="Maximum number of hits per page"),
    cursor: Optional[str] = Query(None, description="Opaque pagination cursor"),
    sort: Optional[List[str]] = Query(None, description="Sort specification (comma-separated or repeated)"),
    fields: Optional[List[str]] = Query(None, description="Fields to return per hit"),
    includeBookmarks: Optional[bool] = Query(None, description="Include bookmarks and selected status"),
):
    """
    Lists items sharing the same hash across loaded sources (excluding the origin document).
    """
    encoded_source = quote(sourceID, safe="")
    return await _forward_request(token, f"v2/sources/{encoded_source}/docs/{doc_id}/duplicates", request)


@router.get(
    "/{token}/v2/sources/{sourceID}/docs/{doc_id}/references",
    summary="List items referenced by a document (v2)",
    responses={
        200: {"model": SearchV2Response, "description": "Paginated list of referenced documents"},
        400: {"model": ApiError, "description": "Invalid limit, sort, or cursor"},
        404: {"model": ApiError, "description": "Source or document not found"},
    },
)
async def get_document_references_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: str = Path(..., description="The ID of the forensic source"),
    doc_id: int = Path(..., description="The document unique identifier"),
    sources: Optional[List[str]] = Query(None, description="Optional sourceIDs to restrict search (cross-case by default)"),
    limit: Optional[int] = Query(None, description="Maximum number of hits per page"),
    cursor: Optional[str] = Query(None, description="Opaque pagination cursor"),
    sort: Optional[List[str]] = Query(None, description="Sort specification (comma-separated or repeated)"),
    fields: Optional[List[str]] = Query(None, description="Fields to return per hit"),
    includeBookmarks: Optional[bool] = Query(None, description="Include bookmarks and selected status"),
):
    """
    Lists items referenced by this document (linkedItems, sharedHashes, ufed:jumpTargets, ufed:file_id).
    """
    encoded_source = quote(sourceID, safe="")
    return await _forward_request(token, f"v2/sources/{encoded_source}/docs/{doc_id}/references", request)


@router.get(
    "/{token}/v2/sources/{sourceID}/docs/{doc_id}/referenced-by",
    summary="List items that reference this document (v2)",
    responses={
        200: {"model": SearchV2Response, "description": "Paginated list of referencing documents"},
        400: {"model": ApiError, "description": "Invalid limit, sort, or cursor"},
        404: {"model": ApiError, "description": "Source or document not found"},
    },
)
async def get_document_referenced_by_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: str = Path(..., description="The ID of the forensic source"),
    doc_id: int = Path(..., description="The document unique identifier"),
    sources: Optional[List[str]] = Query(None, description="Optional sourceIDs to restrict search (cross-case by default)"),
    limit: Optional[int] = Query(None, description="Maximum number of hits per page"),
    cursor: Optional[str] = Query(None, description="Opaque pagination cursor"),
    sort: Optional[List[str]] = Query(None, description="Sort specification (comma-separated or repeated)"),
    fields: Optional[List[str]] = Query(None, description="Fields to return per hit"),
    includeBookmarks: Optional[bool] = Query(None, description="Include bookmarks and selected status"),
):
    """
    Lists items that reference this document across loaded sources.
    """
    encoded_source = quote(sourceID, safe="")
    return await _forward_request(token, f"v2/sources/{encoded_source}/docs/{doc_id}/referenced-by", request)


@router.get(
    "/{token}/v2/sources/{sourceID}/docs/{doc_id}/text",
    summary="Read paginated extracted text (v2)",
    responses={
        200: {
            "model": TextPageV2Response,
            "description": "Paginated extracted text (JSON by default, or text/plain when Accept: text/plain is sent)",
            "content": {
                "application/json": {},
                "text/plain": {},
            },
        },
        400: {"model": ApiError, "description": "Invalid offset or length"},
        404: {"model": ApiError, "description": "Source or document not found"},
        504: {"model": ApiError, "description": "Document text extraction timed out"},
    },
)
async def get_document_text_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: str = Path(..., description="The ID of the forensic source"),
    doc_id: int = Path(..., description="The document unique identifier"),
    offset: Optional[int] = Query(None, description="Character offset to start reading from (default 0)"),
    length: Optional[int] = Query(None, description="Number of characters to read (default 32768, max 1048576)"),
):
    """
    Reads paginated extracted text backed by IPED's disk LRU cache.
    Preserves the client's Accept header to support application/json and text/plain negotiation.
    """
    encoded_source = quote(sourceID, safe="")
    return await _forward_request(token, f"v2/sources/{encoded_source}/docs/{doc_id}/text", request)


@router.get(
    "/{token}/v2/sources/{sourceID}/docs/{doc_id}/preview",
    summary="Stream pre-generated document preview with anti-XSS headers (v2)",
    responses={
        200: {"description": "Pre-generated preview binary/HTML with anti-XSS CSP headers"},
        404: {"model": ApiError, "description": "Source, document, or preview not found"},
    },
)
async def get_document_preview_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    sourceID: str = Path(..., description="The ID of the forensic source"),
    doc_id: int = Path(..., description="The document unique identifier"),
):
    """
    Streams the pre-generated preview from iped/view or H2 PreviewRepository,
    preserving IPED's anti-XSS security headers (CSP, X-Content-Type-Options, X-Frame-Options, Referrer-Policy).
    """
    encoded_source = quote(sourceID, safe="")
    return await _forward_request(
        token,
        f"v2/sources/{encoded_source}/docs/{doc_id}/preview",
        request,
        override_accept="*/*",
    )


@router.get(
    "/{token}/v2/bookmarks",
    summary="List all bookmarks with counts and metadata (v2)",
    responses={
        200: {"model": BookmarksListV2Response, "description": "All bookmarks with global and per-source counts"},
    },
)
async def list_bookmarks_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
):
    """
    Lists all bookmarks with global and per-source item counts, comments, report flags, and colors.
    """
    return await _forward_request(token, "v2/bookmarks", request)


@router.post(
    "/{token}/v2/bookmarks/{name}",
    summary="Create a bookmark (v2)",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {"model": BookmarkInfoV2, "description": "Created bookmark details"},
        400: {"model": ApiError, "description": "Invalid bookmark name"},
        403: {"model": ApiError, "description": "Server is in read-only mode"},
        404: {"model": ApiError, "description": "One or more requested sources were not found"},
    },
)
async def create_bookmark_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    name: str = Path(..., description="Bookmark name"),
    payload: Optional[BookmarkCreateV2Request] = Body(default=None, description="Optional creation metadata"),
):
    """
    Creates a bookmark across all loaded sources or specified sources. Blocked with 403 in --read-only mode.
    """
    encoded_name = quote(name, safe="")
    return await _forward_request(token, f"v2/bookmarks/{encoded_name}", request)


@router.delete(
    "/{token}/v2/bookmarks/{name}",
    summary="Delete a bookmark (v2)",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        204: {"description": "Bookmark deleted"},
        403: {"model": ApiError, "description": "Server is in read-only mode"},
        404: {"model": ApiError, "description": "Bookmark not found"},
    },
)
async def delete_bookmark_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    name: str = Path(..., description="Bookmark name"),
):
    """
    Deletes a bookmark from all loaded sources. Blocked with 403 in --read-only mode.
    """
    encoded_name = quote(name, safe="")
    return await _forward_request(token, f"v2/bookmarks/{encoded_name}", request)


@router.put(
    "/{token}/v2/bookmarks/{name}/comment",
    summary="Update bookmark comment (v2)",
    responses={
        200: {"model": BookmarkInfoV2, "description": "Updated bookmark details"},
        400: {"model": ApiError, "description": "Invalid request body"},
        403: {"model": ApiError, "description": "Server is in read-only mode"},
        404: {"model": ApiError, "description": "Bookmark not found"},
    },
)
async def update_bookmark_comment_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    name: str = Path(..., description="Bookmark name"),
    payload: BookmarkCommentV2Request = Body(..., description="Updated comment payload"),
):
    """
    Updates the comment for an existing bookmark. Blocked with 403 in --read-only mode.
    """
    encoded_name = quote(name, safe="")
    return await _forward_request(token, f"v2/bookmarks/{encoded_name}/comment", request)


@router.put(
    "/{token}/v2/bookmarks/{name}/items",
    summary="Add or remove document batch from a bookmark (v2)",
    responses={
        200: {"model": BookmarkMutationV2Response, "description": "Bookmark batch mutation result"},
        400: {"model": ApiError, "description": "Invalid action or document list"},
        403: {"model": ApiError, "description": "Server is in read-only mode"},
        404: {"model": ApiError, "description": "One or more referenced sources were not found"},
    },
)
async def mutate_bookmark_items_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    name: str = Path(..., description="Bookmark name"),
    payload: BookmarkItemsV2Request = Body(..., description="Batch item mutation payload"),
):
    """
    Adds or removes an explicit batch of document references from a bookmark with a single state save.
    Blocked with 403 in --read-only mode.
    """
    encoded_name = quote(name, safe="")
    return await _forward_request(token, f"v2/bookmarks/{encoded_name}/items", request)


@router.post(
    "/{token}/v2/bookmarks/{name}/apply-query",
    summary="Bulk add or remove a bookmark by query (v2)",
    responses={
        200: {"model": BookmarkMutationV2Response, "description": "Bulk query mutation result"},
        400: {"model": ApiError, "description": "Invalid query, filter, or action"},
        403: {"model": ApiError, "description": "Server is in read-only mode"},
        404: {"model": ApiError, "description": "One or more requested sources were not found"},
    },
)
async def apply_bookmark_query_v2(
    request: Request,
    token: str = Path(..., description="The session token for the container instance"),
    name: str = Path(..., description="Bookmark name"),
    payload: BookmarkApplyQueryV2Request = Body(..., description="Query, filters, sources, and action payload"),
):
    """
    Bulk adds or removes a bookmark for all items matching a query on the server with a single state save.
    Blocked with 403 in --read-only mode.
    """
    encoded_name = quote(name, safe="")
    return await _forward_request(token, f"v2/bookmarks/{encoded_name}/apply-query", request)
