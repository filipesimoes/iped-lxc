import base64
import io
import time
from typing import Any, Dict, List, Optional
from fastapi import Body, FastAPI, Path, Query
from fastapi.responses import JSONResponse, StreamingResponse
from app.schemas import DocsV2Request, SearchV2Request

START_TIME = time.time()
MOCK_VERSION = "4.4.0-forked-1.4.0"
DEFAULT_V2_FIELDS = ["name", "path", "type", "category", "size", "modified", "hash"]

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

MOCK_DOCS: List[Dict[str, Any]] = [
    {
        "source": "src-001",
        "id": 1001,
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
        "readOnly": False,
        "authEnabled": False,
        "uptimeMs": int((time.time() - START_TIME) * 1000),
    }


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
