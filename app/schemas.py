from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field


class InstanceStart(BaseModel):
    vmid: int = Field(
        ..., 
        description="The Proxmox VMID of the pre-configured LXC container"
    )
    iped_api_key: str = Field(
        ...,
        description="The API Key/Bearer token required by the internal IPED API inside this container instance."
    )
    proxmox_node: str = Field(
        ...,
        description="The Proxmox node where the container is located."
    )
    proxmox_bridge: str = Field(
        ...,
        description="The network bridge interface for the container."
    )


class JobStatusResponse(BaseModel):
    job_id: str
    status: str
    error: Optional[str] = None
    token: Optional[str] = None
    vmid: Optional[int] = None
    proxy_url: Optional[str] = None
    container_data_path: Optional[str] = None


class SessionState(BaseModel):
    vmid: int
    node: str
    lxc_ip: str
    iped_api_key: Optional[str] = None
    data_path: Optional[str] = None
    container_data_path: Optional[str] = None
    created_at: float


# --- IPED Web API v2 Schemas ---

class SearchFilter(BaseModel):
    model_config = ConfigDict(extra="allow")

    field: str = Field(
        ...,
        description="Target field name (supports alias 'length' -> 'size', and virtual fields 'bookmarks', 'selected')"
    )
    op: Literal["eq", "in", "range", "exists"] = Field(
        ...,
        description="Filter operator: eq, in, range, exists"
    )
    value: Optional[Any] = Field(
        default=None,
        description="Single value for 'eq' or boolean for 'exists' (defaults to true)"
    )
    values: Optional[List[Any]] = Field(
        default=None,
        description="List of values for 'in'"
    )
    min: Optional[Any] = Field(default=None, description="Lower bound for 'range'")
    max: Optional[Any] = Field(default=None, description="Upper bound for 'range'")
    includeMin: Optional[bool] = Field(default=None, description="Whether lower bound is inclusive (default true)")
    includeMax: Optional[bool] = Field(default=None, description="Whether upper bound is inclusive (default true)")


class SearchV2Request(BaseModel):
    model_config = ConfigDict(extra="allow")

    query: Optional[str] = Field(
        default=None,
        description="Lucene/IPED query syntax (default empty string matching all items)"
    )
    sources: Optional[List[str]] = Field(
        default=None,
        description="Optional list of sourceIDs to restrict search; if empty, searches all loaded sources"
    )
    filters: Optional[List[SearchFilter]] = Field(
        default=None,
        description="Optional structured filter clauses combined as BooleanClause.Occur.FILTER"
    )
    fields: Optional[List[str]] = Field(
        default=None,
        description="Fields to return per hit (default: name, path, type, category, size, modified, hash)"
    )
    sort: Optional[List[str]] = Field(
        default=None,
        description="Sort clauses such as '-size', '+modified', 'score', 'doc'"
    )
    limit: Optional[int] = Field(
        default=None,
        description="Maximum number of hits per page (default 50)"
    )
    cursor: Optional[str] = Field(
        default=None,
        description="Opaque Base64URL cursor returned by previous page's nextCursor"
    )
    includeScore: Optional[bool] = Field(
        default=None,
        description="Whether to compute and include relevance score"
    )
    includeTotal: Optional[bool] = Field(
        default=None,
        description="Whether to compute exact total hits (default true)"
    )
    includeBookmarks: Optional[bool] = Field(
        default=None,
        description="Whether to include bookmarks and selected status per hit (default false)"
    )


class DocRef(BaseModel):
    model_config = ConfigDict(extra="allow")

    source: str = Field(..., description="Source case identifier")
    id: int = Field(..., description="IPED item ID within the source")


class DocsV2Request(BaseModel):
    model_config = ConfigDict(extra="allow")

    docs: List[DocRef] = Field(..., description="List of {source, id} references to fetch")
    fields: Optional[List[str]] = Field(
        default=None,
        description="Fields to return per document (default: name, path, type, category, size, modified, hash)"
    )
    includeBookmarks: Optional[bool] = Field(
        default=None,
        description="Whether to include bookmarks and selected status per document (default true)"
    )


class HitV2(BaseModel):
    source: str
    id: int
    score: Optional[float] = None
    fields: Dict[str, Any]
    bookmarks: Optional[List[str]] = None
    selected: Optional[bool] = None


class SearchV2Response(BaseModel):
    total: Optional[int] = None
    totalRelation: Optional[str] = None
    hits: List[HitV2]
    nextCursor: Optional[str] = None


class DocsV2Response(BaseModel):
    docs: List[HitV2]
    missing: List[DocRef]


class HealthV2Response(BaseModel):
    status: str
    version: str
    sourcesLoaded: int
    readOnly: bool
    authEnabled: bool
    uptimeMs: int


class FieldSchema(BaseModel):
    name: str
    type: str
    multivalued: bool
    hasDocValues: bool
    hasPoints: bool
    indexed: bool
    stored: bool


class SchemaFieldsResponse(BaseModel):
    fields: List[FieldSchema]


class CategoryNode(BaseModel):
    name: str
    localizedName: str
    count: int
    children: List["CategoryNode"] = Field(default_factory=list)


CategoryNode.model_rebuild()


