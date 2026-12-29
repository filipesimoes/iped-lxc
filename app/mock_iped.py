import base64
import copy
import io
import math
import time
from typing import Any, Dict, List, Optional
from fastapi import Body, FastAPI, Header, Path, Query, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from app.schemas import (
    BookmarkApplyQueryV2Request,
    BookmarkCommentV2Request,
    BookmarkCreateV2Request,
    BookmarkItemsV2Request,
    DocsV2Request,
    FacetsV2Request,
    SearchFilter,
    SearchV2Request,
)

START_TIME = time.time()
MOCK_VERSION = "4.4.0-forked-1.5.0"
MOCK_READ_ONLY = False
DEFAULT_V2_FIELDS = ["name", "path", "type", "category", "size", "modified", "hash"]
MAX_FACET_LIMIT = 10000
MAX_TEXT_PAGE_LENGTH = 1048576
MOCK_PREVIEW_CSP = (
    "sandbox allow-scripts; default-src 'none'; script-src 'none'; "
    "img-src 'self' data: blob:; media-src 'self' data: blob:; "
    "style-src 'self' 'unsafe-inline'; font-src 'self' data:; "
    "connect-src 'none'; form-action 'none'; frame-ancestors 'self'"
)

MOCK_SOURCES = [
    {
        "id": "src-001",
        "name": "Forensic_Image_A.E01",
        "path": "/data/cases/case-a",
        "size": 1548293021,
        "type": "EWF",
        "totalItems": 2,
        "evidenceUUIDs": ["11111111-1111-1111-1111-111111111111"],
        "analyzerVersion": 1,
        "hasNeo4j": False,
        "hasOcrDb": True,
        "report": False,
    },
    {
        "id": "src-002",
        "name": "Disk_Image_B.raw",
        "path": "/data/cases/case-b",
        "size": 4294967296,
        "type": "RAW",
        "totalItems": 1,
        "evidenceUUIDs": ["22222222-2222-2222-2222-222222222222"],
        "analyzerVersion": 1,
        "hasNeo4j": False,
        "hasOcrDb": False,
        "report": False,
    },
]

MOCK_SOURCE_IDS = {s["id"] for s in MOCK_SOURCES}

INITIAL_MOCK_DOCS: List[Dict[str, Any]] = [
    {
        "source": "src-001",
        "id": 1001,
        "parentId": None,
        "references": [{"source": "src-002", "id": 2001}],
        "text": (
            "Forensic evidence document 1001 extracted text.\n"
            "Line 2: Transaction summary referencing spreadsheet_2001.xlsx.\n"
            "Line 3: End of extracted mock document payload for pagination testing."
        ),
        "preview": "<html><body><h1>Preview Doc 1001</h1><p>Safe sandboxed preview.</p></body></html>",
        "fields": {
            "name": "evidence_document_1001.pdf",
            "path": "/data/extracted/src-001/evidence_document_1001.pdf",
            "type": "application/pdf",
            "category": ["Documents", "PDF Documents"],
            "size": 245102,
            "modified": "2025-01-15T10:30:00Z",
            "hash": "8b1a8c88bf2a5e8e97f0a8d6e3c0b11a",
        },
        "bookmarks": ["important"],
        "selected": True,
    },
    {
        "source": "src-001",
        "id": 1002,
        "parentId": 1001,
        "references": [],
        "text": "Embedded photo_1002.jpg OCR text content.",
        "preview": "<html><body><p>Preview Doc 1002</p></body></html>",
        "fields": {
            "name": "photo_1002.jpg",
            "path": "/data/extracted/src-001/photo_1002.jpg",
            "type": "image/jpeg",
            "category": ["Images", "JPEG Images"],
            "size": 1048576,
            "modified": "2025-01-16T12:00:00Z",
            "hash": "d41d8cd98f00b204e9800998ecf8427e",
        },
        "bookmarks": [],
        "selected": False,
    },
    {
        "source": "src-002",
        "id": 2001,
        "parentId": None,
        "references": [],
        "text": "Spreadsheet 2001 quarterly ledger values.",
        "preview": None,
        "fields": {
            "name": "spreadsheet_2001.xlsx",
            "path": "/data/extracted/src-002/spreadsheet_2001.xlsx",
            "type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "category": ["Documents", "Spreadsheets"],
            "size": 52428,
            "modified": "2025-02-01T08:45:00Z",
            "hash": "098f6bcd4621d373cade4e832627b4f6",
        },
        "bookmarks": ["financial"],
        "selected": False,
    },
]

INITIAL_MOCK_BOOKMARKS: Dict[str, Dict[str, Any]] = {
    "important": {
        "comment": "Key forensic evidence",
        "inReport": True,
        "color": "#ff0000",
    },
    "financial": {
        "comment": "Financial records",
        "inReport": False,
        "color": "#00aa00",
    },
}

MOCK_DOCS: List[Dict[str, Any]] = copy.deepcopy(INITIAL_MOCK_DOCS)
MOCK_BOOKMARKS: Dict[str, Dict[str, Any]] = copy.deepcopy(INITIAL_MOCK_BOOKMARKS)


