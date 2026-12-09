import os
import base64
import hashlib
import urllib
import urllib.parse
import secrets
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
import httpx
from app.api.dependencies.auth import get_current_user
from app.services.crm_service import CrmService
from app.utils.config import supabase
from app.services.zendesk_common import normalize_subdomain
from app.services.oauth_state_store import consume_oauth_state, create_oauth_state

router = APIRouter()

FASTAPI_BACKEND_URL = os.getenv("FASTAPI_BACKEND_URL", "http://localhost:8000").rstrip("/")
ANGULAR_FRONTEND_URL = os.getenv("ANGULAR_FRONTEND_URL", "http://localhost:4200").rstrip("/")

SF_CLIENT_ID = os.getenv("SF_CLIENT_ID")
SF_CLIENT_SECRET = os.getenv("SF_CLIENT_SECRET")
SF_REDIRECT_URI = f"{FASTAPI_BACKEND_URL}/api/crm/auth/salesforce/callback"

ZOHO_CLIENT_ID = os.getenv("ZOHO_CLIENT_ID", "").strip()
ZOHO_CLIENT_SECRET = os.getenv("ZOHO_CLIENT_SECRET", "").strip()
ZOHO_REDIRECT_URI = f"{FASTAPI_BACKEND_URL}/api/crm/auth/zoho/callback"

ZD_CLIENT_ID = os.getenv("ZD_CLIENT_ID", "").strip()
ZD_CLIENT_SECRET = os.getenv("ZD_CLIENT_SECRET", "").strip()
ZD_REDIRECT_URI = f"{FASTAPI_BACKEND_URL}/api/crm/auth/zendesk/callback"
# Zendesk OAuth tokens expire; ask for a refresh token so the session can be renewed silently.
ZD_ACCESS_TOKEN_TTL = int(os.getenv("ZD_ACCESS_TOKEN_TTL", "7200"))              # allowed: 300 - 172800 s
ZD_REFRESH_TOKEN_TTL = int(os.getenv("ZD_REFRESH_TOKEN_TTL", "2592000"))         # allowed: 604800 - 7776000 s

ZOHO_REGIONS = {
    "us": "https://accounts.zoho.com",
    "in": "https://accounts.zoho.in",
    "eu": "https://accounts.zoho.eu",
    "au": "https://accounts.zoho.com.au",
    "jp": "https://accounts.zoho.jp",
    "ca": "https://accounts.zohocloud.ca",
    "sa": "https://accounts.zoho.sa",
    "uk": "https://accounts.zoho.uk",
    "cn": "https://accounts.zoho.com.cn"
}


def _new_oauth_state(provider: str, side: str, user_id: str, **context) -> str:
    try:
        return create_oauth_state(provider, str(user_id), side, context)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# =========================================================
# 1. SALESFORCE ROUTING
# =========================================================
@router.get("/auth/salesforce/login")
def get_salesforce_url(side: str, environment: str = "production", current_user = Depends(get_current_user)):
    environment = environment.lower()
    if environment not in ("production", "sandbox"):
        raise HTTPException(status_code=400, detail="Environment must be 'production' or 'sandbox'.")
    domain = "test.salesforce.com" if environment.lower() == "sandbox" else "login.salesforce.com"
    
    code_verifier = secrets.token_urlsafe(64)
    sha256_hash = hashlib.sha256(code_verifier.encode('ascii')).digest()
    code_challenge = base64.urlsafe_b64encode(sha256_hash).decode('ascii').rstrip('=')
    
    oauth_state = _new_oauth_state(
        "salesforce",
        side,
        current_user.id,
        environment=environment,
        code_verifier=code_verifier,
    )
    
    params = {
        "response_type": "code",
        "client_id": SF_CLIENT_ID,
        "redirect_uri": SF_REDIRECT_URI,
        "scope": "api refresh_token offline_access",
        "state": oauth_state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "prompt": "login consent"
    }
    
    auth_url = f"https://{domain}/services/oauth2/authorize?{urllib.parse.urlencode(params)}"
    return {"url": auth_url}

@router.get("/auth/salesforce/callback")
async def salesforce_callback(code: str = None, state: str = None, error: str = None):
    state_data = consume_oauth_state(state or "", "salesforce")
    if not state_data or error or not code:
        return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=error")

    side = state_data["side"]
    user_id = state_data["user_id"]
    environment = state_data["environment"]
    code_verifier = state_data["code_verifier"]
    domain = "test.salesforce.com" if environment == "sandbox" else "login.salesforce.com"
    token_url = f"https://{domain}/services/oauth2/token"

    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": SF_CLIENT_ID,
        "client_secret": SF_CLIENT_SECRET,
        "redirect_uri": SF_REDIRECT_URI,
        "code_verifier": code_verifier
    }

    async with httpx.AsyncClient() as client:
        response = await client.post(token_url, data=payload)
        if response.status_code != 200:
            return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=error")
            
        token_data = response.json()

    try:
        supabase.table("crm_connections").delete().eq("user_id", user_id).eq("connection_role", side).execute()
        
        supabase.table("crm_connections").insert({
            "user_id": user_id,
            "crm_type": "salesforce",
            "connection_role": side,
            "access_token": token_data.get("access_token"),
            "refresh_token": token_data.get("refresh_token", ""),
            "instance_url": token_data.get("instance_url", ""),
            "environment": environment
        }).execute()
    except Exception:
        return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=error")

    return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=success&side={side}&crm=salesforce")

