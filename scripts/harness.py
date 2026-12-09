"""Start both agents as separate processes on spare ports, with their own data folder.
Used by the tests and the benchmark so neither touches your real data/ folder."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from common import config, net

OPS_USER, OPS_TOKEN = "priya.finance", "test-ops-token-priya"
OTHER_USER, OTHER_TOKEN = "ravi.ap", "test-ops-token-ravi"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_agents(data_dir: Path, **overrides: str) -> tuple[dict[str, Any], list[subprocess.Popen]]:
    bp, sp = free_port(), free_port()
    env = {**os.environ,
           "DATA_DIR": str(data_dir),
           "BUYER_HOST": "127.0.0.1", "BUYER_PORT": str(bp), "BUYER_URL": f"http://127.0.0.1:{bp}",
           "SUPPLIER_HOST": "127.0.0.1", "SUPPLIER_PORT": str(sp), "SUPPLIER_URL": f"http://127.0.0.1:{sp}",
           "BUYER_PARTNER_KEY": "test-buyer-key", "SUPPLIER_PARTNER_KEY": "test-supplier-key",
           "OPS_USERS": f"{OPS_USER}:{OPS_TOKEN},{OTHER_USER}:{OTHER_TOKEN}", "DEMO_MODE": "true",
           "AUTO_APPROVE_LIMIT": "10000", "MAX_ROUNDS": "3",
           "GEMINI_API_KEY": "", "GROQ_API_KEY": "",  # empty values override .env: no LLM calls
           **overrides}
    procs = [subprocess.Popen([sys.executable, "-m", module], cwd=config.ROOT, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
             for module in ("supplier.main", "buyer.main")]
    urls: dict[str, Any] = {"buyer": env["BUYER_URL"], "supplier": env["SUPPLIER_URL"], "key": env["SUPPLIER_PARTNER_KEY"],
            "buyer_key": env["BUYER_PARTNER_KEY"], "data_dir": Path(data_dir)}
    try:
        for url in (env["SUPPLIER_URL"], env["BUYER_URL"]):
            end = time.time() + 40
            while True:
                try:
                    httpx.get(url + "/.well-known/agent-card.json", timeout=2, verify=net.ssl_context()).raise_for_status()
                    break
                except httpx.HTTPError:
                    if time.time() > end:
                        raise RuntimeError(f"agent at {url} did not start") from None
                    time.sleep(0.3)
    except Exception:
        stop_agents(procs)
        raise
    return urls, procs


def stop_agents(procs: list[subprocess.Popen]) -> None:
    for p in procs:
        p.terminate()
    for p in procs:
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