class CategoryCount(BaseModel):
    name: str
    localizedName: str
    count: int


class SourceStats(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    path: str
    totalItems: int
    evidenceUUIDs: List[str]
    analyzerVersion: int
    hasNeo4j: bool
    hasOcrDb: bool
    report: Optional[bool] = None
    isReport: Optional[bool] = None


class StatsV2Response(BaseModel):
    totalSources: int
    totalItems: int
    totalBookmarks: int
    totalSelected: int
    sources: List[SourceStats]
    topCategories: List[CategoryCount]


class ApiError(BaseModel):
    error: str
    message: str
    status: int
    path: Optional[str] = None


# --- IPED Web API v2 (Phase 2) Schemas ---

class FacetRange(BaseModel):
    model_config = ConfigDict(extra="allow")

    label: Optional[str] = Field(default=None, description="Optional human-readable label for the range bucket")
    min: Optional[Any] = Field(default=None, description="Lower bound of the range (numeric or ISO date)")
    max: Optional[Any] = Field(default=None, description="Upper bound of the range (numeric or ISO date)")
    includeMin: Optional[bool] = Field(default=None, description="Whether lower bound is inclusive (default true)")
    includeMax: Optional[bool] = Field(default=None, description="Whether upper bound is inclusive (default false)")


class FacetSpec(BaseModel):
    model_config = ConfigDict(extra="allow")

    field: str = Field(
        ...,
        description="Target DocValues field name or virtual field ('bookmarks', 'selected')"
    )
    limit: Optional[int] = Field(
        default=None,
        description="Maximum number of buckets to return (default 50, max 10000)"
    )
    sort: Optional[str] = Field(
        default=None,
        description="Bucket sort order: 'count' (default, descending) or 'value' (ascending)"
    )
    scale: Optional[str] = Field(
        default=None,
        description="Optional auto-bucketing scale for numeric fields without explicit ranges: 'linear' or 'log'"
    )
    ranges: Optional[List[FacetRange]] = Field(
        default=None,
        description="Explicit range buckets [min, max) by default"
    )


class FacetsV2Request(BaseModel):
    model_config = ConfigDict(extra="allow")

    query: Optional[str] = Field(
        default=None,
        description="Lucene/IPED query syntax (empty matches all items)"
    )
    filters: Optional[List[SearchFilter]] = Field(
        default=None,
        description="Optional structured filter clauses combined as BooleanClause.Occur.FILTER"
    )
    sources: Optional[List[str]] = Field(
        default=None,
        description="Optional list of sourceIDs to restrict facet computation"
    )
    facets: List[FacetSpec] = Field(
        ...,
        description="List of facet specifications to aggregate via DocValues"
    )


class FacetBucket(BaseModel):
    value: Any
    label: Optional[str] = None
    count: int
    min: Optional[Any] = None
    max: Optional[Any] = None


class FacetsV2Response(BaseModel):
    total: int
    facets: Dict[str, List[FacetBucket]]


class ParentDocV2Response(BaseModel):
    source: str
    id: int
    parentId: Optional[int] = None
    parent: Optional[HitV2] = None


class AncestorsV2Response(BaseModel):
    source: str
    id: int
    ancestors: List[HitV2]


class TextPageV2Response(BaseModel):
    source: str
    id: int
    offset: int
    length: int
    totalChars: int
    hasMore: bool
    text: str


class BookmarkInfoV2(BaseModel):
    name: str
    count: int
    countsBySource: Dict[str, int]
    comment: Optional[str] = None
    inReport: bool = False
    color: Optional[str] = None


class BookmarksListV2Response(BaseModel):
    totalBookmarks: int
    totalSelected: int
    bookmarks: List[BookmarkInfoV2]


class BookmarkCreateV2Request(BaseModel):
    model_config = ConfigDict(extra="allow")

    comment: Optional[str] = Field(default=None, description="Optional comment for the new bookmark")
    inReport: Optional[bool] = Field(default=None, description="Whether bookmark items should be included in reports")
    sources: Optional[List[str]] = Field(
        default=None,
        description="Optional list of sourceIDs where the bookmark should be created (defaults to all loaded sources)"
    )


class BookmarkCommentV2Request(BaseModel):
    model_config = ConfigDict(extra="allow")

    comment: Optional[str] = Field(default=None, description="Updated bookmark comment")


class BookmarkItemsV2Request(BaseModel):
    model_config = ConfigDict(extra="allow")

    docs: List[DocRef] = Field(..., description="List of {source, id} document references to mutate")
    action: str = Field(..., description="Mutation action: 'add' or 'remove'")


class BookmarkApplyQueryV2Request(BaseModel):
    model_config = ConfigDict(extra="allow")

    query: Optional[str] = Field(default=None, description="Lucene/IPED query matching target items")
    filters: Optional[List[SearchFilter]] = Field(
        default=None,
        description="Optional structured filter clauses"
    )
    sources: Optional[List[str]] = Field(
        default=None,
        description="Optional list of sourceIDs to restrict bulk bookmark mutation"
    )
    action: str = Field(..., description="Mutation action: 'add' or 'remove'")


class BookmarkMutationV2Response(BaseModel):
    name: str
    action: str
    matched: int
    modified: int
    count: int
    countsBySource: Dict[str, int]



