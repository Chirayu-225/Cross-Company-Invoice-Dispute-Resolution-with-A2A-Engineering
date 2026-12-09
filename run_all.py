"""Start everything with one command (Windows, macOS, Linux):

    python run_all.py            # buyer agent, supplier agent and the dashboard
    python run_all.py --no-ui    # agents only

Ctrl+C stops all of them.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from common import config, net  # noqa: E402


def wait_for(url: str, name: str, timeout: float = 40) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if httpx.get(url + "/.well-known/agent-card.json", timeout=2, verify=net.ssl_context()).status_code == 200:
                print(f"  {name} is up: {url}")
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    print(f"  {name} did not start. Check the messages above.")
    return False


def main() -> None:
    py = sys.executable
    procs = [
        subprocess.Popen([py, "-m", "supplier.main"], cwd=ROOT),
        subprocess.Popen([py, "-m", "buyer.main"], cwd=ROOT),
    ]
    print("Starting agents...")
    ok = wait_for(config.SUPPLIER_URL, "Supplier agent (Nova Components)") and \
        wait_for(config.BUYER_URL, "Buyer agent (Acme Retail)")
    if ok and "--no-ui" not in sys.argv:
        procs.append(subprocess.Popen(
            [py, "-m", "streamlit", "run", "dashboard/app.py", "--server.headless", "true",
             "--browser.gatherUsageStats", "false"], cwd=ROOT))
        print("  Dashboard: http://localhost:8501")
    print("Press Ctrl+C to stop.")
    try:
        while all(p.poll() is None for p in procs):
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    main()
