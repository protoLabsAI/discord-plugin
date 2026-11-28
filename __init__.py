"""Discord ingress + outbound tools — a standalone protoAgent plugin.

ADR 0015/0016 (the surface) · 0018/0019 (the plugin contracts) · extracted from
core into its own repo per ADR 0058 (opt-in, installed via ``plugin install`` —
not bundled with the host). The gateway (``gateway.py`` + ``conversation`` /
``context`` / ``turn_log`` / ``return_address``) is the implementation; this
module's ``register()`` is the wiring.

Contributes: a **surface** (the inbound gateway, lifecycle-managed +
reconnect-on-save), a **route** (``POST /api/config/test-discord`` — the console's
Test button), and the outbound **tools** (``discord_send`` / ``discord_dm`` /
``discord_read`` / ``discord_react`` / discovery, registered when a token is set).
Config/secrets/Settings come from the manifest (ADR 0019). Optional **peer
channels** let another operator's bot talk to this agent in a dedicated channel —
loop-bounded and tool-fenced through the host's per-turn ``tool_fence`` seam.
"""

from __future__ import annotations

import logging
import os

from pydantic import BaseModel


log = logging.getLogger("protoagent.plugins.discord")


class DiscordProbe(BaseModel):
    """Body for the Test-connection route. **Must be module-level**: this file
    uses `from __future__ import annotations` (PEP 563), so a function-local
    model can't be resolved by FastAPI's `get_type_hints()` (which looks in
    module globals) — the body would be silently ignored and every token read
    as empty."""

    bot_token: str = ""


# Holds the running gateway task across start/stop/reload, plus this generation's
# own gateway/tools modules (see ``_mods``).
_state: dict = {"task": None, "mods": None}


def _mods():
    """This plugin generation's ``(gateway, tools)`` modules, bound on first use.

    ``register()`` calls this first, so each load binds its own submodules. A host
    reinstall purges the package from ``sys.modules`` and re-execs it while the old
    surface is still running. A fresh ``from .gateway import stop`` in the OLD
    teardown would then resolve the NEW gateway module, stop nothing, and leak the
    old delivery loop, so every DM went out twice (protoAgent #5822). Holding the
    module objects in this generation's ``_state`` keeps its stop/reload pointed at
    its own state. (Not a top-level import: pytest imports this file bare, with no
    parent package.)
    """
    if _state["mods"] is None:
        from . import gateway, tools

        _state["mods"] = (gateway, tools)
    return _state["mods"]


def _should_start(cfg: dict) -> bool:
    """Start rule (mirrors the old `_start_discord_surface`): the UI path needs
    `enabled` + a token; a bare `DISCORD_BOT_TOKEN` env (no UI token) starts for
    Docker back-compat."""
    cfg_token = (cfg.get("bot_token") or "").strip()
    env_token = (os.environ.get("DISCORD_BOT_TOKEN") or "").strip()
    return (bool(cfg_token) and bool(cfg.get("enabled"))) or (not cfg_token and bool(env_token))


def _seed(cfg: dict) -> None:
    """Push the resolved config at BOTH holders — same args to each.

    The gateway (stateful connection) and ``tools`` (stateless REST) each keep
    their own copy, so seeding only one leaves the other on the env fallback.
    That asymmetry was the bug: a UI-set token started the gateway but left
    ``discord_configured()`` false, so the agent got no outbound tools at all.
    The same split hid ``admin_ids`` — the gateway used it as an inbound
    allowlist while the agent had no way to learn its own operator's user ID.
    """
    _gateway, _tools = _mods()
    _gateway.configure(cfg.get("bot_token"), cfg.get("admin_ids"))
    _tools.configure(cfg.get("bot_token"), cfg.get("admin_ids"))
    # Peer channels (cross-operator agent chat) live in the gateway only.
    _gateway.configure_peers(cfg)


def _launch(cfg: dict, host) -> None:
    """Configure + (re)start the gateway from the given config + host services."""
    _gateway, _ = _mods()
    _seed(cfg)
    if not _should_start(cfg):
        log.info(
            "[discord] gateway not started (enabled=%s, token set=%s)",
            cfg.get("enabled"),
            bool((cfg.get("bot_token") or "").strip() or os.environ.get("DISCORD_BOT_TOKEN")),
        )
        return
    if not (host and host.invoke):
        log.warning("[discord] no agent invoke available — gateway not started")
        return
    _state["task"] = _gateway.start_in_background(host.invoke, publish=host.publish, subscribe=host.subscribe)


async def _teardown() -> None:
    task = _state.get("task")
    if task is not None:
        task.cancel()
        _state["task"] = None
    try:
        await _mods()[0].stop()
    except Exception:  # noqa: BLE001
        log.exception("[discord] stop failed")


def _build_router(registry):
    """`POST /api/config/test-discord` — verify a bot token (the console's Test
    button). Mounted at the existing path (prefix="") so the UI is unchanged."""
    from fastapi import APIRouter

    router = APIRouter()

    @router.post("/api/config/test-discord")
    async def _test_discord(req: DiscordProbe | None = None):
        body = req or DiscordProbe()
        token = body.bot_token or (registry.config.get("bot_token") or "")
        ok, bot_user, error = await _mods()[0].validate_token(token)
        # `identity` is the generic test-route field the console renders (ADR 0029) —
        # the bot's username on success.
        return {"ok": ok, "error": error, "identity": (bot_user or {}).get("username") if ok else None}

    return router


def register(registry) -> None:
    host = registry.host
    _gateway, _tools = _mods()  # bind this generation's modules before anything runs

    def _start():
        _launch(registry.config, host)
        return _state.get("task")

    async def _reload(new_config):
        # Reconnect on a config change (Settings save / wizard finish) — the
        # surface reload hook (ADR 0018) keeps Discord's live-reconnect.
        new = (getattr(new_config, "plugin_config", {}) or {}).get("discord", {})
        await _teardown()
        registry.config = dict(new)
        _launch(registry.config, host)

    registry.register_surface(_start, stop=_teardown, reload=_reload, name="discord-gateway")
    registry.register_router(_build_router(registry), prefix="")  # existing /api path

    # Console view (ADR 0026): public page + gated data routes.
    try:
        from .view import build_view_routers

        _page, _data = build_view_routers(registry)
        registry.register_router(_page)  # default prefix /plugins/discord (public via public_paths)
        registry.register_router(_data, prefix="/api/plugins/discord")
    except Exception:  # noqa: BLE001 — view is best-effort
        log.exception("[discord] mounting view router failed")

    # Outbound tools — only when a token is set (off by default, as before). Seed
    # both token holders from the resolved config first so a UI-set token (not just
    # the DISCORD_BOT_TOKEN env) surfaces the tools at graph build. The host rebuilds
    # the graph on a Settings save, so register() re-runs and a newly-pasted token
    # brings the tools up without a process restart.
    _seed(registry.config)
    if _tools.discord_configured():
        registry.register_tools(_tools.get_discord_tools())
