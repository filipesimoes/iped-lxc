import logging
from typing import Optional
from fastapi import APIRouter, Body, HTTPException, Request, status, Path, Query
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask
import httpx
from app.config import settings
from app.redis_state import get_session, refresh_session
from app.schemas import DocsV2Request, SearchV2Request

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