def reset_mock_state(read_only: bool = False) -> None:
    global MOCK_READ_ONLY
    MOCK_READ_ONLY = read_only
    MOCK_DOCS.clear()
    MOCK_DOCS.extend(copy.deepcopy(INITIAL_MOCK_DOCS))
    MOCK_BOOKMARKS.clear()
    MOCK_BOOKMARKS.update(copy.deepcopy(INITIAL_MOCK_BOOKMARKS))

app = FastAPI(
    title="Mock IPED API",
    description="Simulates the IPED Engine REST API (v1 and v2) endpoints for testing proxy and health checks.",
    version=MOCK_VERSION
)


def _api_error(status_code: int, error: str, message: str, path: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": error,
            "message": message,
            "status": status_code,
            "path": path,
        },
    )


def _project_hit(
    doc: Dict[str, Any],
    fields: Optional[List[str]],
    include_bookmarks: bool,
    include_score: bool = False,
) -> Dict[str, Any]:
    selected_fields = fields if fields else DEFAULT_V2_FIELDS
    projected = {
        k: doc["fields"][k]
        for k in selected_fields
        if k in doc["fields"]
    }
    hit: Dict[str, Any] = {
        "source": doc["source"],
        "id": doc["id"],
        "fields": projected,
    }
    if include_score:
        hit["score"] = 1.0
    if include_bookmarks:
        hit["bookmarks"] = doc["bookmarks"]
        hit["selected"] = doc["selected"]
    return hit


def _health_payload() -> Dict[str, Any]:
    return {
        "status": "ok",
        "version": MOCK_VERSION,
        "sourcesLoaded": len(MOCK_SOURCES),
        "readOnly": MOCK_READ_ONLY,
        "authEnabled": False,
        "uptimeMs": int((time.time() - START_TIME) * 1000),
    }


def _check_read_only(path: str) -> Optional[JSONResponse]:
    if MOCK_READ_ONLY:
        return _api_error(
            403,
            "Forbidden",
            "Server is running in read-only mode; mutating operations are disabled",
            path,
        )
    return None


def _parse_csv_list(raw_params: Optional[List[str]]) -> Optional[List[str]]:
    if not raw_params:
        return None
    out: List[str] = []
    for param in raw_params:
        if param and param.strip():
            for part in param.split(","):
                trimmed = part.strip()
                if trimmed:
                    out.append(trimmed)
    return out or None


def _get_doc_field_values(doc: Dict[str, Any], field: str) -> List[Any]:
    normalized = "size" if field == "length" else field
    if normalized == "bookmarks":
        return list(doc.get("bookmarks", []))
    if normalized == "selected":
        return [bool(doc.get("selected", False))]
    if normalized not in doc["fields"]:
        return []
    val = doc["fields"][normalized]
    if isinstance(val, list):
        return val
    return [val]


def _matches_filter(doc: Dict[str, Any], flt: SearchFilter) -> bool:
    vals = _get_doc_field_values(doc, flt.field)
    op = flt.op
    if op == "exists":
        want = True if flt.value is None else bool(flt.value)
        return (len(vals) > 0) == want
    if op == "eq":
        return any(v == flt.value for v in vals)
    if op == "in":
        targets = flt.values or []
        return any(v in targets for v in vals)
    if op == "range":
        inc_min = True if flt.includeMin is None else bool(flt.includeMin)
        inc_max = True if flt.includeMax is None else bool(flt.includeMax)
        for v in vals:
            if flt.min is not None:
                if inc_min and v < flt.min:
                    continue
                if not inc_min and v <= flt.min:
                    continue
            if flt.max is not None:
                if inc_max and v > flt.max:
                    continue
                if not inc_max and v >= flt.max:
                    continue
            return True
        return False
    return True


def _filter_docs(
    query: Optional[str],
    sources: Optional[List[str]],
    filters: Optional[List[SearchFilter]],
) -> List[Dict[str, Any]]:
    matched = [
        doc for doc in MOCK_DOCS
        if not sources or doc["source"] in sources
    ]
    if query and query.strip() and query.strip() != "*:*":
        q_lower = query.strip().lower()
        if ":" in q_lower:
            field_name, field_val = q_lower.split(":", 1)
            matched = [
                doc for doc in matched
                if any(field_val in str(v).lower() for v in _get_doc_field_values(doc, field_name))
            ]
        else:
            matched = [
                doc for doc in matched
                if q_lower in doc["fields"]["name"].lower() or q_lower in doc["fields"]["path"].lower()
            ]
    if filters:
        for flt in filters:
            matched = [doc for doc in matched if _matches_filter(doc, flt)]
    return matched


def _paginate_search_response(
    matched: List[Dict[str, Any]],
    limit: Optional[int],
    cursor: Optional[str],
    fields: Optional[List[str]],
    include_bookmarks: bool,
    path: str,
) -> Any:
    offset = 0
    if cursor:
        try:
            decoded = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("ascii")
            if not decoded.startswith("offset:"):
                raise ValueError("invalid prefix")
            offset = int(decoded.split(":", 1)[1])
            if offset < 0:
                raise ValueError("negative offset")
        except Exception:
            return _api_error(400, "Bad Request", "Invalid cursor format", path)

    effective_limit = 50 if limit is None else limit
    if effective_limit <= 0:
        return _api_error(400, "Bad Request", "limit must be positive", path)

    page = matched[offset:offset + effective_limit]
    next_cursor = None
    if offset + effective_limit < len(matched):
        next_cursor = base64.urlsafe_b64encode(f"offset:{offset + effective_limit}".encode("ascii")).decode("ascii")

    return {
        "total": len(matched),
        "totalRelation": "EQUAL_TO",
        "hits": [_project_hit(doc, fields, include_bookmarks=include_bookmarks) for doc in page],
        "nextCursor": next_cursor,
    }


