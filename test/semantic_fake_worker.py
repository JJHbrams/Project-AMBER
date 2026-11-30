"""A worker process with a fake graph, for supervisor tests (not a test module).

Behaviour is steered by environment variables:
  FAKE_LOAD_DELAY   seconds the fake database takes to open
  FAKE_STUCK_AFTER  seconds after start a never-finishing request is registered
"""

from __future__ import annotations

import os
import sys
import threading
import time

import uvicorn

from core.config.runtime_config import get_db_root_dir
from core.graph.semantic import discovery
from core.graph.semantic.worker import WorkerRuntime, _bind, _watch_anchor, build_app


class FakeGraph:
    enabled = True

    def semantic_status(self):
        return {"enabled": True, "state": "ready", "reason": ""}

    async def semantic_search(self, query, top_k=5, threshold=0.3, query_vec=None):
        return [{"id": "fake", "title": query, "type": "concept", "summary": "fake", "score": 1.0}]


def main() -> int:
    anchor = int(sys.argv[sys.argv.index("--anchor-pid") + 1]) if "--anchor-pid" in sys.argv else os.getppid()
    delay = float(os.environ.get("FAKE_LOAD_DELAY", "0"))

    def factory():
        time.sleep(delay)
        return FakeGraph()

    instance_id, generated = discovery.new_credentials()
    token = os.environ.pop(discovery.TOKEN_ENV, "") or generated
    db_root = str(get_db_root_dir())
    rt = WorkerRuntime(
        instance_id=instance_id, token=token, anchor_pid=anchor, db_root=db_root, graph_factory=factory,
        preload_model=lambda g: setattr(g, "_encoder", object()),
    )
    sock = _bind(0)
    server = uvicorn.Server(uvicorn.Config(build_app(rt), log_level="warning", lifespan="on"))
    rt.server = server
    discovery.publish_discovery(
        discovery.discovery_path(db_root),
        {
            "port": sock.getsockname()[1], "pid": os.getpid(), "instance_id": instance_id, "token": token,
            "version": rt.version, "db_root": db_root, "started_at": rt.started_wall,
        },
    )
    threading.Thread(target=_watch_anchor, args=(rt,), daemon=True).start()
    stuck_after = float(os.environ.get("FAKE_STUCK_AFTER", "0"))
    if stuck_after:
        threading.Timer(stuck_after, lambda: rt._begin("semantic_search", 0.01)).start()
    try:
        server.run(sockets=[sock])
    finally:
        discovery.remove_discovery_if_owner(discovery.discovery_path(db_root), instance_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