# =========================================================
# 2. ZOHO ROUTING 
# =========================================================
@router.get("/auth/zoho/login")
def get_zoho_url(side: str, region: str = "IN", current_user = Depends(get_current_user)):
    region = (region or "us").lower()
    if region not in ZOHO_REGIONS:
        raise HTTPException(status_code=400, detail="Unsupported Zoho region.")
    custom_state = _new_oauth_state("zoho", side, current_user.id, region=region)

    scopes = [
        "ZohoCRM.modules.ALL", 
        "ZohoCRM.bulk.READ", 
        "ZohoCRM.settings.FIELDS.READ",
        "ZohoCRM.settings.modules.READ",
        "ZohoCRM.settings.ALL",
        "ZohoCRM.coql.READ"
    ]
    
    params = {
        "scope": ",".join(scopes),
        "client_id": ZOHO_CLIENT_ID,
        "response_type": "code",
        "access_type": "offline",
        "redirect_uri": ZOHO_REDIRECT_URI,
        "prompt": "consent", 
        "state": custom_state
    }
    
    accounts_base = ZOHO_REGIONS[region]
    auth_url = f"{accounts_base}/oauth/v2/auth?{urllib.parse.urlencode(params)}"
    return {"url": auth_url}

@router.get("/auth/zoho/callback")
async def zoho_callback(code: str = None, state: str = None, error: str = None):
    state_data = consume_oauth_state(state or "", "zoho")
    if not state_data or error or not code:
        return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=error")

    side = state_data["side"]
    user_id = state_data["user_id"]
    reg_key = state_data["region"]
    accounts_server = ZOHO_REGIONS[reg_key]
    
    async with httpx.AsyncClient() as client:
        response = await client.post(f"{accounts_server}/oauth/v2/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": ZOHO_CLIENT_ID,
            "client_secret": ZOHO_CLIENT_SECRET,
            "redirect_uri": ZOHO_REDIRECT_URI
        })
        if response.status_code != 200:
            return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=error")
            
        token_data = response.json()

    try:
        supabase.table("crm_connections").delete().eq("user_id", user_id).eq("connection_role", side).execute()
        
        supabase.table("crm_connections").insert({
            "user_id": user_id,
            "crm_type": "zoho",
            "connection_role": side,
            "access_token": token_data.get("access_token"),
            "refresh_token": token_data.get("refresh_token", ""),
            "api_domain": token_data.get("api_domain", "https://www.zohoapis.com"),
            "accounts_server": accounts_server,
            "region": reg_key
        }).execute()
    except Exception:
        return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=error")

    return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=success&side={side}&crm=zoho")

# =========================================================
# 3. ZENDESK ROUTING
# =========================================================
@router.get("/auth/zendesk/login")
def get_zendesk_url(side: str, subdomain: str, current_user = Depends(get_current_user)):
    try:
        subdomain = normalize_subdomain(subdomain)
    except ValueError:
        raise HTTPException(status_code=400, detail="Enter your Zendesk subdomain (the 'acme' in acme.zendesk.com).")

    custom_state = _new_oauth_state("zendesk", side, current_user.id, subdomain=subdomain)
    
    params = {
        "response_type": "code",
        "client_id": ZD_CLIENT_ID,
        "redirect_uri": ZD_REDIRECT_URI,
        "scope": "read write",
        "state": custom_state
    }
    
    auth_url = f"https://{subdomain}.zendesk.com/oauth/authorizations/new?{urllib.parse.urlencode(params)}"
    
    return {"url": auth_url}

@router.get("/auth/zendesk/callback")
async def zendesk_callback(code: str = None, state: str = None, error: str = None):
    state_data = consume_oauth_state(state or "", "zendesk")
    if not state_data or error or not code:
        return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=error")

    side = state_data["side"]
    user_id = state_data["user_id"]
    try:
        subdomain = normalize_subdomain(state_data["subdomain"])
    except ValueError:
        return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=error")

    async with httpx.AsyncClient() as client:
        response = await client.post(f"https://{subdomain}.zendesk.com/oauth/tokens", json={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": ZD_CLIENT_ID,
            "client_secret": ZD_CLIENT_SECRET,
            "redirect_uri": ZD_REDIRECT_URI,
            "scope": "read write",
            "expires_in": ZD_ACCESS_TOKEN_TTL,
            "refresh_token_expires_in": ZD_REFRESH_TOKEN_TTL,
        })
        if response.status_code != 200:
            return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=error")
            
        token_data = response.json()

    try:
        supabase.table("crm_connections").delete().eq("user_id", user_id).eq("connection_role", side).execute()
        
        supabase.table("crm_connections").insert({
            "user_id": user_id,
            "crm_type": "zendesk",
            "connection_role": side,
            "access_token": token_data.get("access_token"),
            "refresh_token": token_data.get("refresh_token", ""),
            "subdomain": subdomain
        }).execute()
    except Exception:
        return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=error")

    return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=success&side={side}&crm=zendesk")
