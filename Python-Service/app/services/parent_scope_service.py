"""
Parent-scoped extraction: lets a child object's query reference "the parent records already migrated
through this tool" instead of hardcoding parent Ids.

SALESFORCE (SOQL) source
    SELECT Id, FirstName, LastName, AccountId, Email FROM Contact
    WHERE AccountId IN ({{MIGRATED:Account}}) LIMIT 5

    Several parents can be combined (AND / OR). Each parent's Ids are chunked and the chunks are combined
    (cartesian product), so every statement stays small. Rows are de-duplicated by Id.

ZENDESK (search syntax) source  -- tickets and users
    organization_id:{{MIGRATED:organizations}} status:open
    requester_id:{{MIGRATED:users}} organization_id:{{MIGRATED:organizations}}

    Syntax is <record field>:{{MIGRATED:<Object>}}. Terms are ANDed (Zendesk search has no cross-field OR).
    For fields Zendesk can search natively (tickets: requester_id, submitter_id, assignee_id, organization_id,
    group_id; users: organization_id) the migrated Ids are sent as repeated search keywords
    (requester:1 requester:2 ... = "any of these"), chunked to stay under the search query length limit.
    Every returned row is then checked client-side against the exact field value, because Zendesk's
    `organization:` keyword matches the requester's organizations, not ticket.organization_id.
    When several scoped fields are used, only the one with the fewest Ids is sent as a search keyword; the others
    are enforced client-side. Fields without a search keyword (e.g. problem_id, custom_field_<id>), or a field with
    more Ids than MAX_SCOPE_QUERIES statements can carry, are scoped client-side only, so the rest of the query
    (status:, created>, the date filter) decides how much is downloaded.

    <Object> may be the Zendesk name (organizations, users, tickets) or the name the Id map was stored under
    (the job's TARGET object, e.g. Account / Contact). Zendesk names are resolved through
    ZENDESK_PARENT_ALIASES and the Ids of all matching names are unioned.
"""
import itertools
import os
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, FrozenSet, List, Optional, Tuple

from app.services.id_mapping_service import IdMappingService
from app.services.zendesk_common import SEARCH_EXPORT_TYPES, classify_object

