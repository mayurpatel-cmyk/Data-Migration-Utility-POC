"""
AI field mapping (source CRM / CSV  ->  target CRM), fully local (Ollama).

Pipeline per (source, target) pair
  1. Exact      : same normalized API name or label                      -> 1.00
  2. Concept    : both fields mean the same business thing (intent)      -> floor 0.90
                  ("jobtitle" [HubSpot] == "Title" [SF] == "Designation")
  3. Lexical    : token / character similarity of name + label           -> 0..1
  4. Semantic   : Ollama embeddings of an enriched description           -> 0..1
  5. Type       : compatibility matrix (a score multiplier, 0 = blocked) -> 0..1
  6. Picklist   : overlap of option values adds a bonus
  7. Roles      : billing/shipping/mailing/... mismatch is penalised
  8. LLM rerank : OPTIONAL (env OLLAMA_RERANK_MODEL) for ambiguous fields only

If Ollama is down the service degrades to steps 1-3,5-7 instead of failing.

Return shape stays backward compatible:
  {"mappings":[{sourceField,targetField,confidence, matchType, reason}],   <- auto-apply (>= AUTO_THRESHOLD)
   "suggestions":[{sourceField, options:[{targetField,confidence,reason}]}], <- ask the user
   "unmappedRequired":[{name,label}]}                                       <- required target fields nobody maps to
"""
import asyncio
import difflib
import json
import os
import re
from typing import Any, Dict, List, Optional, Set

import httpx
import numpy as np
from fastapi import HTTPException

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434/api")
EMBEDDING_MODEL = os.getenv("OLLAMA_EMBED_MODEL", "mxbai-embed-large")
RERANK_MODEL = os.getenv("OLLAMA_RERANK_MODEL", "")          # e.g. "qwen2.5:7b"; empty = LLM rerank off

AUTO_THRESHOLD = 0.75        # >= this: returned in "mappings"
SUGGEST_THRESHOLD = 0.55     # >= this: returned in "suggestions"
LLM_BAND = (0.45, 0.80)      # best score inside this band -> ask the LLM (if enabled)
LLM_MAX_CALLS = 25
EMBED_BATCH = 64

_EMBED_CACHE: Dict[str, List[float]] = {}
_EMBED_CACHE_MAX = 20000

