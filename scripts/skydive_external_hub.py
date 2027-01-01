"""Run only the authenticated Skydive hub, with an already running quick tunnel and planner."""

import argparse
import os
import re
from pathlib import Path

from aiohttp import web
from sabha import box
from sabha.server import Config, Hub, create_app


async def app_for_origin(origin):
    if not re.fullmatch(r"https://[a-z0-9-]+\.trycloudflare\.com", origin):
        raise ValueError("Pass a bare quick-tunnel origin")
    if not box.is_skydive() or not os.environ.get("SKYDIVE_KEY"):
        raise RuntimeError("Set the Skydive preset and supply pairing in the hub environment")
    cfg = Config(
        host="127.0.0.1",
        port=box.PORT,
        data_dir=Path(box.DATA),
        token=box.get_token(),
        no_auth=False,
        demo=False,
        session_hours=12,
    )
    hub = Hub(cfg)
    app = create_app(hub)

    async def announce(app):
        if not hub.skydive.publisher:
            raise RuntimeError("Pairing unavailable")
        hub.skydive.announce(origin)
        print("Skydive origin", origin, flush=True)
        manager = hub.skydive.manager
        print("settings", manager.wire, manager.model.think, manager.clocks_log, flush=True)

    app.on_startup.append(announce)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin")
    args = parser.parse_args()
    web.run_app(app_for_origin(args.origin), host="127.0.0.1", port=box.PORT, access_log=None, print=None)