def _find_doc_or_error(sourceID: str, doc_id: int, path: str):
    if sourceID not in MOCK_SOURCE_IDS:
        return None, _api_error(404, "Not Found", f"Unknown sourceID: {sourceID}", path)
    for doc in MOCK_DOCS:
        if doc["source"] == sourceID and doc["id"] == doc_id:
            return doc, None
    return None, _api_error(404, "Not Found", f"Document {doc_id} not found in source '{sourceID}'", path)


def _prefers_plain_text(accept_header: Optional[str]) -> bool:
    if not accept_header or not accept_header.strip():
        return False
    lower = accept_header.lower()
    plain_idx = lower.find("text/plain")
    if plain_idx < 0:
        return False
    json_idx = lower.find("application/json")
    return json_idx < 0 or plain_idx < json_idx


def _bookmark_info(name: str) -> Dict[str, Any]:
    meta = MOCK_BOOKMARKS.get(name, {})
    counts_by_source: Dict[str, int] = {}
    total = 0
    for doc in MOCK_DOCS:
        if name in doc.get("bookmarks", []):
            src = doc["source"]
            counts_by_source[src] = counts_by_source.get(src, 0) + 1
            total += 1
    info: Dict[str, Any] = {
        "name": name,
        "count": total,
        "countsBySource": counts_by_source,
        "inReport": bool(meta.get("inReport", False)),
    }
    if meta.get("comment") is not None:
        info["comment"] = meta["comment"]
    if meta.get("color") is not None:
        info["color"] = meta["color"]
    return info


# --- v1 Endpoints (Compatibility) ---

@app.get("/ping")
async def ping():
    return {"ping": "pong", "engine": "IPED Mock Engine", "status": "idle"}


@app.get("/health")
async def health():
    return _health_payload()


@app.get("/sources")
async def get_sources():
    return [
        {
            "id": s["id"],
            "name": s["name"],
            "size": s["size"],
            "type": s["type"],
        }
        for s in MOCK_SOURCES
    ]


@app.get("/sources/{sourceID}/docs/{doc_id}")
async def get_document(
    sourceID: str = Path(..., description="The ID of the forensic source"),
    doc_id: str = Path(..., description="The document unique identifier"),
    field: Optional[str] = Query(None, description="Optional specific field to retrieve")
):
    try:
        numeric_id = int(doc_id)
    except ValueError:
        numeric_id = 9999

    if field:
        return {
            "id": numeric_id,
            "sourceID": sourceID,
            "field_name": field,
            "field_value": f"Mock value for {field}"
        }

    return {
        "source": sourceID,
        "id": numeric_id,
        "luceneId": numeric_id * 10,
        "properties": {
            "name": [f"evidence_document_{doc_id[:8]}.pdf"],
            "size": ["245102"],
            "contentType": ["application/pdf"],
            "path": [f"/data/extracted/{sourceID}/{doc_id[:8]}"],
            "hash": ["8b1a8c88bf2a5e8e97f0a8d6e3c0b11a"]
        },
        "bookmarks": [],
        "selected": False
    }


@app.get("/sources/{sourceID}/docs/{doc_id}/content")
async def get_document_content(
    sourceID: str = Path(...),
    doc_id: str = Path(...)
):
    dummy_content = b"%PDF-1.4 ... Mock Binary Content for Doc " + doc_id.encode()
    return StreamingResponse(
        io.BytesIO(dummy_content),
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=doc_{doc_id[:8]}.pdf"}
    )


@app.get("/sources/{sourceID}/docs/{doc_id}/text")
async def get_document_text(
    sourceID: str = Path(...),
    doc_id: str = Path(...)
):
    dummy_text = (
        f"This is the mock extracted text content for document {doc_id} from source {sourceID}.\n"
        f"IPED OCR was simulated and successfully processed this file."
    )
    return StreamingResponse(
        io.BytesIO(dummy_text.encode("utf-8")),
        media_type="text/plain; charset=utf-8"
    )


@app.get("/sources/{sourceID}/docs/{doc_id}/thumb")
async def get_document_thumb(
    sourceID: str = Path(...),
    doc_id: str = Path(...)
):
    dummy_jpeg = b"\xff\xd8\xff\xe0MOCK_THUMB_" + doc_id.encode() + b"\xff\xd9"
    return StreamingResponse(
        io.BytesIO(dummy_jpeg),
        media_type="image/jpeg",
    )


@app.get("/search")
async def search(
    q: Optional[str] = Query(None, description="Search query string"),
    sourceID: Optional[str] = Query(None, description="Filter by source ID"),
    sort: Optional[str] = Query(None, description="Sort parameter (comma-separated fields, prefix with '-' for descending)")
):
    return {
        "data": [
            {
                "source": sourceID or "src-001",
                "ids": [1001, 1002]
            }
        ]
    }


# --- v2 Endpoints ---

@app.get("/v2/health")
async def v2_health():
    return _health_payload()


