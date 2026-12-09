"""Settings shared by both companies. Every value can be overridden with an environment variable
or a line in the .env file at the project root."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    """Tiny .env reader so the project needs no extra package."""
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


DATA_DIR = Path(env("DATA_DIR", str(ROOT / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)

# Optional Postgres backend. Unset = SQLite files in DATA_DIR (the default). Example, without a password
# (libpq reads PGPASSWORD): postgresql://postgres@localhost:5432/a2a. Each company gets its own schema.
DB_URL = env("DB_URL", "").strip()
DB_POOL_MAX = int(env("DB_POOL_MAX", "4"))
DB_SCHEMA_PREFIX = env("DB_SCHEMA_PREFIX", "")  # lets test runs use throwaway schemas next to real ones


def company_db(company: str) -> str:
    """Where a company's records live: its own SQLite file, or its own schema in the Postgres database."""
    if DB_URL:
        return f"{DB_URL}{'&' if '?' in DB_URL else '?'}schema={DB_SCHEMA_PREFIX}{company}"
    return str(DATA_DIR / f"{company}.db")

# Where each company's agent listens, and the address the other company uses to reach it.
BUYER_HOST = env("BUYER_HOST", "127.0.0.1")
BUYER_PORT = int(env("BUYER_PORT", "8001"))
BUYER_URL = env("BUYER_URL", f"http://127.0.0.1:{BUYER_PORT}")

SUPPLIER_HOST = env("SUPPLIER_HOST", "127.0.0.1")
SUPPLIER_PORT = int(env("SUPPLIER_PORT", "8002"))
SUPPLIER_URL = env("SUPPLIER_URL", f"http://127.0.0.1:{SUPPLIER_PORT}")

# Partner keys: each company gives the other a key to call its A2A endpoint.
DEMO_BUYER_KEY = "buyer-demo-key-change-me"
DEMO_SUPPLIER_KEY = "supplier-demo-key-change-me"
BUYER_PARTNER_KEY = env("BUYER_PARTNER_KEY", DEMO_BUYER_KEY)            # supplier uses this to call buyer
SUPPLIER_PARTNER_KEY = env("SUPPLIER_PARTNER_KEY", DEMO_SUPPLIER_KEY)   # buyer uses this to call supplier
# The demo keys are accepted only while an agent listens on this machine alone (127.0.0.1).
# Set ALLOW_DEMO_KEYS=true to override that for a throwaway setup; never for a shared one.
ALLOW_DEMO_KEYS = env("ALLOW_DEMO_KEYS", "false").lower() == "true"

# People who may use the /ops endpoints (dashboard, approvals): "name:token,name:token".
# When set, every /ops call needs "Authorization: Bearer <token>", and an approval is recorded
# under the name that owns the token, never a name sent in the request body.
# When empty, /ops is open: allowed only while the agent listens on 127.0.0.1.
OPS_USERS = {
    name.strip(): token.strip()
    for name, _, token in (pair.partition(":") for pair in env("OPS_USERS").split(",") if pair.strip())
    if name.strip() and token.strip()
}
# The token the dashboard and scripts send to /ops (one of the OPS_USERS tokens).
OPS_TOKEN = env("OPS_TOKEN")
# Demo-only controls (/ops/reset, /ops/offline). Turn off for anything shared.
DEMO_MODE = env("DEMO_MODE", "true").lower() == "true"

LOG_FORMAT = env("LOG_FORMAT", "text")  # "json" for one JSON object per line (log pipelines, Docker)

# Buyer's approval policy.
AUTO_APPROVE_LIMIT = float(env("AUTO_APPROVE_LIMIT", "10000"))  # INR: credits above this need a person
MAX_ROUNDS = int(env("MAX_ROUNDS", "3"))                          # negotiation rounds before escalation
PRICE_TOLERANCE = float(env("PRICE_TOLERANCE", "0.5"))            # INR per unit treated as rounding

# Optional LLMs (free tiers). Without keys, notes are written from templates.
GEMINI_API_KEY = env("GEMINI_API_KEY")
GEMINI_MODEL = env("GEMINI_MODEL", "gemini-2.5-flash")
GROQ_API_KEY = env("GROQ_API_KEY")
GROQ_MODEL = env("GROQ_MODEL", "llama-3.3-70b-versatile")


LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def startup_problems(host: str, partner_key: str, demo_key: str) -> list[str]:
    """Settings that would leave an agent open when other machines can reach it. Empty list: safe to start."""
    problems = []
    local = host in LOOPBACK
    if not partner_key:
        problems.append("The partner key is empty.")
    elif partner_key == demo_key and not local and not ALLOW_DEMO_KEYS:
        problems.append(f"The partner key is the public demo key and the agent listens on {host}. "
                        "Set BUYER_PARTNER_KEY / SUPPLIER_PARTNER_KEY to new values, for example: "
                        'python -c "import secrets; print(secrets.token_urlsafe(32))"')
    if not OPS_USERS and not local:
        problems.append(f"OPS_USERS is empty and the agent listens on {host}, so anyone could approve credits. "
                        "Set OPS_USERS=name:token (and OPS_TOKEN for the dashboard).")
    return problems


def check_startup(host: str, partner_key: str, demo_key: str) -> None:
    """Refuse to start with unsafe settings (fail closed): a mistake should stop the deploy, not open the API."""
    problems = startup_problems(host, partner_key, demo_key)
    if problems:
        raise SystemExit("Refusing to start:\n  - " + "\n  - ".join(problems))