# ====================================================================================
# 1. BUSINESS CONCEPTS (intent)  concept -> (plain-English gloss, [aliases])
#    Aliases are compared after normalisation (lowercase, letters+digits only), so
#    "Job_Title__c", "jobTitle" and "Job Title" are all "jobtitle".
#    Add a line here and every CRM pair benefits.
# ====================================================================================
_CONCEPTS: Dict[str, tuple] = {
    "first_name": ("first given name of a person", ["firstname", "fname", "givenname", "first"]),
    "last_name": ("last family surname of a person", ["lastname", "lname", "surname", "familyname", "last"]),
    "full_name": ("full name of a person", ["fullname", "contactname", "personname", "displayname", "customername", "requestername"]),
    "company_name": ("company account organization name", ["company", "companyname", "account", "accountname", "organization",
                                                           "organizationname", "orgname", "customer", "business", "businessname"]),
    "email": ("email address", ["email", "emailaddress", "mail", "primaryemail", "workemail", "requesteremail"]),
    "phone": ("telephone phone number", ["phone", "phonenumber", "telephone", "tel", "workphone", "businessphone", "primaryphone"]),
    "mobile": ("mobile cell phone number", ["mobile", "mobilephone", "cell", "cellphone", "mobilenumber"]),
    "fax": ("fax number", ["fax", "faxnumber"]),
    "website": ("website url web domain", ["website", "web", "url", "domain", "domainname", "companydomain", "homepage"]),
    "job_title": ("job title position role designation", ["title", "jobtitle", "position", "designation", "jobposition", "jobrole"]),
    "department": ("department division", ["department", "dept", "division"]),
    "description": ("description details notes summary", ["description", "details", "about", "summary", "body", "note", "notes", "comments"]),
    "subject": ("subject title headline of a case or ticket", ["subject", "casesubject", "tickettitle", "issue", "headline"]),
    "status": ("status condition of a record", ["status", "casestatus", "ticketstatus", "recordstatus"]),
    "priority": ("priority urgency severity", ["priority", "urgency", "severity"]),
    "record_type": ("type or category of the record", ["type", "recordtype", "category", "kind", "tickettype", "accounttype"]),
    "owner": ("record owner assigned user", ["owner", "ownerid", "hubspotownerid", "assignee", "assigneeid", "assignedto", "recordowner", "salesrep"]),
    "created_date": ("created date timestamp", ["createddate", "createdat", "createdate", "createdtime", "creationdate", "dateadded"]),
    "modified_date": ("last modified updated timestamp", ["lastmodifieddate", "updatedat", "modifiedtime", "lastmodified", "modifieddate", "updateddate", "lastupdated"]),
    "close_date": ("expected close date of a deal", ["closedate", "expectedclosedate", "closingdate", "expectedclose"]),
    "due_date": ("due date deadline", ["duedate", "dueat", "deadline", "targetdate"]),
    "amount": ("monetary amount deal value", ["amount", "dealamount", "value", "dealvalue", "totalamount", "price"]),
    "stage": ("pipeline stage of a deal", ["stage", "stagename", "dealstage", "pipelinestage", "salesstage"]),
    "probability": ("probability percent chance", ["probability", "winprobability", "dealprobability"]),
    "lead_source": ("lead source origin channel", ["leadsource", "source", "origin", "channel", "originalsource", "via"]),
    "industry": ("industry sector", ["industry", "sector", "vertical"]),
    "employees": ("number of employees headcount", ["numberofemployees", "employees", "numemployees", "noofemployees", "employeecount", "headcount"]),
    "annual_revenue": ("annual revenue", ["annualrevenue", "revenue", "yearlyrevenue"]),
    "street": ("street address line", ["street", "address", "addressline1", "street1", "address1", "streetaddress"]),
    "city": ("city town", ["city", "town"]),
    "state": ("state province region", ["state", "province", "region", "stateprovince", "statecode"]),
    "postal_code": ("postal zip code", ["postalcode", "zip", "zipcode", "postcode", "zippostalcode"]),
    "country": ("country nation", ["country", "countrycode", "nation"]),
    "external_id": ("external system identifier legacy id", ["externalid", "externalref", "legacyid", "sourceid", "oldid", "referenceid"]),
    "tags": ("tags labels", ["tags", "tag", "labels"]),
    "birthdate": ("date of birth", ["birthdate", "dateofbirth", "dob", "birthday"]),
    "salutation": ("salutation honorific", ["salutation", "honorific"]),
    "language": ("language locale", ["language", "locale", "preferredlanguage"]),
    "timezone": ("time zone", ["timezone", "tz"]),
    "active": ("active enabled flag", ["active", "isactive", "enabled"]),
    "lifecycle": ("lifecycle stage of a contact", ["lifecyclestage", "lifecycle", "leadstage"]),
    "lead_status": ("lead qualification status", ["leadstatus", "hsleadstatus"]),
    "contact_ref": ("linked contact or requester", ["contactid", "requesterid", "requester", "contact", "primarycontact"]),
    "account_ref": ("linked account or organization", ["accountid", "organizationid", "companyid", "parentaccount", "parentid"]),
}

_NOISE_TOKENS = {"hs", "c", "custom", "field", "fields", "zd"}
_ROLE_WORDS = {"billing", "shipping", "mailing", "other", "home", "work"}
_ORG_LIKE_OBJECTS = {"account", "accounts", "organization", "organizations", "company", "companies", "org"}