@app.post("/v2/search")
async def v2_search(payload: Optional[SearchV2Request] = Body(default=None)):
    req = payload or SearchV2Request()

    if req.sources:
        unknown = [s for s in req.sources if s not in MOCK_SOURCE_IDS]
        if unknown:
            return _api_error(404, "Not Found", f"Unknown sourceID: {unknown[0]}", "/v2/search")

    offset = 0
    if req.cursor:
        try:
            decoded = base64.urlsafe_b64decode(req.cursor.encode("ascii")).decode("ascii")
            if not decoded.startswith("offset:"):
                raise ValueError("invalid prefix")
            offset = int(decoded.split(":", 1)[1])
            if offset < 0:
                raise ValueError("negative offset")
        except Exception:
            return _api_error(400, "Bad Request", "Invalid cursor format", "/v2/search")

    limit = req.limit if req.limit is not None else 50
    if limit <= 0:
        return _api_error(400, "Bad Request", "limit must be positive", "/v2/search")

    matched = [
        doc for doc in MOCK_DOCS
        if not req.sources or doc["source"] in req.sources
    ]

    if req.query:
        q_lower = req.query.lower()
        matched = [
            doc for doc in matched
            if q_lower in doc["fields"]["name"].lower() or q_lower in doc["fields"]["path"].lower()
        ]

    page = matched[offset:offset + limit]
    next_cursor = None
    if offset + limit < len(matched):
        next_cursor = base64.urlsafe_b64encode(f"offset:{offset + limit}".encode("ascii")).decode("ascii")

    include_bookmarks = bool(req.includeBookmarks) if req.includeBookmarks is not None else False
    include_score = bool(req.includeScore) if req.includeScore is not None else False
    include_total = True if req.includeTotal is None else bool(req.includeTotal)

    return {
        "total": len(matched),
        "totalRelation": "EQUAL_TO" if include_total else "GREATER_THAN_OR_EQUAL_TO",
        "hits": [
            _project_hit(doc, req.fields, include_bookmarks=include_bookmarks, include_score=include_score)
            for doc in page
        ],
        "nextCursor": next_cursor,
    }


@app.post("/v2/docs")
async def v2_docs(payload: DocsV2Request = Body(...)):
    for ref in payload.docs:
        if ref.source not in MOCK_SOURCE_IDS:
            return _api_error(404, "Not Found", f"Unknown sourceID: {ref.source}", "/v2/docs")

    docs_index = {(d["source"], d["id"]): d for d in MOCK_DOCS}
    include_bookmarks = True if payload.includeBookmarks is None else bool(payload.includeBookmarks)

    found = []
    missing = []
    for ref in payload.docs:
        doc = docs_index.get((ref.source, ref.id))
        if doc:
            found.append(_project_hit(doc, payload.fields, include_bookmarks=include_bookmarks))
        else:
            missing.append({"source": ref.source, "id": ref.id})

    return {"docs": found, "missing": missing}


@app.get("/v2/schema/fields")
async def v2_schema_fields(sourceID: Optional[str] = Query(None)):
    if sourceID and sourceID not in MOCK_SOURCE_IDS:
        return _api_error(404, "Not Found", f"Unknown sourceID: {sourceID}", "/v2/schema/fields")

    return {
        "fields": [
            {"name": "category", "type": "string", "multivalued": True, "hasDocValues": True, "hasPoints": False, "indexed": True, "stored": True},
            {"name": "hash", "type": "string", "multivalued": False, "hasDocValues": True, "hasPoints": False, "indexed": True, "stored": True},
            {"name": "modified", "type": "date", "multivalued": False, "hasDocValues": True, "hasPoints": True, "indexed": True, "stored": True},
            {"name": "name", "type": "string", "multivalued": False, "hasDocValues": True, "hasPoints": False, "indexed": True, "stored": True},
            {"name": "path", "type": "string", "multivalued": False, "hasDocValues": True, "hasPoints": False, "indexed": True, "stored": True},
            {"name": "size", "type": "long", "multivalued": False, "hasDocValues": True, "hasPoints": True, "indexed": True, "stored": True},
            {"name": "type", "type": "string", "multivalued": False, "hasDocValues": True, "hasPoints": False, "indexed": True, "stored": True},
        ]
    }


@app.get("/v2/categories/tree")
async def v2_categories_tree(sourceID: Optional[str] = Query(None)):
    if sourceID and sourceID not in MOCK_SOURCE_IDS:
        return _api_error(404, "Not Found", f"Unknown sourceID: {sourceID}", "/v2/categories/tree")

    if sourceID == "src-001":
        return {
            "name": "All",
            "localizedName": "All",
            "count": 2,
            "children": [
                {"name": "Documents", "localizedName": "Documents", "count": 1, "children": []},
                {"name": "Images", "localizedName": "Images", "count": 1, "children": []},
            ],
        }
    if sourceID == "src-002":
        return {
            "name": "All",
            "localizedName": "All",
            "count": 1,
            "children": [
                {"name": "Documents", "localizedName": "Documents", "count": 1, "children": []},
            ],
        }

    return {
        "name": "All",
        "localizedName": "All",
        "count": 3,
        "children": [
            {
                "name": "Documents",
                "localizedName": "Documents",
                "count": 2,
                "children": [
                    {"name": "PDF Documents", "localizedName": "PDF Documents", "count": 1, "children": []},
                    {"name": "Spreadsheets", "localizedName": "Spreadsheets", "count": 1, "children": []},
                ],
            },
            {
                "name": "Images",
                "localizedName": "Images",
                "count": 1,
                "children": [
                    {"name": "JPEG Images", "localizedName": "JPEG Images", "count": 1, "children": []},
                ],
            },
        ],
    }


