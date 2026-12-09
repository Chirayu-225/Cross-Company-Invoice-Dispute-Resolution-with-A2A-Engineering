"""Shared fixtures. `agents` starts both real agents on spare ports with a temporary data folder,
with /ops sign-in switched on (OPS_USERS), so tests exercise the same checks a deployment would."""
import os
import uuid

import httpx
import pytest

from common import net
from common.store import PG_PREFIXES, drop_schema
from scripts.harness import OPS_TOKEN, OPS_USER, OTHER_TOKEN, OTHER_USER, free_port, start_agents, stop_agents

AUTH = {"Authorization": f"Bearer {OPS_TOKEN}"}
__all__ = ["AUTH", "OPS_USER", "OTHER_TOKEN", "OTHER_USER", "free_port", "get", "post", "reset"]


# The suite runs on SQLite unless asked otherwise:  pytest --db=postgres
# Postgres needs a database for tests (default postgresql://postgres@localhost:5432/a2a_test, override with
# A2A_TEST_PG_URL). Never put a password in the URL: libpq reads PGPASSWORD (or the gitignored .env).
DEFAULT_PG_URL = "postgresql://postgres@localhost:5432/a2a_test"


def pytest_addoption(parser):
    parser.addoption("--db", choices=("sqlite", "postgres"), default="sqlite",
                     help="database backend to run the suite against (default: sqlite)")


@pytest.fixture(scope="session")
def backend(request) -> str:
    return request.config.getoption("--db")


@pytest.fixture(scope="session")
def db_url(backend) -> str:
    """"" for SQLite, the Postgres URL otherwise."""
    return os.environ.get("A2A_TEST_PG_URL", DEFAULT_PG_URL) if backend == "postgres" else ""


@pytest.fixture
def db_target(backend, db_url, tmp_path):
    """Make a throwaway company database for one test: a file in tmp_path, or a fresh Postgres schema.
    Call it with a name; it returns the target string to give to connect()/Audit()/COMPANY_DB."""
    made: list[str] = []

    def make(name: str = "company") -> str:
        if not db_url:
            return str(tmp_path / f"{name}.db")
        target = f"{db_url}?schema=t{uuid.uuid4().hex[:10]}_{name}"
        made.append(target)
        return target

    yield make
    for target in made:
        if target.startswith(PG_PREFIXES):
            drop_schema(target)


@pytest.fixture(scope="session")
def agents(tmp_path_factory, db_url):
    urls, procs = start_agents(tmp_path_factory.mktemp("data"), db_url=db_url)
    try:
        yield urls
    finally:
        stop_agents(procs, urls)


def post(url: str, body: dict | None = None, headers: dict | None = None) -> httpx.Response:
    return httpx.post(url, json=body or {}, headers=AUTH if headers is None else headers, timeout=60,
                      verify=net.ssl_context())


def get(url: str, headers: dict | None = None) -> httpx.Response:
    return httpx.get(url, headers=AUTH if headers is None else headers, timeout=30,
                     verify=net.ssl_context())


def reset(agents) -> None:
    post(f"{agents['buyer']}/ops/reset")
    post(f"{agents['supplier']}/ops/reset")