TOKEN_RE = re.compile(r"\{\{\s*MIGRATED\s*:\s*([A-Za-z][A-Za-z0-9_]*)\s*\}\}", re.IGNORECASE)
_TRAILING_LIMIT_RE = re.compile(r"(?is)\s+limit\s+(\d+)\s*$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
_ZD_TERM_RE = re.compile(
    r"(?P<neg>-?)(?P<field>[A-Za-z_][A-Za-z0-9_]*)\s*:\s*\{\{\s*MIGRATED\s*:\s*(?P<obj>[A-Za-z][A-Za-z0-9_]*)\s*\}\}",
    re.IGNORECASE,
)

SQL_STYLE_CRMS = {"salesforce"}
SEARCH_STYLE_CRMS = {"zendesk"}
SCOPED_CRMS = SQL_STYLE_CRMS | SEARCH_STYLE_CRMS

DEFAULT_CHUNK_SIZE = 200  # max quoted Ids per SOQL statement (ALL parents combined)
MIN_CHUNK_SIZE = 25       # floor per parent when several parents share one statement
MAX_SCOPE_QUERIES = 100   # safety cap on the number of statements one scoped query may expand into
_NOT_IN_RE = re.compile(r"(?is)\bnot\s+(?:[A-Za-z_][\w.]*\s+)?in\s*\(\s*\{\{\s*MIGRATED")

# Zendesk search: query string is capped (512 chars) and 64 words. Keep a safety margin; override via env if needed.
ZD_MAX_QUERY_CHARS = int(os.getenv("ZENDESK_SEARCH_MAX_QUERY_CHARS", "480"))
ZD_MAX_TERMS_PER_STATEMENT = 55

# record field -> Zendesk search keyword (accepts a numeric user / organization / group id)
ZENDESK_SEARCH_KEYWORDS: Dict[str, Dict[str, str]] = {
    "tickets": {
        "requester_id": "requester", "submitter_id": "submitter", "assignee_id": "assignee",
        "organization_id": "organization", "group_id": "group",
    },
    "users": {"organization_id": "organization"},
}

ZENDESK_PARENT_ALIASES: Dict[str, List[str]] = {
    "organizations": ["Account"],
    "users": ["Contact", "User"],
    "tickets": ["Case"],
}


class ParentScopeError(ValueError):
    """Bad or unresolvable {{MIGRATED:...}} usage. Surface as a 400 / a failed-validation log line."""


class ScopeContext:
    def __init__(self, user_id: str, source_crm: str, target_crm: str,
                 source_instance: Optional[str], target_instance: Optional[str]):
        self.user_id = user_id
        self.source_crm = (source_crm or "").lower()
        self.target_crm = (target_crm or "").lower()
        self.source_instance = source_instance
        self.target_instance = target_instance


@dataclass
class ZendeskScopePlan:
    queries: List[str]                              # Zendesk search statements (one per combination of Id chunks)
    filters: List[Tuple[str, FrozenSet[str]]]       # (record field, allowed ids): every one must match
    counts: Dict[str, int]                          # parent -> migrated id count
    searchable: bool                                # False = no native keyword; the query alone decides the download size

    def keep(self, row: Any) -> bool:
        if not isinstance(row, dict):
            return False
        return all(str(row.get(field)) in ids for field, ids in self.filters)

    def failed_fields(self, row: Any) -> List[str]:
        """Scoped fields whose value on this row is not a migrated parent (for diagnostics)."""
        if not isinstance(row, dict):
            return ["<row>"]
        return [field for field, ids in self.filters if str(row.get(field)) not in ids]


def record_id(row: Any) -> Optional[str]:
    if not isinstance(row, dict):
        return None
    rid = row.get("Id", row.get("id"))
    return None if rid in (None, "") else str(rid)


class ParentScopeService:

    @staticmethod
    def has_scope(query: Optional[str]) -> bool:
        return bool(query and TOKEN_RE.search(query))

    # ------------------------------------------------------------------ shared
    @staticmethod
    def _migrated_ids(ctx: ScopeContext, parent: str) -> List[str]:
        """Source Ids already migrated for `parent`. Zendesk names are also looked up under their usual target-object names."""
        names = [parent]
        if ctx.source_crm == "zendesk":
            names += [a for a in ZENDESK_PARENT_ALIASES.get(parent.lower(), []) if a != parent]
        ids = set()
        for name in names:
            id_map = IdMappingService.get_mapping(
                ctx.user_id, ctx.source_crm, ctx.target_crm, name, ctx.source_instance, ctx.target_instance
            ) or {}
            ids.update(str(k) for k in id_map if _SAFE_ID_RE.match(str(k)))
        return sorted(ids)

    @staticmethod
    def _require_ids(ctx: ScopeContext, parent: str) -> List[str]:
        ids = ParentScopeService._migrated_ids(ctx, parent)
        if not ids:
            raise ParentScopeError(
                f"No migrated {parent} records found for {ctx.source_crm} -> {ctx.target_crm} on these connections. "
                f"Migrate {parent} through this tool first."
            )
        return ids

    # ------------------------------------------------------------------ salesforce (SOQL)
    @staticmethod
    def _expand_detail(
        query: str, ctx: ScopeContext, chunk_size: int = DEFAULT_CHUNK_SIZE
    ) -> Tuple[List[str], Optional[int], "dict[str, int]"]:
        """Returns (queries, overall_limit, {parent: migrated_id_count}). One query per combination of Id chunks."""
        if ctx.source_crm not in SQL_STYLE_CRMS:
            raise ParentScopeError("{{MIGRATED:...}} is supported for Salesforce (SOQL) and Zendesk (search) sources only.")

        if _NOT_IN_RE.search(query):
            raise ParentScopeError(
                "NOT IN ({{MIGRATED:...}}) is not supported. Use IN ({{MIGRATED:<Object>}}) to scope to migrated parents."
            )

        parents: List[str] = []  # distinct, in order of first appearance
        for m in TOKEN_RE.finditer(query):
            if m.group(1) not in parents:
                parents.append(m.group(1))
        if not parents:
            raise ParentScopeError("No {{MIGRATED:<Object>}} token found in the query.")

        per_parent_chunk = max(MIN_CHUNK_SIZE, chunk_size // len(parents))
        chunks_by_parent: "dict[str, List[str]]" = {}
        counts: "dict[str, int]" = {}
        for parent in parents:
            ids = ParentScopeService._require_ids(ctx, parent)
            counts[parent] = len(ids)
            chunks_by_parent[parent] = [
                ", ".join(f"'{x}'" for x in ids[i:i + per_parent_chunk]) for i in range(0, len(ids), per_parent_chunk)
            ]

        total_queries = 1
        for parent in parents:
            total_queries *= len(chunks_by_parent[parent])
        if total_queries > MAX_SCOPE_QUERIES:
            sizes = ", ".join(f"{p}: {counts[p]}" for p in parents)
            raise ParentScopeError(
                f"This query would need {total_queries} statements (migrated Ids -> {sizes}); the limit is {MAX_SCOPE_QUERIES}. "
                f"Scope by fewer parents, or add a time filter / extra condition to reduce the volume."
            )

        limit: Optional[int] = None
        base = query.strip().rstrip(";").strip()
        m = _TRAILING_LIMIT_RE.search(base)
        if m:
            limit = int(m.group(1))
            base = base[:m.start()]

        queries: List[str] = []
        for combo in itertools.product(*(chunks_by_parent[p] for p in parents)):
            in_lists = dict(zip(parents, combo))
            queries.append(TOKEN_RE.sub(lambda _m: in_lists[_m.group(1)], base))
        return queries, limit, counts

    # ------------------------------------------------------------------ zendesk (search)
    @staticmethod
    def plan_zendesk(query: str, ctx: ScopeContext, obj_name: str,
                     max_query_chars: int = ZD_MAX_QUERY_CHARS) -> ZendeskScopePlan:
        if ctx.source_crm != "zendesk":
            raise ParentScopeError("Zendesk scope plan requested for a non-Zendesk source.")
        kind, plural = classify_object(obj_name)
        if kind != "standard" or plural not in SEARCH_EXPORT_TYPES:
            raise ParentScopeError(
                f"{{{{MIGRATED:...}}}} works for Zendesk tickets, users and organizations. '{obj_name}' is not supported yet."
            )

        terms: List[Tuple[str, str]] = []   # distinct (field, parent), in order of first appearance
        matched = 0
        for m in _ZD_TERM_RE.finditer(query):
            matched += 1
            if m.group("neg"):
                raise ParentScopeError("Negated scope (-field:{{MIGRATED:...}}) is not supported.")
            key = (m.group("field").lower(), m.group("obj"))
            if key not in terms:
                terms.append(key)
        if not terms or matched != len(TOKEN_RE.findall(query)):
            raise ParentScopeError(
                "In a Zendesk query write the token as <field>:{{MIGRATED:<Object>}}, "
                "e.g. organization_id:{{MIGRATED:organizations}} or requester_id:{{MIGRATED:users}}."
            )

        skeleton = " ".join(_ZD_TERM_RE.sub(" ", query).split())
        keywords = ZENDESK_SEARCH_KEYWORDS.get(plural, {})

        ids_by_term: Dict[Tuple[str, str], List[str]] = {}
        counts: Dict[str, int] = {}
        for field, parent in terms:
            ids = ParentScopeService._require_ids(ctx, parent)
            ids_by_term[(field, parent)] = ids
            counts[parent] = len(ids)
        filters = [(field, frozenset(ids_by_term[(field, parent)])) for field, parent in terms]

        searchable = [t for t in terms if t[0] in keywords]
        if not searchable:
            return ZendeskScopePlan([skeleton], filters, counts, searchable=False)

        term = min(searchable, key=lambda t: len(ids_by_term[t]))
        kw = keywords[term[0]]
        budget = max_query_chars - len(skeleton) - 1
        chunks: List[List[str]] = []
        cur: List[str] = []
        used = 0
        for i in ids_by_term[term]:
            piece = f"{kw}:{i}"
            cost = len(piece) + 1
            if cost > budget:
                raise ParentScopeError(
                    "The query is too long to add migrated Ids to (Zendesk limits the search string). Shorten it."
                )
            if cur and (used + cost > budget or len(cur) >= ZD_MAX_TERMS_PER_STATEMENT):
                chunks.append(cur)
                cur, used = [], 0
            cur.append(piece)
            used += cost
        if cur:
            chunks.append(cur)

        if len(chunks) > MAX_SCOPE_QUERIES:
            return ZendeskScopePlan([skeleton], filters, counts, searchable=False)

        queries = [" ".join(p for p in (skeleton, " ".join(c)) if p) for c in chunks]
        return ZendeskScopePlan(queries, filters, counts, searchable=True)

    # ------------------------------------------------------------------ public API
    @staticmethod
    def expand(query: str, ctx: ScopeContext, chunk_size: int = DEFAULT_CHUNK_SIZE,
               obj_name: Optional[str] = None) -> Tuple[List[str], Optional[int], int]:
        """Returns (queries, overall_limit, parent_count). One query per combination of parent-Id chunks."""
        if ctx.source_crm in SEARCH_STYLE_CRMS:
            plan = ParentScopeService.plan_zendesk(query, ctx, obj_name or "")
            return plan.queries, None, sum(plan.counts.values())
        queries, limit, counts = ParentScopeService._expand_detail(query, ctx, chunk_size)
        return queries, limit, sum(counts.values())

    @staticmethod
    async def extract(
        source_migrator: Any, client: Any, creds: dict, obj_name: str, query: str, mappings: list,
        send_log: Callable[[str], Awaitable[None]], time_filter: Optional[dict], ctx: ScopeContext,
    ):
        """Drop-in for source_migrator.extract(); passes straight through when the query has no token."""
        if not ParentScopeService.has_scope(query):
            return await source_migrator.extract(client, creds, obj_name, query, mappings, send_log, time_filter)

        if ctx.source_crm in SEARCH_STYLE_CRMS:
            return await ParentScopeService._extract_zendesk(
                source_migrator, client, creds, obj_name, query, mappings, send_log, time_filter, ctx
            )

        queries, limit, counts = ParentScopeService._expand_detail(query, ctx)
        breakdown = " + ".join(f"{n} {p}" for p, n in counts.items())
        await send_log(
            f"[{obj_name}] Scoping to previously migrated parent record(s): {breakdown} "
            f"in {len(queries)} chunk(s)" + (f", overall limit {limit}." if limit else ".")
        )

        records: List[dict] = []
        used: List[str] = []
        seen_ids = set()
        for q in queries:
            remaining = None if limit is None else limit - len(records)
            if remaining is not None and remaining <= 0:
                break
            chunk_query = f"{q} LIMIT {remaining}" if remaining is not None else q
            result = await source_migrator.extract(client, creds, obj_name, chunk_query, mappings, send_log, time_filter)
            rows, query_used = result if isinstance(result, tuple) else (result, None)
            for row in rows:
                rid = record_id(row)
                if rid is not None:
                    if rid in seen_ids:
                        continue
                    seen_ids.add(rid)
                records.append(row)
            if query_used:
                used.append(query_used)

        if limit is not None:
            records = records[:limit]
        summary = used[0] + (f"  /* +{len(used) - 1} more chunk(s) */" if len(used) > 1 else "") if used else None
        return records, summary

    @staticmethod
    async def _extract_zendesk(
        source_migrator: Any, client: Any, creds: dict, obj_name: str, query: str, mappings: list,
        send_log: Callable[[str], Awaitable[None]], time_filter: Optional[dict], ctx: ScopeContext,
    ):
        plan = ParentScopeService.plan_zendesk(query, ctx, obj_name)
        breakdown = " + ".join(f"{n} {p}" for p, n in plan.counts.items())
        await send_log(
            f"[{obj_name}] Scoping to previously migrated parent record(s): {breakdown} in {len(plan.queries)} search(es)."
        )
        if not plan.searchable:
            await send_log(
                f"[{obj_name}] The scoped Ids are not sent as search keywords (no keyword for the field, or too many Ids), "
                f"so records are filtered after download. Add conditions (status:, created>...) or a date filter to limit it."
            )

        records: List[dict] = []
        seen_ids = set()
        dropped = 0
        why: Dict[str, int] = {}
        samples: Dict[str, Any] = {}
        for q in plan.queries:
            result = await source_migrator.extract(client, creds, obj_name, q, mappings, send_log, time_filter)
            rows = result[0] if isinstance(result, tuple) else result
            for row in rows:
                if not plan.keep(row):
                    dropped += 1
                    for f in plan.failed_fields(row):
                        why[f] = why.get(f, 0) + 1
                        samples.setdefault(f, row.get(f) if isinstance(row, dict) else None)
                    continue
                rid = record_id(row)
                if rid is not None:
                    if rid in seen_ids:
                        continue
                    seen_ids.add(rid)
                records.append(row)
        if dropped:
            detail = ", ".join(f"{f}: {n} (e.g. {samples[f]!r})" for f, n in why.items())
            await send_log(f"[{obj_name}] Ignored {dropped} record(s) whose scoped field is not a migrated parent -> {detail}.")
        await send_log(f"[{obj_name}] Scoped extraction: {len(records)} record(s).")
        summary = plan.queries[0] + (f"  /* +{len(plan.queries) - 1} more search(es) */" if len(plan.queries) > 1 else "")
        return records, summary

    @staticmethod
    def first_chunk_query(query: str, ctx: ScopeContext, obj_name: Optional[str] = None) -> str:
        """For previews: expand to the first chunk only (LIMIT is re-applied by the preview path)."""
        queries, limit, _ = ParentScopeService.expand(query, ctx, obj_name=obj_name)
        return f"{queries[0]} LIMIT {limit}" if limit else queries[0]

    @staticmethod
    def count_queries(query: str, ctx: ScopeContext, obj_name: Optional[str] = None) -> Tuple[List[str], Optional[int]]:
        queries, limit, _ = ParentScopeService.expand(query, ctx, obj_name=obj_name)
        return queries, limit