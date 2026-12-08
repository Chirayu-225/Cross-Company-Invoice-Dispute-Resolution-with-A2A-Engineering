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

# Where each company's agent listens, and the address the other company uses to reach it.
BUYER_HOST = env("BUYER_HOST", "127.0.0.1")
BUYER_PORT = int(env("BUYER_PORT", "8001"))
BUYER_URL = env("BUYER_URL", f"http://127.0.0.1:{BUYER_PORT}")

SUPPLIER_HOST = env("SUPPLIER_HOST", "127.0.0.1")
SUPPLIER_PORT = int(env("SUPPLIER_PORT", "8002"))
SUPPLIER_URL = env("SUPPLIER_URL", f"http://127.0.0.1:{SUPPLIER_PORT}")

# Partner keys: each company gives the other a key to call its A2A endpoint.
BUYER_PARTNER_KEY = env("BUYER_PARTNER_KEY", "buyer-demo-key-change-me")        # supplier uses this to call buyer
SUPPLIER_PARTNER_KEY = env("SUPPLIER_PARTNER_KEY", "supplier-demo-key-change-me")  # buyer uses this to call supplier

# Buyer's approval policy.
AUTO_APPROVE_LIMIT = float(env("AUTO_APPROVE_LIMIT", "10000"))  # INR: credits above this need a person
MAX_ROUNDS = int(env("MAX_ROUNDS", "3"))                          # negotiation rounds before escalation
PRICE_TOLERANCE = float(env("PRICE_TOLERANCE", "0.5"))            # INR per unit treated as rounding

# Optional LLMs (free tiers). Without keys, notes are written from templates.
GEMINI_API_KEY = env("GEMINI_API_KEY")
GEMINI_MODEL = env("GEMINI_MODEL", "gemini-2.5-flash")
GROQ_API_KEY = env("GROQ_API_KEY")
GROQ_MODEL = env("GROQ_MODEL", "llama-3.3-70b-versatile")