def _squash(s: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


_ALIAS_INDEX: Dict[str, Set[str]] = {}
for _concept, (_gloss, _aliases) in _CONCEPTS.items():
    for _a in _aliases + [_concept]:
        _ALIAS_INDEX.setdefault(_squash(_a), set()).add(_concept)

# Restricted / system targets that must never be auto-mapped (unchanged from the old service).
_RESTRICTED_TARGETS = {
    "id", "hs_object_id", "createddate", "lastmodifieddate", "createdbyid", "lastmodifiedbyid", "systemmodstamp",
    "hs_createdate", "hs_lastmodifieddate", "createdate", "archived", "created_at", "updated_at", "submitter_id",
    "created_time", "modified_time", "created_by", "modified_by", "$state", "$process_flow",
    "createdat", "updatedat", "updateddate", "deleted",
}

# ====================================================================================
# 2. TYPE FAMILIES + COMPATIBILITY (multiplier; 0 = never map)
# ====================================================================================
_FAMILY = {}
for _fam, _names in {
    "text": ["string", "text", "varchar", "singlelinetext", "char"],
    "longtext": ["textarea", "longtextarea", "html", "richtext", "multiline", "richtextarea", "bigtext"],
    "number": ["number", "integer", "int", "double", "float", "decimal", "currency", "percent", "numeric", "long"],
    "bool": ["boolean", "checkbox", "bool"],
    "date": ["date"],
    "datetime": ["datetime", "timestamp", "time"],
    "picklist": ["picklist", "enumeration", "dropdown", "tagger", "select", "radio", "combobox"],
    "multipicklist": ["multipicklist", "multiselect", "checkboxes"],
    "reference": ["reference", "lookup", "id", "masterdetail"],
    "email": ["email"], "phone": ["phone"], "url": ["url"],
}.items():
    for _n in _names:
        _FAMILY[_n] = _fam

_COMPAT = {
    ("text", "longtext"): 0.90, ("text", "email"): 0.90, ("text", "phone"): 0.90, ("text", "url"): 0.90,
    ("text", "picklist"): 0.80, ("text", "number"): 0.45, ("text", "reference"): 0.60, ("text", "date"): 0.40,
    ("text", "datetime"): 0.40, ("text", "multipicklist"): 0.60, ("text", "bool"): 0.30,
    ("longtext", "email"): 0.60, ("longtext", "picklist"): 0.55, ("longtext", "multipicklist"): 0.55,
    ("email", "phone"): 0.0, ("email", "url"): 0.30, ("phone", "url"): 0.0,
    ("date", "datetime"): 0.90, ("picklist", "multipicklist"): 0.75, ("picklist", "bool"): 0.50,
    ("picklist", "reference"): 0.30, ("number", "reference"): 0.30,
}


def _family(t: Any) -> str:
    return _FAMILY.get(str(t or "string").strip().lower(), "text")


def type_compat(a: Any, b: Any) -> float:
    fa, fb = _family(a), _family(b)
    if fa == fb:
        return 1.0
    return _COMPAT.get((fa, fb), _COMPAT.get((fb, fa), 0.0))


# ====================================================================================
# 3. FIELD PROFILE (everything we know about one field, computed once)
# ====================================================================================
def _tokens(s: Any) -> List[str]:
    s = re.sub(r"^(custom_field|user_field|organization_field)_", "", str(s or ""))
    s = re.sub(r"__(c|r|x)$", "", s, flags=re.I)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    toks = [t for t in re.split(r"[^a-zA-Z0-9]+", s.lower()) if t]
    return [t for t in toks if not t.isdigit() and t not in _NOISE_TOKENS]


def _concepts_for(name_toks: List[str], label_toks: List[str], obj: str) -> Set[str]:
    found: Set[str] = set()
    for toks in (name_toks, label_toks):
        if not toks:
            continue
        keys = {_squash("".join(toks)), _squash("".join(t for t in toks if t not in _ROLE_WORDS))}
        for k in keys:
            found |= _ALIAS_INDEX.get(k, set())
        # the bare word "name" on an account / organization / company object is the company name
        if keys & {"name"} and (obj or "").lower() in _ORG_LIKE_OBJECTS:
            found.add("company_name")
    return found


def _profile(field: Dict[str, Any], obj: str = "", crm: str = "") -> Dict[str, Any]:
    name = str(field.get("name") or "")
    label = str(field.get("label") or "")
    ntoks, ltoks = _tokens(name), _tokens(label)
    concepts = _concepts_for(ntoks, ltoks, obj)
    roles = (set(ntoks) | set(ltoks)) & _ROLE_WORDS
    options = {_squash(o) for o in (field.get("picklistValues") or []) if _squash(o)}

    # Enriched text for the embedding model: identical meaning -> identical wording on both sides
    parts = []
    if label and _squash(label) != _squash(name):
        parts.append(" ".join(ltoks))
    parts.append(" ".join(ntoks))
    parts += [_CONCEPTS[c][0] for c in sorted(concepts)]
    parts.append(f"type {_family(field.get('type'))}")
    if obj:
        parts.append(f"object {obj.lower()}")
    if options:
        parts.append("options " + " ".join(sorted(str(o) for o in (field.get("picklistValues") or []))[:8]).lower())
    desc = re.sub(r"[^a-zA-Z0-9\s]", " ", str(field.get("description") or "")).lower().strip()[:80]
    if desc:
        parts.append(desc)
    text = ". ".join(p for p in parts if p).strip()

    return {
        "field": field, "name": name, "label": label or name, "ntoks": ntoks, "ltoks": ltoks,
        "keys": {k for k in (_squash(name), _squash(label)) if k},
        "concepts": concepts, "roles": roles, "options": options,
        "type": field.get("type", "string"), "text": text,
    }


# ====================================================================================
# 4. PAIR SCORING
# ====================================================================================
def _lex(a: List[str], b: List[str]) -> float:
    if not a or not b:
        return 0.0
    sa, sb = "".join(a), "".join(b)
    seq = difflib.SequenceMatcher(None, sa, sb).ratio()
    jac = len(set(a) & set(b)) / len(set(a) | set(b))
    return max(seq, jac)


def _lexical(sp: Dict[str, Any], tp: Dict[str, Any]) -> float:
    return max(_lex(x, y) for x in (sp["ntoks"], sp["ltoks"]) for y in (tp["ntoks"], tp["ltoks"]))


def _score_pair(sp: Dict[str, Any], tp: Dict[str, Any], cos: Optional[float]) -> Optional[Dict[str, Any]]:
    compat = type_compat(sp["type"], tp["type"])
    if compat == 0.0:
        return None

    role_penalty = 0.6 if (sp["roles"] and tp["roles"] and not (sp["roles"] & tp["roles"])) else 1.0
    lex = _lexical(sp, tp)
    shared = sp["concepts"] & tp["concepts"]

    # (1) exact name / label
    if sp["keys"] & tp["keys"]:
        return {"score": round(min(1.0, 1.0 * compat * role_penalty), 3), "matchType": "exact",
                "reason": "Same field name/label"}

    # (4) semantic, rescaled: mxbai cosine for related text sits in ~0.55-0.95
    emb = None if cos is None else max(0.0, min(1.0, (cos - 0.55) / 0.40))
    con = 1.0 if shared else 0.0
    w = {"emb": 0.40, "lex": 0.25, "con": 0.35} if emb is not None else {"lex": 0.45, "con": 0.55}
    base = w["lex"] * lex + w["con"] * con + (w["emb"] * emb if emb is not None else 0.0)

    # (6) picklist options overlap
    bonus = 0.0
    if sp["options"] and tp["options"]:
        bonus = 0.15 * len(sp["options"] & tp["options"]) / len(sp["options"] | tp["options"])

    score = (base + bonus) * compat * role_penalty
    match_type, reason = "semantic", "Similar name/meaning"

    # (2) concept = same intent -> floor
    if shared and compat >= 0.80:
        floor = 0.90 * compat * role_penalty
        if floor > score:
            score, match_type = floor, "concept"
        else:
            match_type = "concept"
        reason = "Same business meaning: " + ", ".join(sorted(shared)).replace("_", " ")
    elif bonus > 0.05:
        reason = "Similar name and overlapping picklist values"

    return {"score": round(min(score, 0.99), 3), "matchType": match_type, "reason": reason}


# ====================================================================================
# 5. OLLAMA (embeddings + optional LLM rerank)
# ====================================================================================
class LocalAiService:
    @staticmethod
    async def get_embeddings(texts: List[str]) -> List[List[float]]:
        """Batched embeddings. Raises HTTPException (kept for backward compatibility)."""
        if not texts:
            return []
        out: List[List[float]] = []
        async with httpx.AsyncClient(timeout=None, trust_env=False) as client:
            for i in range(0, len(texts), EMBED_BATCH):
                try:
                    r = await client.post(f"{OLLAMA_BASE_URL}/embed", json={"model": EMBEDDING_MODEL, "input": texts[i:i + EMBED_BATCH]})
                except httpx.RequestError:
                    raise HTTPException(status_code=503, detail="Cannot reach Ollama embedding service.")
                if r.status_code != 200:
                    raise HTTPException(status_code=500, detail=f"Ollama Embed Error: {r.text}")
                out.extend(r.json().get("embeddings", []))
        return out

    @staticmethod
    async def _cached_embeddings(texts: List[str]) -> List[List[float]]:
        missing = list(dict.fromkeys(t for t in texts if f"{EMBEDDING_MODEL}|{t}" not in _EMBED_CACHE))
        if missing:
            vecs = await LocalAiService.get_embeddings(missing)
            if len(_EMBED_CACHE) > _EMBED_CACHE_MAX:
                _EMBED_CACHE.clear()
            for t, v in zip(missing, vecs):
                _EMBED_CACHE[f"{EMBEDDING_MODEL}|{t}"] = v
        return [_EMBED_CACHE[f"{EMBEDDING_MODEL}|{t}"] for t in texts]

    @staticmethod
    async def _cosine_matrix(src_texts: List[str], tgt_texts: List[str]) -> Optional[np.ndarray]:
        """None when Ollama is unavailable -> caller falls back to lexical + concept scoring."""
        try:
            s = np.array(await LocalAiService._cached_embeddings(src_texts), dtype=float)
            t = np.array(await LocalAiService._cached_embeddings(tgt_texts), dtype=float)
            if s.ndim != 2 or t.ndim != 2 or len(s) != len(src_texts) or len(t) != len(tgt_texts):
                return None
        except HTTPException:
            return None
        s /= np.where(np.linalg.norm(s, axis=1, keepdims=True) == 0, 1, np.linalg.norm(s, axis=1, keepdims=True))
        t /= np.where(np.linalg.norm(t, axis=1, keepdims=True) == 0, 1, np.linalg.norm(t, axis=1, keepdims=True))
        return s @ t.T

    @staticmethod
    async def _llm_pick(sp: Dict[str, Any], cands: List[Dict[str, Any]], ctx: Dict[str, str]) -> Optional[Dict[str, Any]]:
        """Ask a local LLM which candidate (if any) carries the same migration intent. None on any problem."""
        lines = [f'{i}. name="{c["tp"]["name"]}" label="{c["tp"]["label"]}" type={c["tp"]["type"]}'
                 + (f' options={sorted(c["tp"]["field"].get("picklistValues") or [])[:6]}' if c["tp"]["field"].get("picklistValues") else "")
                 for i, c in enumerate(cands)]
        f = sp["field"]
        prompt = (
            f"You map fields for a CRM data migration from {ctx.get('src_crm') or 'source'} {ctx.get('src_obj')} "
            f"to {ctx.get('tgt_crm') or 'target'} {ctx.get('tgt_obj')}.\n"
            f'SOURCE FIELD: name="{sp["name"]}" label="{sp["label"]}" type={sp["type"]} description="{str(f.get("description") or "")[:120]}"\n'
            "TARGET CANDIDATES:\n" + "\n".join(lines) + "\n"
            'Pick the candidate that stores the same information. If none does, answer -1. Do not guess.\n'
            'Reply ONLY JSON: {"index": <int>, "reason": "<max 12 words>"}'
        )
        try:
            async with httpx.AsyncClient(timeout=60.0, trust_env=False) as client:
                r = await client.post(f"{OLLAMA_BASE_URL}/chat", json={
                    "model": RERANK_MODEL, "stream": False, "format": "json",
                    "options": {"temperature": 0}, "messages": [{"role": "user", "content": prompt}]})
            if r.status_code != 200:
                return None
            data = json.loads(r.json()["message"]["content"])
            idx = int(data.get("index", -1))
            return {"index": idx, "reason": str(data.get("reason", ""))[:120]} if 0 <= idx < len(cands) else None
        except Exception:
            return None

    # kept so other modules that import it keep working
    @staticmethod
    def prep_text(field: Dict[str, Any]) -> str:
        return _profile(field)["text"] if isinstance(field, dict) else ""

    # ================================================================================
    # MAIN ENTRY
    # ================================================================================
    @staticmethod
    async def generate_mapping(
        source_fields: List[Dict[str, Any]],
        target_fields: List[Dict[str, Any]],
        source_crm: str = "", target_crm: str = "",
        source_object: str = "", target_object: str = "",
    ) -> dict:
        if not source_fields or not target_fields:
            return {"mappings": [], "suggestions": [], "unmappedRequired": []}

        targets = [f for f in target_fields
                   if str(f.get("name", "")).lower() not in _RESTRICTED_TARGETS and f.get("createable") is not False]
        if not targets:
            return {"mappings": [], "suggestions": [], "unmappedRequired": []}

        sp = [_profile(f, source_object, source_crm) for f in source_fields]
        tp = [_profile(f, target_object, target_crm) for f in targets]
        cos = await LocalAiService._cosine_matrix([p["text"] for p in sp], [p["text"] for p in tp])

        # candidates per source, best first
        cands: List[List[Dict[str, Any]]] = []
        for i, s in enumerate(sp):
            row = []
            for j, t in enumerate(tp):
                r = _score_pair(s, t, None if cos is None else float(cos[i][j]))
                if r and r["score"] >= SUGGEST_THRESHOLD - 0.15:
                    row.append({"j": j, "tp": t, **r})
            row.sort(key=lambda c: c["score"], reverse=True)
            cands.append(row[:5])

        # optional LLM intent check for ambiguous fields
        if RERANK_MODEL:
            ctx = {"src_crm": source_crm, "tgt_crm": target_crm, "src_obj": source_object, "tgt_obj": target_object}
            todo = [i for i, row in enumerate(cands) if row and LLM_BAND[0] <= row[0]["score"] < LLM_BAND[1]][:LLM_MAX_CALLS]
            sem = asyncio.Semaphore(4)

            async def ask(i: int):
                async with sem:
                    return i, await LocalAiService._llm_pick(sp[i], cands[i], ctx)

            for i, pick in await asyncio.gather(*(ask(i) for i in todo)):
                if pick:
                    chosen = cands[i][pick["index"]]
                    chosen.update(score=max(chosen["score"], 0.80), matchType="ai_intent", reason=pick["reason"] or "AI intent match")
                    cands[i].sort(key=lambda c: c["score"], reverse=True)

        # one-to-one assignment, highest confidence first
        flat = [(c["score"], i, c) for i, row in enumerate(cands) for c in row]
        flat.sort(key=lambda x: x[0], reverse=True)
        used_src: Set[int] = set()
        used_tgt: Set[int] = set()
        mappings = []
        for score, i, c in flat:
            if score < AUTO_THRESHOLD:
                break
            if i in used_src or c["j"] in used_tgt:
                continue
            used_src.add(i)
            used_tgt.add(c["j"])
            mappings.append({
                "sourceField": sp[i]["field"].get("name"), "targetField": c["tp"]["field"].get("name"),
                "confidence": round(score, 2), "matchType": c["matchType"], "reason": c["reason"],
            })

        suggestions = []
        for i, row in enumerate(cands):
            if i in used_src:
                continue
            opts = [{"targetField": c["tp"]["field"].get("name"), "confidence": round(c["score"], 2), "reason": c["reason"]}
                    for c in row if c["j"] not in used_tgt and c["score"] >= SUGGEST_THRESHOLD][:3]
            if opts:
                suggestions.append({"sourceField": sp[i]["field"].get("name"), "options": opts})

        unmapped_required = [{"name": t["name"], "label": t["label"]}
                             for j, t in enumerate(tp) if t["field"].get("isRequired") and j not in used_tgt]

        return {"mappings": mappings, "suggestions": suggestions, "unmappedRequired": unmapped_required}