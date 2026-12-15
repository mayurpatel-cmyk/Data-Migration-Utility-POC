import dataclasses
import os

import certifi
import httpx
from dotenv import load_dotenv
from supabase import create_client, Client

try:  # location differs between supabase-py releases
    from supabase import ClientOptions
except ImportError:  # pragma: no cover
    try:
        from supabase.lib.client_options import ClientOptions
    except ImportError:
        ClientOptions = None

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
SSL_VERIFY = os.getenv("SUPABASE_SSL_VERIFY", "true").lower() not in ("false", "0", "no")

# Network tuning. Defaults are generous enough for slow / filtered networks; override per environment.
DB_TIMEOUT = float(os.getenv("SUPABASE_DB_TIMEOUT", "30"))
STORAGE_TIMEOUT = float(os.getenv("SUPABASE_STORAGE_TIMEOUT", "180"))
# Some networks mangle HTTP/2 (resets, stalled streams). Set SUPABASE_FORCE_HTTP1=true to test / fix that.
FORCE_HTTP1 = os.getenv("SUPABASE_FORCE_HTTP1", "false").lower() in ("true", "1", "yes")

if not SUPABASE_URL or not SUPABASE_KEY:
    raise ValueError("Supabase credentials not found in environment variables.")

if SSL_VERIFY:
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
else:
    if os.getenv("ENVIRONMENT", "development").lower() not in ("local", "development", "dev"):
        raise RuntimeError(
            "SUPABASE_SSL_VERIFY=false is set but ENVIRONMENT is not local/development. "
            "Refusing to disable TLS verification outside local dev."
        )
    os.environ["PYTHONHTTPSVERIFY"] = "0"
    os.environ["CURL_CA_BUNDLE"] = ""
    os.environ["SSL_CERT_FILE"] = ""


def _client_options():
    """Fresh options per client. NEVER share one httpx client between clients: the per-user scoped clients set an
    Authorization header on their session, which would otherwise leak one user's JWT into every other client."""
    if ClientOptions is None or not dataclasses.is_dataclass(ClientOptions):
        return None
    names = {f.name for f in dataclasses.fields(ClientOptions)}
    kwargs = {}
    if "postgrest_client_timeout" in names:
        kwargs["postgrest_client_timeout"] = DB_TIMEOUT
    if "storage_client_timeout" in names:
        kwargs["storage_client_timeout"] = STORAGE_TIMEOUT
    if FORCE_HTTP1 and "httpx_client" in names:
        kwargs["httpx_client"] = httpx.Client(
            http2=False,
            verify=SSL_VERIFY and certifi.where(),
            timeout=httpx.Timeout(STORAGE_TIMEOUT, connect=15.0),
        )
    return ClientOptions(**kwargs) if kwargs else None


def make_client() -> Client:
    options = _client_options()
    return create_client(SUPABASE_URL, SUPABASE_KEY, options=options) if options else create_client(SUPABASE_URL, SUPABASE_KEY)


supabase: Client = make_client()