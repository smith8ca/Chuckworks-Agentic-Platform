"""Run every CAP service locally without Docker (handy for development and tests).

    python dev.py            # starts all services; Ctrl+C stops them
"""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SERVICES = [
    ("identity", "services/identity/server.py", 8101),
    ("model-gateway", "services/model_gateway/server.py", 8102),
    ("knowledge", "services/knowledge/server.py", 8103),
    ("mcp-crm", "services/mcp_crm/server.py", 8104),
    ("mcp-tickets", "services/mcp_tickets/server.py", 8105),
    ("scheduler", "services/scheduler/server.py", 8106),
    ("control-plane", "services/control_plane/server.py", 8100),
]


def start(state_dir=None, quiet=False):
    procs = []
    for name, script, port in SERVICES:
        env = {**os.environ, "PORT": str(port), "OTEL_SERVICE_NAME": f"cap-{name}", "PYTHONUNBUFFERED": "1"}
        if state_dir:
            env["CAP_DATA_DIR"] = str(state_dir)
        out = subprocess.DEVNULL if quiet else None
        procs.append(subprocess.Popen([sys.executable, str(ROOT / script)], env=env, stdout=out, stderr=out, cwd=ROOT))
        time.sleep(0.4 if name != "mcp-tickets" else 0.8)
    return procs


def stop(procs):
    for p in procs:
        if p.poll() is not None:
            continue
        if os.name == "nt":
            # Windows can't deliver SIGINT to a child process (send_signal raises ValueError),
            # so end it outright. The services commit each write as it happens, so no saved state is lost.
            p.terminate()
        else:
            p.send_signal(signal.SIGINT)
    for p in procs:
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            p.kill()


if __name__ == "__main__":
    procs = start()
    print("\nCAP running. Console: http://127.0.0.1:8100  (Ctrl+C to stop)\n")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        stop(procs)