@app.get("/v2/stats")
async def v2_stats(topCategories: int = Query(10, ge=1)):
    top_cats = [
        {"name": "PDF Documents", "localizedName": "PDF Documents", "count": 1},
        {"name": "JPEG Images", "localizedName": "JPEG Images", "count": 1},
        {"name": "Spreadsheets", "localizedName": "Spreadsheets", "count": 1},
    ]
    return {
        "totalSources": len(MOCK_SOURCES),
        "totalItems": len(MOCK_DOCS),
        "totalBookmarks": 2,
        "totalSelected": 1,
        "sources": [
            {
                "id": s["id"],
                "path": s["path"],
                "totalItems": s["totalItems"],
                "evidenceUUIDs": s["evidenceUUIDs"],
                "analyzerVersion": s["analyzerVersion"],
                "hasNeo4j": s["hasNeo4j"],
                "hasOcrDb": s["hasOcrDb"],
                "report": s["report"],
            }
            for s in MOCK_SOURCES
        ],
        "topCategories": top_cats[:topCategories],
    }


# --- v2 (Phase 2) Endpoints ---

@app.post("/v2/facets")
async def v2_facets(payload: FacetsV2Request = Body(...)):
    if payload.sources:
        unknown = [s for s in payload.sources if s not in MOCK_SOURCE_IDS]
        if unknown:
            return _api_error(404, "Not Found", f"Unknown sourceID: {unknown[0]}", "/v2/facets")

    if not payload.facets:
        return _api_error(400, "Bad Request", "facets list must not be empty", "/v2/facets")

    matched = _filter_docs(payload.query, payload.sources, payload.filters)
    known_fields = {"category", "hash", "modified", "name", "path", "size", "length", "type", "bookmarks", "selected"}
    facets_result: Dict[str, List[Dict[str, Any]]] = {}

    for spec in payload.facets:
        if spec.field not in known_fields:
            return _api_error(400, "Bad Request", f"Unknown or non-facetable field: {spec.field}", "/v2/facets")

        limit = 50 if spec.limit is None else spec.limit
        if limit <= 0 or limit > MAX_FACET_LIMIT:
            return _api_error(400, "Bad Request", f"limit must be between 1 and {MAX_FACET_LIMIT}", "/v2/facets")

        sort_mode = (spec.sort or "count").lower()
        if sort_mode not in {"count", "value"}:
            return _api_error(400, "Bad Request", f"Invalid sort mode: {spec.sort}", "/v2/facets")

        if spec.scale is not None and spec.scale.lower() not in {"linear", "log"}:
            return _api_error(400, "Bad Request", f"Invalid scale: {spec.scale}", "/v2/facets")

        if spec.ranges:
            buckets: List[Dict[str, Any]] = []
            for rng in spec.ranges:
                inc_min = True if rng.includeMin is None else bool(rng.includeMin)
                inc_max = False if rng.includeMax is None else bool(rng.includeMax)
                count = 0
                for doc in matched:
                    vals = _get_doc_field_values(doc, spec.field)
                    for v in vals:
                        if not isinstance(v, (int, float)):
                            continue
                        if rng.min is not None and ((v < rng.min) if inc_min else (v <= rng.min)):
                            continue
                        if rng.max is not None and ((v > rng.max) if inc_max else (v >= rng.max)):
                            continue
                        count += 1
                        break
                left = "[" if inc_min else "("
                right = "]" if inc_max else ")"
                min_str = "*" if rng.min is None else str(rng.min)
                max_str = "*" if rng.max is None else str(rng.max)
                val_str = f"{left}{min_str}, {max_str}{right}"
                bucket: Dict[str, Any] = {
                    "value": val_str,
                    "label": rng.label or val_str,
                    "count": count,
                }
                if rng.min is not None:
                    bucket["min"] = rng.min
                if rng.max is not None:
                    bucket["max"] = rng.max
                buckets.append(bucket)
            facets_result[spec.field] = buckets[:limit]
            continue

        if spec.scale is not None:
            numeric_vals = [
                v for doc in matched for v in _get_doc_field_values(doc, spec.field)
                if isinstance(v, (int, float))
            ]
            if not numeric_vals:
                facets_result[spec.field] = []
                continue
            lo, hi = min(numeric_vals), max(numeric_vals)
            if spec.scale.lower() == "log":
                start_exp = 0 if lo <= 0 else int(math.floor(math.log10(lo)))
                end_exp = 0 if hi <= 0 else int(math.floor(math.log10(hi))) + 1
                buckets = []
                for exp in range(start_exp, end_exp):
                    b_min = 0 if exp == 0 and lo == 0 else 10 ** exp
                    b_max = 10 ** (exp + 1)
                    cnt = sum(1 for v in numeric_vals if b_min <= v < b_max)
                    if cnt > 0:
                        label = f"[{b_min}, {b_max})"
                        buckets.append({"value": label, "label": label, "count": cnt, "min": b_min, "max": b_max})
                facets_result[spec.field] = buckets[:limit]
            else:
                step = max(1, (hi - lo) // 4) if hi > lo else 1
                buckets = []
                cur = lo
                while cur <= hi:
                    nxt = cur + step
                    cnt = sum(1 for v in numeric_vals if cur <= v < nxt or (nxt > hi and v == hi))
                    if cnt > 0:
                        label = f"[{cur}, {nxt})"
                        buckets.append({"value": label, "label": label, "count": cnt, "min": cur, "max": nxt})
                    cur = nxt
                facets_result[spec.field] = buckets[:limit]
            continue

        counts: Dict[Any, int] = {}
        for doc in matched:
            for v in _get_doc_field_values(doc, spec.field):
                counts[v] = counts.get(v, 0) + 1

        items = list(counts.items())
        if sort_mode == "value":
            items.sort(key=lambda kv: str(kv[0]))
        else:
            items.sort(key=lambda kv: (-kv[1], str(kv[0])))

        facets_result[spec.field] = [
            {"value": k, "label": str(k), "count": c}
            for k, c in items[:limit]
        ]

    return {"total": len(matched), "facets": facets_result}


@app.get("/v2/sources/{sourceID}/docs/{doc_id}/children")
async def v2_doc_children(
    sourceID: str = Path(...),
    doc_id: int = Path(...),
    limit: Optional[int] = Query(None),
    cursor: Optional[str] = Query(None),
    sort: Optional[List[str]] = Query(None),
    fields: Optional[List[str]] = Query(None),
    includeBookmarks: bool = Query(False),
):
    path = f"/v2/sources/{sourceID}/docs/{doc_id}/children"
    _, err = _find_doc_or_error(sourceID, doc_id, path)
    if err:
        return err
    children = [d for d in MOCK_DOCS if d["source"] == sourceID and d.get("parentId") == doc_id]
    return _paginate_search_response(children, limit, cursor, _parse_csv_list(fields), includeBookmarks, path)


@app.get("/v2/sources/{sourceID}/docs/{doc_id}/parent")
async def v2_doc_parent(
    sourceID: str = Path(...),
    doc_id: int = Path(...),
    fields: Optional[List[str]] = Query(None),
    includeBookmarks: bool = Query(False),
):
    path = f"/v2/sources/{sourceID}/docs/{doc_id}/parent"
    doc, err = _find_doc_or_error(sourceID, doc_id, path)
    if err:
        return err
    parent_id = doc.get("parentId")
    parent_hit = None
    if parent_id is not None:
        for candidate in MOCK_DOCS:
            if candidate["source"] == sourceID and candidate["id"] == parent_id:
                parent_hit = _project_hit(candidate, _parse_csv_list(fields), include_bookmarks=includeBookmarks)
                break
    return {"source": sourceID, "id": doc_id, "parentId": parent_id, "parent": parent_hit}


@app.get("/v2/sources/{sourceID}/docs/{doc_id}/ancestors")
async def v2_doc_ancestors(
    sourceID: str = Path(...),
    doc_id: int = Path(...),
    fields: Optional[List[str]] = Query(None),
    includeBookmarks: bool = Query(False),
):
    path = f"/v2/sources/{sourceID}/docs/{doc_id}/ancestors"
    doc, err = _find_doc_or_error(sourceID, doc_id, path)
    if err:
        return err
    docs_by_id = {d["id"]: d for d in MOCK_DOCS if d["source"] == sourceID}
    parsed_fields = _parse_csv_list(fields)
    ancestors: List[Dict[str, Any]] = []
    seen = {doc_id}
    cur_parent = doc.get("parentId")
    while cur_parent is not None and cur_parent not in seen:
        seen.add(cur_parent)
        pdoc = docs_by_id.get(cur_parent)
        if not pdoc:
            break
        ancestors.append(_project_hit(pdoc, parsed_fields, include_bookmarks=includeBookmarks))
        cur_parent = pdoc.get("parentId")
    return {"source": sourceID, "id": doc_id, "ancestors": ancestors}


@app.get("/v2/sources/{sourceID}/docs/{doc_id}/duplicates")
async def v2_doc_duplicates(
    sourceID: str = Path(...),
    doc_id: int = Path(...),
    sources: Optional[List[str]] = Query(None),
    limit: Optional[int] = Query(None),
    cursor: Optional[str] = Query(None),
    sort: Optional[List[str]] = Query(None),
    fields: Optional[List[str]] = Query(None),
    includeBookmarks: bool = Query(False),
):
    path = f"/v2/sources/{sourceID}/docs/{doc_id}/duplicates"
    doc, err = _find_doc_or_error(sourceID, doc_id, path)
    if err:
        return err
    target_sources = _parse_csv_list(sources)
    if target_sources:
        unknown = [s for s in target_sources if s not in MOCK_SOURCE_IDS]
        if unknown:
            return _api_error(404, "Not Found", f"Unknown sourceID: {unknown[0]}", path)
    doc_hash = doc["fields"].get("hash")
    dups = [
        d for d in MOCK_DOCS
        if doc_hash
        and d["fields"].get("hash") == doc_hash
        and not (d["source"] == sourceID and d["id"] == doc_id)
        and (not target_sources or d["source"] in target_sources)
    ]
    return _paginate_search_response(dups, limit, cursor, _parse_csv_list(fields), includeBookmarks, path)


@app.get("/v2/sources/{sourceID}/docs/{doc_id}/references")
async def v2_doc_references(
    sourceID: str = Path(...),
    doc_id: int = Path(...),
    sources: Optional[List[str]] = Query(None),
    limit: Optional[int] = Query(None),
    cursor: Optional[str] = Query(None),
    sort: Optional[List[str]] = Query(None),
    fields: Optional[List[str]] = Query(None),
    includeBookmarks: bool = Query(False),
):
    path = f"/v2/sources/{sourceID}/docs/{doc_id}/references"
    doc, err = _find_doc_or_error(sourceID, doc_id, path)
    if err:
        return err
    target_sources = _parse_csv_list(sources)
    if target_sources:
        unknown = [s for s in target_sources if s not in MOCK_SOURCE_IDS]
        if unknown:
            return _api_error(404, "Not Found", f"Unknown sourceID: {unknown[0]}", path)
    ref_keys = {(r["source"], r["id"]) for r in doc.get("references", [])}
    refs = [
        d for d in MOCK_DOCS
        if (d["source"], d["id"]) in ref_keys
        and (not target_sources or d["source"] in target_sources)
    ]
    return _paginate_search_response(refs, limit, cursor, _parse_csv_list(fields), includeBookmarks, path)


@app.get("/v2/sources/{sourceID}/docs/{doc_id}/referenced-by")
async def v2_doc_referenced_by(
    sourceID: str = Path(...),
    doc_id: int = Path(...),
    sources: Optional[List[str]] = Query(None),
    limit: Optional[int] = Query(None),
    cursor: Optional[str] = Query(None),
    sort: Optional[List[str]] = Query(None),
    fields: Optional[List[str]] = Query(None),
    includeBookmarks: bool = Query(False),
):
    path = f"/v2/sources/{sourceID}/docs/{doc_id}/referenced-by"
    _, err = _find_doc_or_error(sourceID, doc_id, path)
    if err:
        return err
    target_sources = _parse_csv_list(sources)
    if target_sources:
        unknown = [s for s in target_sources if s not in MOCK_SOURCE_IDS]
        if unknown:
            return _api_error(404, "Not Found", f"Unknown sourceID: {unknown[0]}", path)
    referrers = [
        d for d in MOCK_DOCS
        if any(r["source"] == sourceID and r["id"] == doc_id for r in d.get("references", []))
        and (not target_sources or d["source"] in target_sources)
    ]
    return _paginate_search_response(referrers, limit, cursor, _parse_csv_list(fields), includeBookmarks, path)


@app.get("/v2/sources/{sourceID}/docs/{doc_id}/text")
async def v2_doc_text(
    sourceID: str = Path(...),
    doc_id: int = Path(...),
    offset: int = Query(0),
    length: int = Query(32768),
    accept: Optional[str] = Header(default=None),
):
    path = f"/v2/sources/{sourceID}/docs/{doc_id}/text"
    if offset < 0:
        return _api_error(400, "Bad Request", "offset must be >= 0", path)
    if length <= 0 or length > MAX_TEXT_PAGE_LENGTH:
        return _api_error(400, "Bad Request", f"length must be between 1 and {MAX_TEXT_PAGE_LENGTH}", path)

    doc, err = _find_doc_or_error(sourceID, doc_id, path)
    if err:
        return err

    full_text = doc.get("text", "")
    total_chars = len(full_text)
    chunk = full_text[offset:offset + length]
    actual_len = len(chunk)
    has_more = (offset + actual_len) < total_chars

    if _prefers_plain_text(accept):
        return PlainTextResponse(
            content=chunk,
            media_type="text/plain; charset=UTF-8",
            headers={
                "X-Total-Chars": str(total_chars),
                "X-Text-Offset": str(offset),
                "X-Text-Length": str(actual_len),
                "X-Has-More": str(has_more).lower(),
            },
        )

    return {
        "source": sourceID,
        "id": doc_id,
        "offset": offset,
        "length": actual_len,
        "totalChars": total_chars,
        "hasMore": has_more,
        "text": chunk,
    }


@app.get("/v2/sources/{sourceID}/docs/{doc_id}/preview")
async def v2_doc_preview(
    sourceID: str = Path(...),
    doc_id: int = Path(...),
):
    path = f"/v2/sources/{sourceID}/docs/{doc_id}/preview"
    doc, err = _find_doc_or_error(sourceID, doc_id, path)
    if err:
        return err
    preview_html = doc.get("preview")
    if not preview_html:
        return _api_error(404, "Not Found", f"Preview not available for document {doc_id} in source '{sourceID}'", path)
    return Response(
        content=preview_html.encode("utf-8"),
        media_type="text/html; charset=UTF-8",
        headers={
            "Content-Security-Policy": MOCK_PREVIEW_CSP,
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "SAMEORIGIN",
            "Referrer-Policy": "no-referrer",
        },
    )


@app.get("/v2/bookmarks")
async def v2_list_bookmarks():
    bookmarks = [_bookmark_info(name) for name in sorted(MOCK_BOOKMARKS.keys())]
    total_selected = sum(1 for d in MOCK_DOCS if d.get("selected"))
    return {
        "totalBookmarks": len(bookmarks),
        "totalSelected": total_selected,
        "bookmarks": bookmarks,
    }


@app.post("/v2/bookmarks/{name}", status_code=status.HTTP_201_CREATED)
async def v2_create_bookmark(
    name: str = Path(...),
    payload: Optional[BookmarkCreateV2Request] = Body(default=None),
):
    path = f"/v2/bookmarks/{name}"
    ro_err = _check_read_only(path)
    if ro_err:
        return ro_err
    if not name or not name.strip():
        return _api_error(400, "Bad Request", "Bookmark name must not be blank", path)
    req = payload or BookmarkCreateV2Request()
    if req.sources:
        unknown = [s for s in req.sources if s not in MOCK_SOURCE_IDS]
        if unknown:
            return _api_error(404, "Not Found", f"Unknown sourceID: {unknown[0]}", path)
    if name not in MOCK_BOOKMARKS:
        MOCK_BOOKMARKS[name] = {
            "comment": req.comment,
            "inReport": bool(req.inReport) if req.inReport is not None else False,
            "color": None,
        }
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=_bookmark_info(name))


