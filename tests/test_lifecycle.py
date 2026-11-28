"""Surface lifecycle: exactly one delivery loop per running gateway (protoAgent #5822).

A hub reinstalled this plugin in place; the old teardown's lazy ``from .gateway import
stop`` resolved the NEW module, so the old delivery loop never stopped and every
proactive DM was posted twice.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys

from conftest import ROOT, FakeHost

_CFG = {"enabled": True, "bot_token": "test-token"}


async def _idle_gateway():
    await asyncio.Event().wait()


def _subscribe():
    async def _gen():
        await asyncio.Event().wait()
        yield {}  # pragma: no cover

    return _gen()


def _host():
    host = FakeHost()
    host.invoke = lambda *a, **k: None
    host.subscribe = _subscribe
    return host


def _load(name: str):
    """Load the plugin the way the host does on a (re)install: purge the package
    subtree from sys.modules, then exec ``__init__`` as a package."""
    for mod in [m for m in sys.modules if m == name or m.startswith(name + ".")]:
        sys.modules.pop(mod)
    spec = importlib.util.spec_from_file_location(name, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


async def test_old_teardown_after_reinstall_stops_its_own_delivery_loop(monkeypatch):
    name = "discord_reinstall_case"
    try:
        old = _load(name)
        old_gw = old._mods()[0]
        monkeypatch.setattr(old_gw, "_run_gateway", _idle_gateway)
        old._launch(dict(_CFG), _host())
        old_delivery = old_gw._delivery_task
        assert old_delivery is not None and not old_delivery.done()

        new = _load(name)  # reinstall: purge + re-exec while the old surface runs
        new_gw = new._mods()[0]
        assert new_gw is not old_gw

        await old._teardown()  # the host calls the OLD registration's stop
        await asyncio.wait({old_delivery}, timeout=1)
        assert old_delivery.done(), "old delivery loop leaked past its teardown"
        assert new_gw._delivery_task is None
    finally:
        for mod in [m for m in sys.modules if m == name or m.startswith(name + ".")]:
            sys.modules.pop(mod)


async def test_cancelling_the_gateway_task_stops_the_delivery_loop(monkeypatch):
    import discord.gateway as gw

    monkeypatch.setattr(gw, "_run_gateway", _idle_gateway)
    gw.configure("test-token", None)
    task = gw.start_in_background(lambda *a, **k: None, subscribe=_subscribe)
    delivery = gw._delivery_task
    task.cancel()
    await asyncio.wait({delivery}, timeout=1)
    assert delivery.done()
    await gw.stop()


async def test_a_second_start_never_runs_two_delivery_loops(monkeypatch):
    import discord.gateway as gw

    monkeypatch.setattr(gw, "_run_gateway", _idle_gateway)
    gw.configure("test-token", None)
    t1 = gw.start_in_background(lambda *a, **k: None, subscribe=_subscribe)
    first = gw._delivery_task
    t2 = gw.start_in_background(lambda *a, **k: None, subscribe=_subscribe)
    await asyncio.wait({first}, timeout=1)
    assert first.done()
    assert gw._delivery_task is not first and not gw._delivery_task.done()
    t1.cancel()
    t2.cancel()
    await gw.stop()
