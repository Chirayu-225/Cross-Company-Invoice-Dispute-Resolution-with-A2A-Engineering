"""Fixes 4 and 5: partner keys, startup refusal, and the /ops endpoints."""
import os
import subprocess
import sys

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from common import a2a_kit, config
from tests.conftest import OTHER_TOKEN, OTHER_USER, free_port, get, post


# ---------------------------------------------------------------- fix 4: partner keys and startup
def test_a2a_endpoint_refuses_a_missing_or_wrong_partner_key(agents):
    for headers in ({}, {a2a_kit.KEY_HEADER: "wrong"}, {a2a_kit.KEY_HEADER: agents["key"] + "x"}):
        r = post(f"{agents['supplier']}/a2a", {}, headers=headers)
        assert r.status_code == 401


def test_the_agent_card_stays_public(agents):
    assert get(f"{agents['supplier']}/.well-known/agent-card.json", headers={}).status_code == 200


@pytest.mark.parametrize("host,key,users,ok", [
    ("127.0.0.1", config.DEMO_BUYER_KEY, {}, True),           # local demo: fine
    ("0.0.0.0", config.DEMO_BUYER_KEY, {"a": "t"}, False),    # demo key reachable from other machines
    ("0.0.0.0", "a-real-secret", {}, False),                  # /ops open to the network
    ("0.0.0.0", "a-real-secret", {"a": "t"}, True),
    ("127.0.0.1", "", {}, False),                             # empty key, anywhere
])
def test_startup_rules(monkeypatch, host, key, users, ok):
    monkeypatch.setattr(config, "OPS_USERS", users)
    monkeypatch.setattr(config, "ALLOW_DEMO_KEYS", False)
    assert (config.startup_problems(host, key, config.DEMO_BUYER_KEY) == []) is ok


def test_the_buyer_refuses_to_start_on_the_network_with_the_demo_key(tmp_path):
    env = {**os.environ, "DATA_DIR": str(tmp_path), "BUYER_HOST": "0.0.0.0", "BUYER_PORT": str(free_port()),
           "BUYER_PARTNER_KEY": config.DEMO_BUYER_KEY, "OPS_USERS": "", "ALLOW_DEMO_KEYS": "false"}
    p = subprocess.run([sys.executable, "-m", "buyer.main"], cwd=config.ROOT, env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode != 0 and "Refusing to start" in p.stderr


# ---------------------------------------------------------------- fix 5: /ops sign-in and identity
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic x"}])
def test_ops_endpoints_need_a_valid_token(agents, headers):
    for url in (f"{agents['buyer']}/ops/state", f"{agents['supplier']}/ops/state"):
        assert get(url, headers=headers).status_code == 401
    assert post(f"{agents['buyer']}/ops/reset", headers=headers).status_code == 401


def test_the_approver_is_whoever_owns_the_token_not_the_name_in_the_body(agents):
    post(f"{agents['buyer']}/ops/reset"), post(f"{agents['supplier']}/ops/reset")
    dsp = post(f"{agents['supplier']}/ops/invoices/INV-1003/send").json()["result"]["dispute_id"]
    r = post(f"{agents['buyer']}/ops/disputes/{dsp}/approve", {"approver": "the.cfo"},
             headers={"Authorization": f"Bearer {OTHER_TOKEN}"})
    assert r.status_code == 200
    dispute = next(d for d in get(f"{agents['buyer']}/ops/state").json()["disputes"] if d["dispute_id"] == dsp)
    assert dispute["outcome"]["approved_by"] == OTHER_USER


def _demo_app():
    async def reset(_):
        return JSONResponse({"reset": True})
    return TestClient(Starlette(routes=[Route("/ops/reset", a2a_kit.demo_only(reset), methods=["POST"])]))


def test_demo_controls_disappear_when_demo_mode_is_off(monkeypatch):
    monkeypatch.setattr(config, "DEMO_MODE", False)
    assert _demo_app().post("/ops/reset").status_code == 404
    monkeypatch.setattr(config, "DEMO_MODE", True)
    assert _demo_app().post("/ops/reset").status_code == 200


def test_ops_identity_is_unverified_without_a_token():
    class Req:
        class state:
            ops_user = None
    assert a2a_kit.ops_identity(Req, {"approver": "anyone"}) == ("anyone", False)
    Req.state.ops_user = "priya.finance"
    assert a2a_kit.ops_identity(Req, {"approver": "anyone"}) == ("priya.finance", True)

