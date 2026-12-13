"""Linked boxes (multiKaggle): other Sabha boxes whose models this hub uses, and the hub this box reports to.

One hub, many boxes. Every box is a normal Sabha box (hub + its own model servers + its own link). A box is
linked in one of two ways:
    add       the owner pastes a box's link in Nirmana (POST /api/boxes)
    announce  a box started with SABHA_JOIN=<this hub's link> (the "new box" cell Nirmana gives) reports
              itself (POST /api/boxes/announce), again whenever its own tunnel link changes
Then this hub registers each model of that box as a remote model, base_url = <box link>/api/relay/<port>/v1,
with the box's token kept here (boxes.json, 0600) and handed to the model as api_key_env SABHA_BOX_KEY_<id>.
Talk, Council, Work and the research engine's pool (research/llm.py) use them like local models.

Every 30 s each box is asked GET /api/box. New models there are registered, gone ones removed. A box that does
not answer three times in a row (~90 s) is marked down: an app toast (box.updated) and a phone alert; and again
when it is back. When this hub's own link changes (a hub restart), every box is told the new one
(POST <box>/api/boxes/hub), so the boxes keep announcing to the right place. PROTOCOL.md section 20.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

import aiohttp

from .research_run import read_boot
from .util import ApiError

log = logging.getLogger("sabha.boxes")

POLL_S = float(os.environ.get("SABHA_BOX_POLL_S") or 30)  # tests use a few seconds
LOCAL_OK = os.environ.get("SABHA_BOXES_LOCAL") == "1"  # tests: boxes on 127.0.0.1 links (a real box with no tunnel is skipped)
DOWN_AFTER = 3          # missed polls before a box counts as down
ANNOUNCE_EVERY_S = 300  # a joined box re-announces this often even when nothing changed (the hub may have lost it)
LOCAL_URL = re.compile(r"^http://(?:127\.0\.0\.1|localhost):(\d+)/v1/?$")


def split_link(link: str) -> tuple[str, str]:
    """'https://x.trycloudflare.com/#token=T' or '.../#join=sjw_...' -> ('https://x.trycloudflare.com', 'T')."""
    link = (link or "").strip()
    m = re.search(r"(?:token|join)=([^&#\s]+)", link)
    token = m.group(1) if m else ""
    base = re.split(r"[#?]", link, maxsplit=1)[0].rstrip("/")
    if not re.match(r"^https?://[^/\s]+", base):
        raise ApiError(400, "paste the box's link: https://....trycloudflare.com/#token=...")
    return base, token


class Boxes:
    def __init__(self, hub):
        self.hub = hub
        self.path = Path(hub.cfg.data_dir) / "boxes.json"
        d = self._read()
        self.boxes: dict[str, dict] = d.get("boxes") or {}
        self.upstream: dict = d.get("hub") or {}  # the hub this box reports to: {base, token}
        self.my_id = d.get("my_id") or ("b" + secrets.token_hex(4))
        self.join_token = d.get("join_token") or ("sjw_" + secrets.token_hex(16))
        self._told_link = ""      # this hub's link the boxes were last told
        self._announced = (0.0, "")
        self._task: asyncio.Task | None = None
        for b in self.boxes.values():
            b.update(fails=0, status=b.get("status") or "new")
            self._key_env(b)
        # SABHA_JOIN is only the FIRST hub link: it stays in the environment of every later hub restart, while the hub
        # itself moves (and tells us, POST /api/boxes/hub). A new SABHA_JOIN value (another cell run) does count.
        join = os.environ.get("SABHA_JOIN") or ""
        if join and join != d.get("join_seen"):
            try:
                base, tok = split_link(join)
                self.upstream = {"base": base, "token": tok or hub.cfg.token}
            except ApiError:
                log.warning("SABHA_JOIN is not a Sabha link: %r", join[:80])
        self._join_seen = join or d.get("join_seen") or ""
        self._save()

    # ------------------------------------------------------------ files

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"my_id": self.my_id, "join_token": self.join_token, "boxes": self.boxes,
                                   "hub": self.upstream, "join_seen": getattr(self, "_join_seen", "")}, indent=1), "utf-8")
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def rotate_join_token(self) -> str:
        """Issue a fresh scoped worker join token (existing linked boxes keep working; old join cells stop working)."""
        self.join_token = "sjw_" + secrets.token_hex(16)
        self._told_link = ""  # push the new join link to existing boxes on the next tick
        self._save()
        return self.join_token

    def _repo_meta(self) -> tuple[str, str]:
        """(repo_url, branch) of this checkout, so join cells clone the same code the hub runs."""
        app = str(Path(__file__).resolve().parent.parent)
        repo = os.environ.get("SABHA_REPO") or "https://github.com/Maverick-Ansh/SabhaForAll.git"
        branch = os.environ.get("SABHA_BRANCH") or ""
        try:
            r = subprocess.run(["git", "-C", app, "remote", "get-url", "origin"], capture_output=True, text=True, timeout=5)
            if r.returncode == 0 and r.stdout.strip().startswith("http"):
                repo = r.stdout.strip()
        except Exception:
            pass
        if not branch:
            try:
                r = subprocess.run(["git", "-C", app, "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, timeout=5)
                if r.returncode == 0 and r.stdout.strip() and r.stdout.strip() != "HEAD":
                    branch = r.stdout.strip()
            except Exception:
                pass
        return repo, branch or "main"

    def _next_worker_role(self) -> str:
        """Pick the complementary role for the next Colab/Kaggle worker so 2, 3, 4+ accounts balance automatically."""
        deep_n = 0
        reader_n = 0
        for m in self.hub.store.models.values():
            if m.get("kind") == "mock" or not m.get("base_url"):
                continue
            r = (m.get("served_name") or "").lower()
            if r == "deep":
                deep_n += 1
            elif r == "reader":
                reader_n += 1
        # If no models registered yet, inspect local layout.json so Account #2 still gets 'reader' even during boot
        if deep_n == 0 and reader_n == 0:
            try:
                lay = json.loads((Path(self.hub.cfg.data_dir) / "run" / "layout.json").read_text("utf-8"))
                for s in lay.get("servers") or []:
                    r = (s.get("role") or "").lower()
                    if r == "deep":
                        deep_n += 1
                    elif r == "reader":
                        reader_n += 1
            except (OSError, ValueError):
                pass
        return "reader" if deep_n > reader_n else "deep"

    def invite(self, origin: str = "", kind: str = "colab", label: str = "", role: str = "", model: str = "") -> dict:
        """Build a minimal, scoped worker join cell (never embeds the hub's master SABHA_TOKEN)."""
        base = (origin or (self.hub.public_link or "").split("#")[0]).rstrip("/")
        repo, branch = self._repo_meta()
        raw_repo = re.sub(r"\.git$", "", repo).replace("https://github.com/", "https://raw.githubusercontent.com/")
        gh_path = re.sub(r"^https?://github\.com/", "", re.sub(r"\.git$", "", repo))
        colab_url = f"https://colab.research.google.com/github/{gh_path}/blob/{branch}/colab/sabha_colab_worker.ipynb"
        join_url = f"{base}/#join={self.join_token}" if base else f"#join={self.join_token}"
        box_num = len(self.boxes) + 2
        eff_label = (label or "").strip()[:48] or (f"Colab-T4-{box_num}" if kind == "colab" else f"Kaggle-{box_num}")
        eff_role = (role or "").strip().lower()
        if eff_role in ("", "auto"):
            eff_role = self._next_worker_role()
        eff_model = (model or "").strip()
        dir_ = "/content" if kind == "colab" else "/kaggle/working"
        where = "Colab (Runtime > T4 / L4 / A100 GPU)" if kind == "colab" else "Kaggle (GPU T4 x2, Internet ON)"
        env_bits = [
            'SABHA_MODE="worker"',
            f"SABHA_BRANCH={branch!r}",
            f"SABHA_JOIN={join_url!r}",
            f"SABHA_LABEL={eff_label!r}",
            f"SABHA_ROLE={eff_role!r}",
        ]
        if eff_model:
            env_bits.append(f"SABHA_MODEL={eff_model!r}")
        if kind == "colab":
            env_bits.append('SABHA_COLAB_SECRETS="0"')
        one_liner = (
            f"# Sabha Multi-Colab Worker #{box_num} ({eff_label}, role={eff_role}): paste into 1 {where} cell and run\n"
            "import os, urllib.request\n"
            f"os.environ.update({', '.join(env_bits)})\n"
            f'exec(urllib.request.urlopen("{raw_repo}/{branch}/scripts/join.py").read())\n'
        )
        model_line = f'os.environ["SABHA_MODEL"] = {eff_model!r}\n' if eff_model else ""
        full_cell = (
            f"# Sabha worker #{box_num} ({where}, role={eff_role}): scoped join token, silent Colab boot\n"
            "import importlib, os, subprocess, sys\n"
            'os.environ["SABHA_MODE"] = "worker"\n'
            f'os.environ["SABHA_JOIN"] = {join_url!r}\n'
            f'os.environ["SABHA_LABEL"] = {eff_label!r}\n'
            f'os.environ["SABHA_ROLE"] = {eff_role!r}\n'
            f"{model_line}"
            'os.environ["SABHA_COLAB_SECRETS"] = "0"\n'
            'os.environ["SABHA_KEEPALIVE"] = "0"\n'
            f'APP = "{dir_}/sabha"\n'
            'if os.path.isdir(APP + "/.git"):\n'
            f'    subprocess.run(["git", "-C", APP, "fetch", "-q", "origin", {branch!r}])\n'
            f'    subprocess.run(["git", "-C", APP, "checkout", "-q", {branch!r}])\n'
            '    subprocess.run(["git", "-C", APP, "pull", "-q", "--ff-only"])\n'
            "else:\n"
            f'    subprocess.run(["git", "clone", "-q", "--depth", "1", "-b", {branch!r}, {repo!r}, APP])\n'
            "sys.path.insert(0, APP)\n"
            "import sabha.box as box\n"
            "box = importlib.reload(box)\n"
            "box.up()\n"
        )
        return {
            "join_token": self.join_token,
            "hub_base": base,
            "join_url": join_url,
            "repo": repo,
            "branch": branch,
            "kind": kind,
            "box_number": box_num,
            "next_label": eff_label,
            "next_role": eff_role,
            "next_model": eff_model,
            "colab_url": colab_url,
            "one_liner": one_liner,
            "cell": full_cell,
        }

    @staticmethod
    def _env_name(bid: str) -> str:
        return "SABHA_BOX_KEY_" + re.sub(r"[^A-Za-z0-9]", "_", bid).upper()

    def _key_env(self, b: dict) -> str:
        """The box's token lives in this process's environment (and so in every agent and research run started
        from it), never in the models list the app sees."""
        name = self._env_name(b["id"])
        os.environ[name] = b.get("token") or self.hub.cfg.token or ""
        return name

    # ------------------------------------------------------------ what this box tells others

    def self_info(self) -> dict:
        boot = read_boot(self.hub.cfg.data_dir)
        models = []
        for m in self.hub.store.models.values():
            mm = LOCAL_URL.match(m.get("base_url") or "")
            if mm and m.get("kind") != "mock":
                models.append({"name": m.get("name"), "served_name": m.get("served_name"), "port": int(mm.group(1)),
                               "status": m.get("status"), "context_window": m.get("context_window"),
                               "concurrency": m.get("concurrency") or 0})
        link = (self.hub.public_link or "").split("#")[0].rstrip("/")
        return {"id": self.my_id, "link": link, "platform": self.hub.platform, "gpus": boot.get("gpus") or [],
                "models": models, "ready": bool(boot.get("ready")), "stage": boot.get("stage") or "",
                "label": os.environ.get("SABHA_LABEL") or "",
                "mode": "worker" if self.hub.cfg.worker else ("coordinator" if self.hub.cfg.coordinator else "hub")}

    def public(self) -> dict:
        return {"me": {"id": self.my_id, "link": (self.hub.public_link or "").split("#")[0].rstrip("/"),
                       "platform": self.hub.platform},
                "hub": {"base": self.upstream.get("base", "")} if self.upstream else None,
                "boxes": [{k: b.get(k) for k in ("id", "label", "base", "platform", "status", "last_ok", "gpus", "models", "added", "via", "error")}
                          for b in sorted(self.boxes.values(), key=lambda x: x.get("added") or 0)]}

    # ------------------------------------------------------------ linking

    async def _get(self, base: str, path: str, token: str, timeout: float = 8.0):
        async with self.hub.http.get(base + path, headers={"Authorization": f"Bearer {token}"},
                                     timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            if r.status != 200:
                raise ApiError(502, f"the box answered {r.status} on {path}" + (" (wrong token?)" if r.status == 401 else ""))
            return await r.json()

    async def _info(self, base: str, token: str) -> dict:
        """GET /api/box; an older box has no such path: build the same from /api/state and /api/boot."""
        try:
            return await self._get(base, "/api/box", token)
        except ApiError as e:
            if "401" in str(e):
                raise
        st = await self._get(base, "/api/state", token)
        try:
            boot = await self._get(base, "/api/boot", token)
        except ApiError:
            boot = {}
        models = []
        for m in st.get("models") or []:
            mm = LOCAL_URL.match(m.get("base_url") or "")
            if mm and m.get("kind") != "mock":
                models.append({"name": m.get("name"), "served_name": m.get("served_name"), "port": int(mm.group(1)),
                               "status": m.get("status"), "context_window": m.get("context_window"), "concurrency": 0})
        return {"id": "b" + hashlib.sha1(base.encode()).hexdigest()[:8], "link": base, "gpus": boot.get("gpus") or [],
                "models": models}

    def _label(self, info: dict, n: int) -> str:
        g = info.get("gpus") or []
        if not g:
            return f"Box {n}"
        name = re.sub(r"NVIDIA |Tesla |-SXM4|-PCIE", "", g[0].get("name") or "GPU")
        return f"{name}" + (f" x{len(g)}" if len(g) > 1 else "") + f" box {n}"

    async def add(self, link: str, via: str = "added", label: str = "") -> dict:
        base, token = split_link(link)
        token = token or self.hub.cfg.token
        me = (self.hub.public_link or "").split("#")[0].rstrip("/")
        if me and base == me:
            raise ApiError(400, "that is this box's own link")
        try:
            info = await self._info(base, token)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise ApiError(502, f"the box does not answer at {base} ({e.__class__.__name__}): is its cell still running?") from None
        bid = info.get("id") or "b" + hashlib.sha1(base.encode()).hexdigest()[:8]
        if bid == self.my_id:
            raise ApiError(400, "that is this box's own link")
        b = self.boxes.get(bid)
        is_new = b is None
        custom_label = (label or info.get("label") or "").strip()[:48]
        if b is None:
            b = self.boxes[bid] = {"id": bid, "added": time.time(), "via": via,
                                   "label": custom_label or self._label(info, len(self.boxes) + 2)}
        elif custom_label:
            b["label"] = custom_label
        moved = b.get("base") and b["base"] != base
        b.update(base=base, token=token, platform=info.get("platform") or b.get("platform") or "",
                 gpus=info.get("gpus") or [], status="up", last_ok=time.time(), fails=0, error="")
        self._key_env(b)
        await self._sync(b, info)
        self._save()
        if is_new or moved:  # a box re-announces every 5 min: only a new box or a new link is news
            self._emit(b, "linked" if is_new else "moved")
        asyncio.ensure_future(self._tell(b))
        return {k: b.get(k) for k in ("id", "label", "base", "status", "gpus", "models")}

    async def remove(self, bid: str) -> dict:
        b = self.boxes.pop(bid, None)
        if b is None:
            raise ApiError(404, "no such box")
        for mid in (b.get("model_ids") or {}).values():
            if mid in self.hub.store.models:
                await self.hub.models.delete(mid)
        os.environ.pop(self._env_name(bid), None)
        self._save()
        return {"removed": bid}

    async def _sync(self, b: dict, info: dict) -> None:
        """Make this hub's remote models match the box's local models: one per server port."""
        ids: dict[str, str] = dict(b.get("model_ids") or {})
        big = max([int(g.get("mem_mb") or 0) for g in info.get("gpus") or []] or [0]) >= 40000
        # A box with this hub's own token (the usual fleet) uses SABHA_TOKEN, which every process started from the hub has
        # (a research daemon started before the box was linked does not have SABHA_BOX_KEY_<id>: it got 401s).
        same = (b.get("token") or "") == (self.hub.cfg.token or "") and os.environ.get("SABHA_TOKEN") == self.hub.cfg.token
        key_env = "SABHA_TOKEN" if same else self._env_name(b["id"])
        seen = set()
        # Auto-pair generic single-GPU Colab/Kaggle workers: if the hub already has a 'deep' model and no 'reader'
        # exists anywhere yet, automatically alias the first incoming remote 'deep' server as 'reader' too so 2x T4
        # immediately gives full deep + reader parallelism with zero manual config.
        if "also" not in b and info.get("models"):
            has_local_deep = any(
                m.get("kind") != "mock" and (m.get("served_name") or "").lower() == "deep"
                and "/api/relay/" not in (m.get("base_url") or "")
                for m in self.hub.store.models.values()
            )
            has_any_reader = any(
                m.get("kind") != "mock" and (m.get("served_name") or "").lower() == "reader"
                for m in self.hub.store.models.values()
            )
            remote_roles = {(m.get("served_name") or "").lower() for m in info.get("models") or []}
            if has_local_deep and not has_any_reader and "deep" in remote_roles and "reader" not in remote_roles:
                first_deep = next((m for m in info.get("models") or [] if (m.get("served_name") or "").lower() == "deep"), None)
                if first_deep:
                    b["also"] = {str(first_deep["port"]): ["reader"]}

        for m in info.get("models") or []:
            port = str(m["port"])
            seen.add(port)
            short = re.sub(r"\s*\((deep|reader|m\d+)\)\s*$", "", m.get("name") or m.get("served_name") or "model")
            want = {"name": f"{short} @ {b['label']}"[:80], "kind": "chat",
                    "base_url": f"{b['base']}/api/relay/{port}/v1", "served_name": m.get("served_name") or "",
                    "context_window": int(m.get("context_window") or 32768), "api_key_env": key_env,
                    "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
                    "concurrency": int(m.get("concurrency") or 0) or (16 if big else 0),
                    "notes": f"linked box {b['id']} ({b['label']}), port {port}"}
            mid = ids.get(port)
            cur = self.hub.store.models.get(mid) if mid else None
            if cur is None:
                cur = self.hub.models.create(want)
                ids[port] = cur["id"]
            elif any(cur.get(k) != v for k, v in want.items() if k != "kind"):
                self.hub.models.patch(cur["id"], {k: v for k, v in want.items() if k != "kind"})
            # the same server under more roles (PATCH /api/boxes/{id} {"also": {"8001": ["reader"]}}): a big model also
            # takes the reader's work; the box's relay asks its server for the name it really serves
            for role in (b.get("also") or {}).get(port) or []:
                if role == want["served_name"]:
                    continue
                alias = {**want, "name": f"{short} as {role} @ {b['label']}"[:80], "served_name": role,
                         "concurrency": 10 if big else 4, "notes": want["notes"] + f", also serving the {role} role"}
                key = f"{port}:{role}"
                aid = ids.get(key)
                acur = self.hub.store.models.get(aid) if aid else None
                if acur is None:
                    ids[key] = self.hub.models.create(alias)["id"]
                elif any(acur.get(k) != v for k, v in alias.items() if k != "kind"):
                    self.hub.models.patch(acur["id"], {k: v for k, v in alias.items() if k != "kind"})
        for key in [k for k in ids if ":" in k]:  # an alias no longer wanted
            port, role = key.split(":", 1)
            if role not in ((b.get("also") or {}).get(port) or []):
                mid = ids.pop(key)
                if mid in self.hub.store.models:
                    await self.hub.models.delete(mid)
        # a model gone from the box is kept (its status goes down): a box that restarts lists nothing for a while,
        # and deleting would unseat the crew. Removing the box removes its models.
        b["model_ids"] = ids
        b["models"] = [{"name": m.get("name"), "served_name": m.get("served_name"), "port": m["port"], "status": m.get("status")}
                       for m in info.get("models") or []]
        # Headless coordinator (no local GPUs): seed the default 4-agent crew once the first box brings real models
        if ids and not self.hub.store.agents and not self.hub.cfg.worker:
            by_role = {(self.hub.store.models[mid].get("served_name") or "").lower(): mid
                       for mid in ids.values() if mid in self.hub.store.models}
            fallback = next(iter(by_role.values()), "")
            if fallback:
                for cname, crole, cwant, chue, cpers in (
                    ("Lead", "chairs the council and keeps it on the question", "deep", "sky",
                     "You weigh what the others say and look for the one thing that decides the question."),
                    ("Scout", "reads fast and reports what is there", "reader", "mint",
                     "You find things fast and report what is really there, with numbers and sources."),
                    ("Critic", "doubts every claim until it sees the evidence", "deep", "rose",
                     "You are a sceptical reviewer. You look for missing controls, weak baselines and claims bigger than the evidence."),
                    ("Builder", "asks how you would reproduce it", "reader", "sun",
                     "You are an engineer who would have to reproduce this work. You care about what is specified well enough to build."),
                ):
                    self.hub.create_agent({"name": cname, "role": crole, "model_id": by_role.get(cwant) or fallback,
                                           "harness": "dsh", "hue": chue, "persona": cpers})
        self.hub.store.mark_dirty()

    async def _tell(self, b: dict) -> None:
        """Tell a box where this hub is (with the scoped join token, never the master token)."""
        me = (self.hub.public_link or "").split("#")[0].rstrip("/")
        if not me or (me.startswith("http://127.0.0.1") and not LOCAL_OK):
            return
        join_link = f"{me}/#join={self.join_token}"
        try:
            async with self.hub.http.post(b["base"] + "/api/boxes/hub", json={"link": join_link},
                                          headers={"Authorization": f"Bearer {b.get('token') or self.hub.cfg.token}"},
                                          timeout=aiohttp.ClientTimeout(total=8)) as r:
                await r.read()
        except Exception:  # noqa: BLE001 (an older box without the path, or down: the next poll tries again)
            pass

    async def configure(self, bid: str, body: dict) -> dict:
        """{also: {port: [roles]}}: serve a box's server under more roles here (e.g. a 27B as 'reader' too)."""
        b = self.boxes.get(bid)
        if b is None:
            raise ApiError(404, "no such box")
        if "also" in body:
            also = body.get("also") or {}
            if not isinstance(also, dict) or any(not str(p).isdigit() or not isinstance(rs, list)
                                                 or any(r not in ("deep", "reader", "s1") for r in rs) for p, rs in also.items()):
                raise ApiError(400, 'also must look like {"8001": ["reader"]} (roles: deep, reader, s1)')
            b["also"] = {str(p): list(dict.fromkeys(rs)) for p, rs in also.items() if rs}
        await self._poll(b)
        self._save()
        return {k: b.get(k) for k in ("id", "label", "base", "status", "also", "models")}

    async def proxy(self, bid: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        """Forward a Nirmana/update action from the hub to a linked box using its stored token."""
        b = self.boxes.get(bid)
        if b is None:
            raise ApiError(404, "no such box")
        hdr = {"Authorization": f"Bearer {b.get('token') or self.hub.cfg.token}", "Content-Type": "application/json"}
        try:
            async with self.hub.http.request(
                method, b["base"] + path, json=body if body is not None else None,
                headers=hdr, timeout=aiohttp.ClientTimeout(total=30),
            ) as r:
                try:
                    data = await r.json()
                except Exception:
                    data = {"error": (await r.text())[:300]}
                status = r.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise ApiError(502, f"box {b['label']} unreachable: {type(e).__name__}") from None
        if 200 <= status < 300:
            asyncio.ensure_future(self._poll(b))
        return status, data

    def set_upstream(self, link: str) -> dict:
        base, tok = split_link(link)
        self.upstream = {"base": base, "token": tok or self.hub.cfg.token}
        self._announced = (0.0, "")
        self._save()
        return {"hub": base}

    def _emit(self, b: dict, what: str) -> None:
        self.hub.bus.emit("box.updated", {"box": {k: b.get(k) for k in ("id", "label", "base", "status", "error")}, "what": what})

    # ------------------------------------------------------------ the loop

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        await asyncio.sleep(min(5, POLL_S))
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("boxes tick failed")
            await asyncio.sleep(POLL_S)

    async def _tick(self) -> None:
        me = self.hub.public_link or ""
        if self.boxes and me and me != self._told_link and (LOCAL_OK or not me.startswith("http://127.0.0.1")):
            await asyncio.gather(*(self._tell(b) for b in self.boxes.values()))  # our link changed: tell every box
            self._told_link = me
        await asyncio.gather(*(self._poll(b) for b in list(self.boxes.values())))
        await self._announce()

    async def _poll(self, b: dict) -> None:
        try:
            info = await self._info(b["base"], b.get("token") or self.hub.cfg.token)
        except Exception as e:  # noqa: BLE001
            b["fails"] = b.get("fails", 0) + 1
            b["error"] = str(e)[:160] or e.__class__.__name__
            if b["fails"] >= DOWN_AFTER and b.get("status") != "down":
                b["status"] = "down"
                self._save()
                self._emit(b, "down")
                await self.hub.notifier.asend("box", f"Box down: {b['label']}",
                                              f"{b['base']} has not answered for {int(DOWN_AFTER * POLL_S)} s. Its models are "
                                              "skipped until it is back. If its tunnel changed, the box re-joins by itself; "
                                              "if its session ended, start it again from Nirmana, Add a box.")
            return
        was = b.get("status")
        b.update(status="up", last_ok=time.time(), fails=0, error="",
                 platform=info.get("platform") or b.get("platform") or "",
                 gpus=info.get("gpus") or b.get("gpus") or [])
        await self._sync(b, info)
        self._save()
        if was == "down":
            self._emit(b, "up")
            await self.hub.notifier.asend("box", f"Box back: {b['label']}", f"{b['base']} answers again.")

    async def _announce(self) -> None:
        """A box with an upstream hub reports its link there: at once when the link changed, else every 5 min."""
        if not self.upstream or not self.hub.public_link or (self.hub.public_link.startswith("http://127.0.0.1") and not LOCAL_OK):
            return
        last_t, last_link = self._announced
        if self.hub.public_link == last_link and time.time() - last_t < ANNOUNCE_EVERY_S:
            return
        try:
            payload = {"link": self.hub.public_link}
            if os.environ.get("SABHA_LABEL"):
                payload["label"] = os.environ["SABHA_LABEL"]
            async with self.hub.http.post(self.upstream["base"] + "/api/boxes/announce", json=payload,
                                          headers={"Authorization": f"Bearer {self.upstream.get('token') or ''}"},
                                          timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status == 200:
                    self._announced = (time.time(), self.hub.public_link)
                else:
                    log.warning("announce to %s: %s", self.upstream["base"], r.status)
        except Exception as e:  # noqa: BLE001 (the hub is restarting: it tells us its new link when it is back)
            log.info("announce to %s failed: %s", self.upstream.get("base"), e.__class__.__name__)


# ---------------------------------------------------------------- routes

def add_routes(r, hub_of, body_of) -> None:
    from aiohttp import web

    async def me(request):
        return web.json_response(hub_of(request).boxes.self_info())

    async def listing(request):
        return web.json_response(hub_of(request).boxes.public())

    async def add(request):
        body = await body_of(request)
        return web.json_response(await hub_of(request).boxes.add(str(body.get("link") or "")))

    async def announce(request):
        body = await body_of(request)
        return web.json_response(await hub_of(request).boxes.add(
            str(body.get("link") or ""), via="joined", label=str(body.get("label") or "")))

    async def invite(request):
        hub = hub_of(request)
        origin = request.query.get("origin") or ""
        default_kind = "colab" if hub.platform == "colab" else "kaggle"
        kind = request.query.get("kind") or default_kind
        label = request.query.get("label") or ""
        role = request.query.get("role") or ""
        model = request.query.get("model") or ""
        return web.json_response(hub.boxes.invite(origin=origin, kind=kind, label=label, role=role, model=model))

    async def rotate_invite(request):
        bx = hub_of(request).boxes
        bx.rotate_join_token()
        return web.json_response(bx.invite(origin=request.query.get("origin") or ""))

    async def set_hub(request):
        body = await body_of(request)
        return web.json_response(hub_of(request).boxes.set_upstream(str(body.get("link") or "")))

    async def remove(request):
        return web.json_response(await hub_of(request).boxes.remove(request.match_info["id"]))

    async def update(request):
        """{models?: bool, hub?: bool}: git pull this box's Sabha, then restart its model servers and/or its hub on the
        new code (box.py update, detached so it outlives the hub it restarts). The way to upgrade a box over its link."""
        body = await body_of(request)
        app = str(Path(__file__).resolve().parent.parent)

        def pull() -> dict:
            def git(*a):
                r = subprocess.run(["git", "-C", app, *a], capture_output=True, text=True, timeout=90)
                return r.returncode, (r.stdout + r.stderr).strip()
            _, before = git("rev-parse", "--short", "HEAD")
            rc, out = git("pull", "-q", "--ff-only")
            _, after = git("rev-parse", "--short", "HEAD")
            return {"before": before, "after": after, "ok": rc == 0, "log": out[-400:]}
        res = await asyncio.to_thread(pull)
        want = [w for w in ("models", "hub") if body.get(w)]
        if want and res["ok"]:
            box_py = os.path.join(app, "sabha", "box.py")
            logs = os.path.join(hub_of(request).cfg.data_dir, "logs")
            os.makedirs(logs, exist_ok=True)
            with open(os.path.join(logs, "update.log"), "ab") as f:
                subprocess.Popen([sys.executable, box_py, "update", *want], cwd=app, env=dict(os.environ), stdin=subprocess.DEVNULL,
                                 stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
        return web.json_response({**res, "restarting": want if res["ok"] else []})

    r.add_get("/api/box", me)
    r.add_get("/api/boxes", listing)
    r.add_get("/api/boxes/invite", invite)
    r.add_post("/api/boxes/invite/rotate", rotate_invite)
    r.add_post("/api/boxes", add)
    r.add_post("/api/boxes/announce", announce)
    r.add_post("/api/boxes/hub", set_hub)
    r.add_delete("/api/boxes/{id}", remove)
    r.add_post("/api/box/update", update)

    async def configure(request):
        return web.json_response(await hub_of(request).boxes.configure(request.match_info["id"], await body_of(request)))
    r.add_patch("/api/boxes/{id}", configure)

    async def remote_load(request):
        st, d = await hub_of(request).boxes.proxy(request.match_info["id"], "POST", "/api/nirmana/load", await body_of(request))
        return web.json_response(d, status=st)

    async def remote_ctx(request):
        role = request.match_info["role"]
        st, d = await hub_of(request).boxes.proxy(request.match_info["id"], "POST", f"/api/nirmana/models/{role}/ctx", await body_of(request))
        return web.json_response(d, status=st)

    async def remote_remove_model(request):
        role = request.match_info["role"]
        st, d = await hub_of(request).boxes.proxy(request.match_info["id"], "DELETE", f"/api/nirmana/models/{role}")
        return web.json_response(d, status=st)

    async def remote_log(request):
        role = request.match_info["role"]
        st, d = await hub_of(request).boxes.proxy(request.match_info["id"], "GET", f"/api/nirmana/models/{role}/log")
        return web.json_response(d, status=st)

    async def remote_layout(request):
        st, d = await hub_of(request).boxes.proxy(request.match_info["id"], "POST", "/api/nirmana/layout", await body_of(request))
        return web.json_response(d, status=st)

    async def remote_update(request):
        st, d = await hub_of(request).boxes.proxy(request.match_info["id"], "POST", "/api/box/update", await body_of(request))
        return web.json_response(d, status=st)

    r.add_post("/api/boxes/{id}/load", remote_load)
    r.add_post("/api/boxes/{id}/layout", remote_layout)
    r.add_post("/api/boxes/{id}/models/{role}/ctx", remote_ctx)
    r.add_delete("/api/boxes/{id}/models/{role}", remote_remove_model)
    r.add_get("/api/boxes/{id}/models/{role}/log", remote_log)
    r.add_post("/api/boxes/{id}/update", remote_update)