@app.delete("/v2/bookmarks/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def v2_delete_bookmark(name: str = Path(...)):
    path = f"/v2/bookmarks/{name}"
    ro_err = _check_read_only(path)
    if ro_err:
        return ro_err
    if name not in MOCK_BOOKMARKS:
        return _api_error(404, "Not Found", f"Bookmark not found: {name}", path)
    del MOCK_BOOKMARKS[name]
    for doc in MOCK_DOCS:
        if name in doc.get("bookmarks", []):
            doc["bookmarks"].remove(name)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.put("/v2/bookmarks/{name}/comment")
async def v2_update_bookmark_comment(
    name: str = Path(...),
    payload: BookmarkCommentV2Request = Body(...),
):
    path = f"/v2/bookmarks/{name}/comment"
    ro_err = _check_read_only(path)
    if ro_err:
        return ro_err
    if name not in MOCK_BOOKMARKS:
        return _api_error(404, "Not Found", f"Bookmark not found: {name}", path)
    MOCK_BOOKMARKS[name]["comment"] = payload.comment
    return _bookmark_info(name)


@app.put("/v2/bookmarks/{name}/items")
async def v2_mutate_bookmark_items(
    name: str = Path(...),
    payload: BookmarkItemsV2Request = Body(...),
):
    path = f"/v2/bookmarks/{name}/items"
    ro_err = _check_read_only(path)
    if ro_err:
        return ro_err
    action = (payload.action or "").lower()
    if action not in {"add", "remove"}:
        return _api_error(400, "Bad Request", f"Invalid action: {payload.action}", path)
    for ref in payload.docs:
        if ref.source not in MOCK_SOURCE_IDS:
            return _api_error(404, "Not Found", f"Unknown sourceID: {ref.source}", path)
    if name not in MOCK_BOOKMARKS and action == "add":
        MOCK_BOOKMARKS[name] = {"comment": None, "inReport": False, "color": None}
    elif name not in MOCK_BOOKMARKS:
        return _api_error(404, "Not Found", f"Bookmark not found: {name}", path)

    docs_index = {(d["source"], d["id"]): d for d in MOCK_DOCS}
    matched = 0
    modified = 0
    for ref in payload.docs:
        doc = docs_index.get((ref.source, ref.id))
        if not doc:
            continue
        matched += 1
        if action == "add" and name not in doc["bookmarks"]:
            doc["bookmarks"].append(name)
            modified += 1
        elif action == "remove" and name in doc["bookmarks"]:
            doc["bookmarks"].remove(name)
            modified += 1

    info = _bookmark_info(name)
    return {
        "name": name,
        "action": action,
        "matched": matched,
        "modified": modified,
        "count": info["count"],
        "countsBySource": info["countsBySource"],
    }


@app.post("/v2/bookmarks/{name}/apply-query")
async def v2_apply_bookmark_query(
    name: str = Path(...),
    payload: BookmarkApplyQueryV2Request = Body(...),
):
    path = f"/v2/bookmarks/{name}/apply-query"
    ro_err = _check_read_only(path)
    if ro_err:
        return ro_err
    action = (payload.action or "").lower()
    if action not in {"add", "remove"}:
        return _api_error(400, "Bad Request", f"Invalid action: {payload.action}", path)
    if payload.sources:
        unknown = [s for s in payload.sources if s not in MOCK_SOURCE_IDS]
        if unknown:
            return _api_error(404, "Not Found", f"Unknown sourceID: {unknown[0]}", path)
    if name not in MOCK_BOOKMARKS and action == "add":
        MOCK_BOOKMARKS[name] = {"comment": None, "inReport": False, "color": None}
    elif name not in MOCK_BOOKMARKS:
        return _api_error(404, "Not Found", f"Bookmark not found: {name}", path)

    targets = _filter_docs(payload.query, payload.sources, payload.filters)
    modified = 0
    for doc in targets:
        if action == "add" and name not in doc["bookmarks"]:
            doc["bookmarks"].append(name)
            modified += 1
        elif action == "remove" and name in doc["bookmarks"]:
            doc["bookmarks"].remove(name)
            modified += 1

    info = _bookmark_info(name)
    return {
        "name": name,
        "action": action,
        "matched": len(targets),
        "modified": modified,
        "count": info["count"],
        "countsBySource": info["countsBySource"],
    }
