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

Windows enforcement (``.github/workflows/windows-chain.yml``):

* :mod:`chain.provenance`: every shipped PE file is signed or a locked PyPI wheel file;
* :mod:`chain.controls`: negative/positive controls, the real Smart App Control switch
  and the CodeIntegrity event report (Python, so it also works under real SAC);
  ``probe_natives.py`` runs inside the shipped launchers for it;
* :mod:`chain.ci_events`: which 3077 events block a shipped file;
* :mod:`chain.verdict`: the per-leg gate and step summary;
* ``appcontrol.ps1`` (with ``build-policy.ps1``): the custom App Control policy
  (``enable``, ``pin``, ``disable``) and the signature/Defender inputs; see
  ``policy/PROVENANCE.md``.
"""
