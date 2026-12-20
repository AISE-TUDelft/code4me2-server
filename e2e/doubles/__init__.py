"""Deterministic doubles the readiness gate runs against, in the standard library.

* :mod:`doubles.fixtures` — the add-only library of error responses;
* :mod:`doubles.model` — the scripted OpenAI-compatible model (scenario files);
* :mod:`doubles.edge` — a Cloudflare-like reverse proxy for the model-call path.

Nothing here imports :mod:`chain` or :mod:`code4me_e2e`, so both can use it, and
nothing here can reach a host other than loopback.
"""
