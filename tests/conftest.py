"""Shared fixtures. `agents` starts both real agents on spare ports with a temporary data folder,
with /ops sign-in switched on (OPS_USERS), so tests exercise the same checks a deployment would."""
import httpx
import pytest

from common import net
from scripts.harness import OPS_TOKEN, OPS_USER, OTHER_TOKEN, OTHER_USER, free_port, start_agents, stop_agents

AUTH = {"Authorization": f"Bearer {OPS_TOKEN}"}
__all__ = ["AUTH", "OPS_USER", "OTHER_TOKEN", "OTHER_USER", "free_port", "get", "post", "reset"]


@pytest.fixture(scope="session")
def agents(tmp_path_factory):
    urls, procs = start_agents(tmp_path_factory.mktemp("data"))
    try:
        yield urls
    finally:
        stop_agents(procs)


def post(url: str, body: dict | None = None, headers: dict | None = None) -> httpx.Response:
    return httpx.post(url, json=body or {}, headers=AUTH if headers is None else headers, timeout=60,
                      verify=net.ssl_context())


def get(url: str, headers: dict | None = None) -> httpx.Response:
    return httpx.get(url, headers=AUTH if headers is None else headers, timeout=30,
                     verify=net.ssl_context())


def reset(agents) -> None:
    post(f"{agents['buyer']}/ops/reset")
    post(f"{agents['supplier']}/ops/reset")
