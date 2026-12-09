"""Headless chain test: the real research proxy starts the real managed runtime.

``python e2e/chain/run_chain.py --runtime-root <dir> --proxy-root <dir>`` runs
one ACP chat through the packaged proxy and agent against local, standard-library
fakes of the plugin bridge, the managed backend and the IDE spool. Everything in
this package uses only the Python standard library, so it also runs on an arm64
Windows interpreter with no wheels installed.

Modules:

* :mod:`chain.launch` mirrors the plugin's launch contracts (agent argv, proxy
  manifest resolution, ACP host entry arguments and environment);
* :mod:`chain.fakes` holds the loopback fakes and the scripted model;
* :mod:`chain.acp_client` is the ACP host over the proxy's stdio;
* :mod:`chain.procs` inspects and cleans up process trees;
* :mod:`chain.report` collects named assertions and writes the report;
* :mod:`chain.driver` runs the two chats and evaluates them;
* :mod:`chain.stage` places CI-built or released inputs at the plugin's install paths.

``appcontrol.ps1`` (with ``build-policy.ps1``) enforces a Smart App Control
equivalent on a Windows runner; see ``policy/PROVENANCE.md``. Its ``report``
verdict (which CodeIntegrity 3077 events block a shipped file) is
:mod:`chain.ci_events`, so it is unit-tested without PowerShell.
"""