# =========================================================
# HUBSPOT OAUTH FLOW
# =========================================================
HS_DEFAULT_OPTIONAL_SCOPES = (
    "files files.ui_hidden.read crm.objects.owners.read "
    "crm.schemas.contacts.read crm.schemas.companies.read crm.schemas.deals.read crm.schemas.tickets.read "
    "crm.schemas.contacts.write crm.schemas.companies.write crm.schemas.deals.write crm.schemas.tickets.write "
    "crm.objects.custom.read crm.objects.custom.write"
)


@router.get("/auth/hubspot/login")
def get_hubspot_url(side: str, current_user = Depends(get_current_user)):
    import urllib.parse

    HS_CLIENT_ID = os.getenv("HS_CLIENT_ID", "").strip()
    HS_REDIRECT_URI = os.getenv("HS_REDIRECT_URI", f"{FASTAPI_BACKEND_URL}/api/crm/auth/hubspot/callback")

    custom_state = _new_oauth_state("hubspot", side, current_user.id)

    scopes = "crm.objects.contacts.read crm.objects.contacts.write crm.objects.companies.read crm.objects.companies.write crm.objects.deals.read crm.objects.deals.write tickets"
    params = {
        "client_id": HS_CLIENT_ID,
        "redirect_uri": HS_REDIRECT_URI,
        "scope": scopes,
        "state": custom_state
    }
    optional_scopes = os.getenv("HS_OPTIONAL_SCOPES", HS_DEFAULT_OPTIONAL_SCOPES).strip()
    if optional_scopes:
        params["optional_scope"] = optional_scopes

    auth_url = f"https://app.hubspot.com/oauth/authorize?{urllib.parse.urlencode(params)}"
    return {"url": auth_url}

@router.get("/auth/hubspot/callback")
async def hubspot_callback(code: str = None, state: str = None, error: str = None):
    state_data = consume_oauth_state(state or "", "hubspot")
    if not state_data or error or not code:
        return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=error")
    side = state_data["side"]
    user_id = state_data["user_id"]

    HS_CLIENT_ID = os.getenv("HS_CLIENT_ID", "").strip()
    HS_CLIENT_SECRET = os.getenv("HS_CLIENT_SECRET", "").strip()
    HS_REDIRECT_URI = os.getenv("HS_REDIRECT_URI", f"{FASTAPI_BACKEND_URL}/api/crm/auth/hubspot/callback")

    async with httpx.AsyncClient() as client:
        response = await client.post("https://api.hubapi.com/oauth/v1/token", data={
            "grant_type": "authorization_code",
            "client_id": HS_CLIENT_ID,
            "client_secret": HS_CLIENT_SECRET,
            "redirect_uri": HS_REDIRECT_URI,
            "code": code
        })
        if response.status_code != 200:
            errorBody = response.text
            print(f"HubSpot token error ({response.status_code}): {errorBody}")
            return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=error")

        token_data = response.json()

    # The portal id is the stable identity of this HubSpot account (api.hubapi.com is shared by every portal).
    portal_id = None
    try:
        async with httpx.AsyncClient(timeout=10.0) as id_client:
            info = await id_client.get(f"https://api.hubapi.com/oauth/v1/access-tokens/{token_data.get('access_token')}")
            if info.status_code == 200:
                portal_id = str(info.json().get("hub_id") or "") or None
    except Exception:
        portal_id = None

    try:
        supabase.table("crm_connections").delete().eq("user_id", user_id).eq("connection_role", side).execute()

        row = {
            "user_id": user_id,
            "crm_type": "hubspot",
            "connection_role": side,
            "access_token": token_data.get("access_token"),
            "refresh_token": token_data.get("refresh_token", ""),
            "api_domain": "https://api.hubapi.com"
        }
        try:
            # `portal_id` is an optional column (org_identity.py reads it); databases without it keep working
            supabase.table("crm_connections").insert({**row, "portal_id": portal_id} if portal_id else row).execute()
        except Exception:
            if not portal_id:
                raise
            supabase.table("crm_connections").insert(row).execute()
    except Exception as e:
        print(f"Hubspot DB Insert Error: {e}")
        return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=error")

    return RedirectResponse(url=f"{ANGULAR_FRONTEND_URL}/connection?status=success&side={side}&crm=hubspot")

# =========================================================
# CORE CONNECTIONS MANAGEMENT
# =========================================================
@router.get("/connections")
async def get_connections(current_user = Depends(get_current_user)):
    return await CrmService.get_connections_with_status(current_user.id)

@router.delete("/connections/{side}")
def disconnect_crm(side: str, current_user = Depends(get_current_user)):
    if side not in ("source", "target"):
        raise HTTPException(status_code=400, detail="side must be 'source' or 'target'.")
    CrmService.delete_connection(current_user.id, side)
    return {"success": True}