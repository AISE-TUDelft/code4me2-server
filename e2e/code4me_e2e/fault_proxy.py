"""The telemetry fault proxy: the edge double's ``plain`` profile, plus the plugin's optional hop.

There is one proxy implementation in the harness, :class:`doubles.edge.EdgeDouble`
(``e2e/doubles/edge.py``). This module keeps the names the faults layer, the IDE-layer
steps and their tests import (``FaultProxy``, ``Rule``, ``Exchange``, ``MODES``,
``PluginHop``); ``Rule`` and ``Exchange`` *are* the edge double's classes.

:class:`FaultProxy` is :class:`~doubles.edge.EdgeDouble` with the ``plain`` profile by
default: no standing rules, no ``Server``/``CF-RAY`` branding and no edge deadline, so a
request goes through untouched unless a rule says otherwise. The modes the telemetry
tests use mean what they always meant (one :class:`Rule` each, matched per request in
the order they were added; no match forwards unchanged):

* ``pass``          forward unchanged;
* ``drop_request``  close the client connection before forwarding: the backend never
                    sees the request;
* ``drop_response`` forward, read the backend's full response (the backend has
                    committed), then close the client connection without a byte of it;
* ``status``        answer ``status`` (502, 503, 524, …; plain text ``error code: N``)
                    without forwarding, or the ``fixture`` named (``edge/cloudflare-524``…);
* ``delay``         wait ``delay_seconds`` and then forward;
* ``offline``       like ``drop_request`` for every matching request until the rule
                    expires (``for_seconds``): the network is gone.

The edge's own modes (``timeout``, ``ua_block``) and options (``fixture``,
``user_agent``, ``profile="cloudflare"``) are available here too. A rule can be limited
to a path prefix (the query string is ignored), a method, the next ``count`` matching
requests and a time window. Every request is in :attr:`FaultProxy.log` (a snapshot:
method, path without its query, action, statuses, time, User-Agent; never a body).

Folded on 2026-12-19 (hardening issue 21, readiness-platform issue 10). Compared with the
former standalone proxy: the upstream must be plain ``http://`` on loopback (the
disposable stack's ``base_url`` always is; the harness has no path to another host), a
dead upstream answers a plain-text 502, and ``log`` paths carry no query string.
"""
from __future__ import annotations

from typing import Any, Optional

from doubles.edge import MODES, EdgeDouble, Exchange, Rule

__all__ = ["MODES", "Exchange", "FaultProxy", "PluginHop", "Rule"]


class FaultProxy(EdgeDouble):
    """Forwards ``http://host:port`` to a loopback ``upstream`` applying the current rules."""

    def __init__(self, upstream: str, *, host: str = "127.0.0.1", port: int = 0, upstream_timeout: float = 60.0,
                 profile: str = "plain", edge_timeout_seconds: float = 100.0) -> None:
        super().__init__(upstream, host=host, port=port, upstream_timeout=upstream_timeout, profile=profile,
                         edge_timeout_seconds=edge_timeout_seconds)


class PluginHop:
    """The optional hop the IDE/plugin layers put between the plugin and the backend.

    Off (``stack.fault_proxy_port == 0``, the default): :attr:`url` is the
    scenario's ``base_url`` and nothing is started, so the gate behaves exactly
    as without it. On: a :class:`FaultProxy` listens on that port and forwards to
    ``base_url``; :attr:`proxy` is there for a step to add rules.
    """

    def __init__(self, scenario: Any) -> None:
        self._scenario = scenario
        self.proxy: Optional[FaultProxy] = None

    @property
    def enabled(self) -> bool:
        return bool(self._scenario.stack.fault_proxy_port)

    @property
    def url(self) -> str:
        return self.proxy.url if self.proxy is not None else str(self._scenario.base_url)

    def start(self) -> "PluginHop":
        if self.enabled and self.proxy is None:
            self.proxy = FaultProxy(str(self._scenario.base_url),
                                    port=int(self._scenario.stack.fault_proxy_port)).start()
        return self

    def stop(self) -> None:
        if self.proxy is not None:
            self.proxy.stop()
            self.proxy = None

    def __enter__(self) -> "PluginHop":
        return self.start()

    def __exit__(self, *_exc: Any) -> None:
        self.stop()
