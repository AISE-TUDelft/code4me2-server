#!/usr/bin/env python3
"""The Windows chain job's verdict: which claims each stage proved, and the gate.

Every stage step in ``windows-chain.yml`` runs with ``continue-on-error`` so one
failing stage never hides the others. This script reads the step outcomes
(``toJSON(steps)`` in ``--steps-env``) and the stage reports under
``--report-dir``, writes a Markdown summary (``GITHUB_STEP_SUMMARY`` and
``verdict.md``), and exits 1 when a gating stage did not succeed.

Variants (``--mode``):

* ``sac``: real Smart App Control on a Windows 11 client. Gates: the
  policy-free chain, provenance, the switch, the negative controls. Real SAC
  counts as biting only when all three hold (:func:`sac_conditions`): the A/B
  baseline before the switch blocked nothing, the switch was seen active (3099
  event or ``VerifiedAndReputableDesktop`` enforced afterwards), and the
  post-switch round blocked every control. Then: the Prepare-time checks, the
  positive controls, the chain and the event report under it. Otherwise: the
  custom-policy gates (fallback), with a ``::warning::``.
* ``custom``: the custom App Control policy. The ``reputation`` stage (signers
  + ISG) gates when Defender's cloud-delivered protection is on (the
  ``defender`` step's ``cloud`` output), else it only records (``::warning::``);
  the ``pinned-wheels`` stage (no ISG, hash rules for the wheel files) always gates.

The gate writes ``real_sac``, ``cloud``, ``claim`` and ``passed`` to
``GITHUB_OUTPUT``. ``claim`` is the reputation claim the leg proved:
``real-sac``, ``signers-isg-cloud`` or ``none``.

Other sub-commands: ``decide --mode`` (which enforced variant runs, written to
``GITHUB_ENV`` as ``CHAIN_SAC``/``CHAIN_CUSTOM``; the same rule as the gate) and
``claims`` (the final job: reads ``toJSON(needs)``, states which reputation claim
each leg proved, and fails when none did, or when a published runtime was tested
and real Smart App Control did not prove it).

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

CLAIMS: Dict[str, str] = {
    "plain": "No policy: the whole chat works on Windows (tools, PATHEXT .cmd shim, .\\tool.bat, Job Object hard "
             "kill, image names, nothing dropped on the way to the spool, LongPathsEnabled=0); the longest shipped "
             "path, staged at the IDE's default system directory for this runner's user, stays below the plugin's "
             "248-character guard.",
    "provenance": "The two launchers (renamed python.exe) are validly PSF-signed; every other shipped PE file is "
                  "byte-identical (SHA-256) to a file in the exact PyPI wheels the lock files name or in the "
                  "SHA-256-pinned python.org embeddable package (or validly signed); nothing else ships.",
    "sac-on": "Real Smart App Control (VerifiedAndReputableDesktop) was switched on in place.",
    "sac-negative": "Under real Smart App Control, never-seen unsigned code is refused (the controls ran).",
    "sac-prepare": "Under real Smart App Control, the first run of the runtime and proxy after the switch (before it "
                   "only the negative rounds ran there: the shipped PSF-signed launcher with the embeddable "
                   "python313.dll, _ctypes and libffi; no shipped third-party wheel native had loaded under it): the "
                   "study's "
                   "Prepare self-check (exit 0, no Application Control code, the release's runtime_version) and the "
                   "proxy --help preflight pass within the plugin's 60 s bounds.",
    "sac-positive": "Under real Smart App Control (cloud reputation, nothing pinned): the self-check through the "
                    "descriptor is ok and every native file the runtime and proxy load, loads.",
    "sac-chain": "Under real Smart App Control: the whole chat works (the external-command steps gate on "
                 "Microsoft-signed where.exe, cmd shims and ping; the runner's own Git is third-party and only "
                 "reported there).",
    "sac-events": "Under real Smart App Control: no 3077 block for any shipped file.",
    "sac-confirm": "After the chat, a fresh round of never-seen unsigned code is still blocked with 4551 by real "
                   "Smart App Control (it was enforcing from the biting round to the end).",
    "rep-enable": "Custom policy from the inbox SmartAppControl.xml (signers + ISG reputation) is enforced.",
    "rep-negative": "Under the custom policy, never-seen unsigned code is blocked with 4551 (the policy bites).",
    "rep-prepare": "Cloud reputation (signers + ISG only), the first run of the runtime and proxy under the policy: "
                   "the study's Prepare self-check (exit 0, no Application Control code, the release's "
                   "runtime_version) and the proxy --help preflight pass within the plugin's 60 s bounds.",
    "rep-positive": "Cloud reputation (Defender cloud protection on; signers + ISG only, no hash or path rule for "
                    "any shipped file): the self-check is ok and every native file the runtime and proxy load, loads.",
    "rep-chain": "Cloud reputation (signers + ISG only): the whole chat works.",
    "rep-events": "Cloud reputation (signers + ISG only): no 3077 block for any shipped file.",
    "pin": "A NEW base policy WITHOUT ISG (signers + runner paths only) plus hash allow rules ONLY for shipped files "
           "proven identical to the locked PyPI wheels or the SHA-256-pinned python.org embeddable package, never "
           "for the launchers; the reputation base is removed.",
    "pin-prepare": "Pinned wheels, no reputation, the first run under the pinned policy (not cold: the reputation "
                   "stage already ran every shipped native on this runner): the study's Prepare self-check (exit 0, "
                   "no Application Control code, the release's runtime_version) and the proxy --help preflight pass "
                   "within the plugin's 60 s bounds.",
    "pin-negative": "With the pinned rules, never-seen unsigned code is still blocked with 4551.",
    "pin-positive": "Pinned wheels, no reputation: the PSF-signed launchers run with no hash rule of their own "
                    "(provenance leaves them out of the pin set); the self-check is ok; every native file the "
                    "runtime and proxy load, loads.",
    "pin-chain": "Pinned wheels, no reputation: the whole chat works under enforcement.",
    "pin-events": "Pinned wheels, no reputation: no 3077 block for any shipped file.",
}
INFORMATIONAL: Dict[str, str] = {
    "defender": "Defender state; cloud-delivered protection (MAPS) and real-time monitoring switched on; ISG "
                "diagnostics. Its `cloud` output decides whether the reputation stage gates.",
    "sac-baseline": "Before the switch the same negative controls run; real SAC counts only when they blocked "
                    "nothing here (A/B).",
    "sac-unused": "Under real SAC: never-imported shipped natives (report only).",
    "rep-prepare": "Pure ISG reputation with cloud protection OFF: the Prepare-time checks, the first run under the "
                   "policy (report only).",
    "rep-positive": "Pure ISG reputation with cloud protection OFF: which shipped natives it vouches for (report only).",
    "rep-events": "Pure ISG reputation with cloud protection OFF: CodeIntegrity events (report only).",
    "rep-unused": "Cloud reputation: never-imported shipped natives (report only).",
    "pin-unused": "Pinned wheels: never-imported shipped natives (report only).",
    "verbose": "CodeIntegrity Verbose channel (3092: a file ISG did not vouch for).",
}
COMMON_GATES = ("plain", "provenance")
SAC_GATES = ("sac-on", "sac-negative")
SAC_BITE_GATES = ("sac-prepare", "sac-positive", "sac-chain", "sac-events", "sac-confirm")
REP_GATES = ("rep-enable", "rep-negative")
REP_CLOUD_GATES = ("rep-prepare", "rep-positive", "rep-chain", "rep-events")
PIN_GATES = ("pin", "pin-prepare", "pin-negative", "pin-positive", "pin-chain", "pin-events")
CUSTOM_GATES = REP_GATES + REP_CLOUD_GATES + PIN_GATES
PINNED_SCOPE = ("Pinned wheels proves: the launchers run with no hash rule (provenance leaves them out of the pin set "
                "by name and fails on any other shipped file byte-identical to one), so their PSF signature is what "
                "admits them; every other native file is an unmodified file of the locked PyPI wheels or the pinned "
                "python.org embeddable package; and the whole chat works under enforcement. The stripped-launcher "
                "negative control does not show the signature part (its appended bytes change the Authenticode "
                "hash too). It does NOT prove the cloud reputation of those wheel files: the reputation stage with "
                "cloud protection on (or real Smart App Control) does.")
#: The reputation claims a leg can prove (``claim`` output), and what each says.
REAL_SAC, SIGNERS_ISG_CLOUD, NO_CLAIM = "real-sac", "signers-isg-cloud", "none"
CLAIM_TEXT: Dict[str, str] = {
    REAL_SAC: "real Smart App Control on Windows 11 (A/B checked: the baseline blocked nothing, the switch was seen "
              "active, the post-switch round blocked every control) admitted the Prepare-time checks (their first run "
              "after the switch) within the plugin's bounds, every shipped native the runtime and proxy load, and "
              "the whole chat",
    SIGNERS_ISG_CLOUD: "signers + ISG reputation with Defender cloud-delivered protection on (custom policy from the "
                       "inbox SmartAppControl.xml, no rule for any shipped file) admitted the Prepare-time checks "
                       "(their first run under the policy) within the plugin's bounds, every shipped native the "
                       "runtime and proxy load, and the whole chat",
    NO_CLAIM: "no reputation claim: neither real Smart App Control nor signers + ISG with cloud protection on was "
              "proven on this leg",
}


def outcome(steps: Dict[str, Any], step: str) -> str:
    entry = steps.get(step)
    return str(entry.get("outcome")) if isinstance(entry, dict) else "not run"


def step_outputs(steps: Dict[str, Any], step: str) -> Dict[str, Any]:
    entry = steps.get(step)
    outputs = entry.get("outputs") if isinstance(entry, dict) else None
    return outputs if isinstance(outputs, dict) else {}


def sac_conditions(steps: Dict[str, Any]) -> Dict[str, bool]:
    """The three conditions under which the leg's blocks are real Smart App Control's.

    * ``baseline_clean``: the A/B baseline before the switch ran and blocked nothing with 4551;
    * ``switch_active``: ``sac on`` saw the 3099 activation or ``VerifiedAndReputableDesktop`` enforced after it;
    * ``post_switch_bites``: a post-switch round blocked every control with 4551.
    """
    switch = step_outputs(steps, "sac-on")
    return {
        "baseline_clean": step_outputs(steps, "sac-baseline").get("blocked_any") == "false",
        "switch_active": switch.get("activation_seen") == "true" or switch.get("active_after") == "true",
        "post_switch_bites": step_outputs(steps, "sac-negative").get("bites") == "true",
    }


def sac_bites(steps: Dict[str, Any]) -> bool:
    return all(sac_conditions(steps).values())


def cloud_on(steps: Dict[str, Any]) -> bool:
    return step_outputs(steps, "defender").get("cloud") == "true"


def claim(mode: str, steps: Dict[str, Any]) -> str:
    """The reputation claim this leg proved: every step of the claim succeeded."""
    if mode == "sac" and sac_bites(steps) and all(outcome(steps, step) == "success"
                                                   for step in SAC_GATES + SAC_BITE_GATES):
        return REAL_SAC
    if cloud_on(steps) and all(outcome(steps, step) == "success" for step in REP_GATES + REP_CLOUD_GATES):
        return SIGNERS_ISG_CLOUD
    return NO_CLAIM


def notices(mode: str, steps: Dict[str, Any]) -> List[str]:
    """``::warning::`` annotations: a green leg must say what it did NOT prove."""
    lines = []
    if mode == "sac" and not sac_bites(steps):
        missing = [name for name, held in sac_conditions(steps).items() if not held]
        lines.append("::warning title=Real Smart App Control not proven::Real Smart App Control did not bite on this "
                     f"leg (not met: {', '.join(missing)}); it fell back to the custom App Control policy and makes "
                     "no real-SAC claim.")
    custom_ran = mode == "custom" or not sac_bites(steps)
    if custom_ran and not cloud_on(steps):
        lines.append("::warning title=Cloud reputation not proven::Defender cloud-delivered protection could not be "
                     "turned on: the reputation stage (signers + ISG) only recorded, so this leg proves no "
                     "cloud-reputation claim (pinned wheels does not prove one).")
    return lines


def custom_gates(steps: Dict[str, Any]) -> Tuple[str, ...]:
    """Reputation gates only with cloud-delivered protection on; pinned wheels always."""
    return REP_GATES + (REP_CLOUD_GATES if cloud_on(steps) else ()) + PIN_GATES


def gates(mode: str, steps: Dict[str, Any]) -> Tuple[List[str], Optional[bool]]:
    """The gating steps for this variant, and whether real SAC bit (None outside ``sac``)."""
    if mode == "sac":
        bites = sac_bites(steps)
        return list(COMMON_GATES + SAC_GATES + (SAC_BITE_GATES if bites else custom_gates(steps))), bites
    if mode == "custom":
        return list(COMMON_GATES + custom_gates(steps)), None
    raise ValueError(f"unknown mode {mode!r}")


def failed_gates(mode: str, steps: Dict[str, Any]) -> List[str]:
    required, _ = gates(mode, steps)
    return [step for step in required if outcome(steps, step) != "success"]


def _load(path: Path) -> Optional[Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def chain_lines(label: str, path: Path) -> List[str]:
    document = _load(path)
    if not isinstance(document, dict):
        return [f"- **{label}**: no report ({path.name} missing)"]
    assertions = document.get("assertions") or []
    counts: Dict[str, int] = {}
    for assertion in assertions:
        counts[assertion.get("status")] = counts.get(assertion.get("status"), 0) + 1
    failed = [assertion.get("name") for assertion in assertions if assertion.get("status") == "FAIL"]
    passed = [assertion.get("name") for assertion in assertions if assertion.get("status") == "PASS"]
    lines = [f"- **{label}**: {document.get('result')} - {counts.get('PASS', 0)} passed, {counts.get('FAIL', 0)} "
             f"failed, {counts.get('SKIP', 0)} skipped, {counts.get('INFO', 0)} info"]
    if failed:
        lines.append(f"  - failed: {', '.join(failed)}")
    if passed:
        lines.append(f"  - passed: {', '.join(passed)}")
    for assertion in assertions:
        if assertion.get("status") == "INFO" and str(assertion.get("name", "")).startswith("tool."):
            lines.append(f"  - reported only: {assertion.get('name')}: {assertion.get('detail')}")
    return lines


#: What had already run on the runner when each stage's Prepare-time checks ran (how cold they are).
PREPARE_WARMTH: Dict[str, str] = {
    "real SAC": "first run of the runtime and proxy after the switch; since the switch only the negative rounds ran "
                "(the shipped launcher with python313.dll, _ctypes and libffi), no shipped third-party wheel native; "
                "the policy-free chain ran everything before the switch",
    "reputation": "first run of the runtime and proxy under the policy; the policy-free chain ran them before it",
    "pinned wheels": "first run under the pinned policy, NOT cold: the reputation stage ran every shipped native "
                     "on this runner before it",
}


def prepare_lines(label: str, path: Path) -> List[str]:
    document = _load(path)
    if not isinstance(document, dict):
        return []
    lines = [f"- **{label}** ({PREPARE_WARMTH.get(label, 'first run under this policy')}):"]
    for name, key in (("self-check", "self_check"), ("proxy --help preflight", "proxy_preflight")):
        step = document.get(key) or {}
        line = (f"  - {name}: {'ok' if step.get('ok') else 'FAILED'} in {step.get('seconds')} s wall-clock "
                f"(plugin bound {step.get('bound_seconds')} s; {step.get('outcome')}, exit {step.get('exit')})")
        if key == "self_check" and step.get("expected_version"):
            line += f"; runtime_version `{step.get('runtime_version')}`, the release's `{step['expected_version']}`"
        if step.get("failure"):
            line += f"; {step['failure']}"
        lines.append(line)
        if key == "self_check":
            for entry in (step.get("document") or {}).get("retried") or []:
                lines.append(f"    - refused once at the first evaluation, loaded on the self-check's retry after "
                             f"{entry.get('waited_seconds')} s: `{entry.get('module')}` (`{entry.get('file')}`)")
    return lines


def negative_lines(label: str, path: Path) -> List[str]:
    document = _load(path)
    if not isinstance(document, dict):
        return []
    rounds = document.get("rounds") or [document]
    lines = [f"- **{label}** (bites={str(document.get('bites')).lower()}, "
             f"blocked_any={str(document.get('blocked_any')).lower()}, {len(rounds)} round(s)):"]
    for number, earlier in enumerate(rounds[:-1], 1):
        outcomes = ", ".join(f"{item.get('outcome')}{'/' + str(item.get('winerror')) if item.get('winerror') else ''}"
                             for item in earlier.get("controls") or [])
        lines.append(f"  - round {number} at {earlier.get('at')} did not bite: {outcomes}")
    for control in document.get("controls") or []:
        verdict = control.get("outcome")
        if verdict == "exit":
            verdict = "ran"
        code = control.get("winerror")
        lines.append(f"  - {control.get('name')}: {verdict}" + (f" (Win32 error {code})" if code is not None else "")
                     + (f" (exit {control.get('exit')})" if control.get("exit") is not None else ""))
    return lines


def blocked_lines(label: str, path: Path) -> List[str]:
    document = _load(path)
    if not isinstance(document, dict):
        return []
    check = document.get("self_check") or {}
    self_check_doc = check.get("document") or {}
    lines = [f"- **{label}**: positive controls {'PASS' if document.get('ok') else 'FAIL'}; self-check "
             f"code={self_check_doc.get('code')} status={self_check_doc.get('status')}"]
    for tree, section in (document.get("trees") or {}).items():
        imports = section.get("imports") or []
        loads = section.get("must_load") or []
        lines.append(f"  - {tree}: imports {sum(1 for i in imports if i.get('ok'))}/{len(imports)}, must-load "
                     f"{sum(1 for i in loads if i.get('result') == 'loaded')}/{len(loads)}")
    for item in document.get("blocked_shipped") or []:
        lines.append(f"  - BLOCKED `{item.get('relative') or item.get('path')}` sha256 `{item.get('sha256')}` "
                     f"wheel `{item.get('wheel')}` ({item.get('tree')}, {item.get('via')})")
    return lines


def unused_lines(label: str, path: Path) -> List[str]:
    document = _load(path)
    if not isinstance(document, dict):
        return []
    lines = []
    for tree, section in (document.get("trees") or {}).items():
        lines.append(f"- **{label}** {tree}: never-imported natives probed {section.get('probed')}, loaded "
                     f"{section.get('loaded')}, blocked {len(section.get('blocked') or [])} (report only)")
    return lines


def event_lines(label: str, path: Path) -> List[str]:
    document = _load(path)
    if not isinstance(document, dict):
        return []
    events = document.get("events") or []
    counts: Dict[int, int] = {}
    for event in events:
        counts[event.get("id")] = counts.get(event.get("id"), 0) + 1
    lines = [f"- **{label}** since {document.get('since')}: {counts or 'no events'}"]
    for event in document.get("offending") or []:
        shipped = event.get("shipped") or {}
        lines.append(f"  - 3077 on shipped `{shipped.get('relative') or event.get('file')}` sha256 "
                     f"`{shipped.get('sha256')}` wheel `{shipped.get('wheel')}`")
    for event in document.get("recovered") or []:
        shipped = event.get("shipped") or {}
        recovered = event.get("recovered") or {}
        lines.append(f"  - 3077 on shipped `{shipped.get('relative') or event.get('file')}` sha256 "
                     f"`{shipped.get('sha256')}` wheel `{shipped.get('wheel')}`, refused at its first evaluation "
                     f"and loaded on the self-check's retry {recovered.get('waited_seconds')} s later (not a lasting "
                     "block)")
    return lines


def sac_switch_lines(path: Path) -> List[str]:
    document = _load(path)
    if not isinstance(document, dict):
        return []
    activation = document.get("activation") or {}
    lines = [f"- VerifiedAndReputablePolicyState {document.get('state_before')} -> {document.get('state_after')}; "
             f"VerifiedAndReputableDesktop enforced+authorized before={document.get('active_before')} "
             f"after={document.get('active_after')}; 3099 activation event seen={activation.get('seen')} "
             f"at {activation.get('time')}"]
    for policy in document.get("policies_after") or []:
        lines.append(f"  - after: {policy.get('FriendlyName')} IsEnforced={policy.get('IsEnforced')} "
                     f"IsAuthorized={policy.get('IsAuthorized')}")
    engagement = document.get("engagement")
    if isinstance(engagement, dict):
        probes = engagement.get("probes") or []
        blocked = [probe for probe in probes if probe.get("outcome") == "blocked" and probe.get("winerror") == 4551]
        actions = ", ".join(f"{action.get('action')} at {action.get('t')} s" for action in engagement.get("actions") or [])
        lines.append(f"  - took hold (uncounted probes): {str(engagement.get('engaged')).lower()} after "
                     f"{engagement.get('seconds')} s, {len(probes)} probe(s), first blocked at "
                     f"{blocked[0].get('t') if blocked else 'never'} s" + (f"; {actions}" if actions else ""))
    for when in ("before", "after"):
        diagnostics = document.get(f"diagnostics_{when}")
        if isinstance(diagnostics, dict):
            os_info = diagnostics.get("os") or {}
            lines.append(f"  - {when}: uptime {diagnostics.get('uptime_seconds')} s, build {os_info.get('CurrentBuild')}."
                         f"{os_info.get('UBR')}, services {diagnostics.get('services')}")
    events = document.get("events")
    if isinstance(events, dict) and events.get("counts") is not None:
        lines.append(f"  - CodeIntegrity Operational events, last 10 min: {events.get('counts')}")
    return lines


def defender_lines(path: Path, cloud: bool) -> List[str]:
    document = _load(path)
    if not isinstance(document, dict):
        return [f"Defender cloud-delivered protection on: {cloud} (no defender.json)"]

    def state(key: str) -> str:
        snapshot = document.get(key) or {}
        preferences = snapshot.get("preferences") or {}
        status = snapshot.get("status") or {}
        return (f"MAPSReporting={preferences.get('MAPSReporting')} "
                f"RealTimeProtection={status.get('RealTimeProtectionEnabled')} "
                f"TamperProtected={status.get('IsTamperProtected')}")

    return [f"Defender before: {state('before')}; after: {state('after')}; cloud-delivered protection on: "
            f"**{cloud}** (the reputation stage {'gates' if cloud else 'only records'})"]


def provenance_lines(path: Path) -> List[str]:
    document = _load(path)
    if not isinstance(document, dict):
        return []
    lines = [f"- PE files: {document.get('counts')}"]
    per_wheel: Dict[str, int] = {}
    for entry in document.get("files") or []:
        if entry.get("verdict") in ("wheel", "signed-archive"):
            kind = "signed" if entry.get("verdict") == "signed-archive" else "unsigned"
            per_wheel[f"{kind}, identical to `{entry.get('wheel')}`"] = per_wheel.get(
                f"{kind}, identical to `{entry.get('wheel')}`", 0) + 1
        elif entry.get("verdict") == "launcher":
            lines.append(f"  - launcher `{entry.get('root')}:{entry.get('relative')}` sha256 `{entry.get('sha256')}`: "
                         f"{entry.get('signature_status')} ({entry.get('signer')})")
        elif entry.get("verdict") != "signed":
            lines.append(f"  - {entry.get('verdict')}: `{entry.get('root')}:{entry.get('relative')}` "
                         f"sha256 `{entry.get('sha256')}`")
    for label, count in sorted(per_wheel.items()):
        lines.append(f"  - {label}: {count}")
    return lines


def stripped_scope(report_dir: Path) -> Optional[str]:
    """What the stripped-launcher control shows, as controls.py recorded it beside the control."""
    for relative in ("sac/negative.json", "reputation/negative.json", "pinned/negative.json"):
        document = _load(report_dir / relative)
        if not isinstance(document, dict):
            continue
        for control in document.get("controls") or []:
            if isinstance(control, dict) and control.get("shows"):
                return str(control["shows"])
    return None


def summary(mode: str, variant: str, steps: Dict[str, Any], report_dir: Path,
            runtime_tag: str = "") -> Tuple[bool, List[str]]:
    required, bites = gates(mode, steps)
    failed = failed_gates(mode, steps)
    proven = claim(mode, steps)
    lines = [f"## Windows chain verdict: {variant} ({mode})", ""]
    runtime = (f"published release `{runtime_tag}` (checked against its release manifest)" if runtime_tag
               else "built from this commit")
    lines.append(f"Runtime under test: {runtime}.")
    lines.append(f"**Reputation claim proven: `{proven}`** - {CLAIM_TEXT[proven]}.")
    lines.append("")
    if mode == "sac":
        conditions = sac_conditions(steps)
        held = ", ".join(f"{name}={str(value).lower()}" for name, value in conditions.items())
        if bites:
            lines.append("**Real Smart App Control was active and bit**: the baseline before the switch blocked "
                         "nothing, the switch was seen active, and every negative control was blocked with Win32 "
                         f"error 4551 after it ({held}).")
        else:
            lines.append(f"**Real Smart App Control did NOT bite** ({held}): nothing under it is claimed; the custom "
                         "enforced policy ran on this runner instead.")
        lines.append("")
    lines += ["| gate | claim | outcome |", "| --- | --- | --- |"]
    for step in required:
        lines.append(f"| `{step}` | {CLAIMS.get(step, '')} | {outcome(steps, step)} |")
    lines += ["", "| informational | what it shows | outcome |", "| --- | --- | --- |"]
    for step, text in INFORMATIONAL.items():
        if step in steps and step not in required:
            lines.append(f"| `{step}` | {text} | {outcome(steps, step)} |")
    lines += [""] + defender_lines(report_dir / "defender" / "defender.json", cloud_on(steps))
    if any(step in required for step in CUSTOM_GATES):
        lines += ["", f"_{PINNED_SCOPE}_"]
    lines += ["", "### Chats"]
    for label, name in (("no policy", "plain"), ("real Smart App Control", "sac"),
                        ("cloud reputation (signers + ISG)", "reputation"), ("pinned wheels, no ISG", "pinned")):
        if (report_dir / name / "report.json").exists() or name == "plain":
            lines += chain_lines(label, report_dir / name / "report.json")
    lines += ["", "### Provenance"] + provenance_lines(report_dir / "provenance" / "pe-provenance.json")
    section: List[str] = []
    section += sac_switch_lines(report_dir / "sac" / "switch.json")
    for label, relative in (("SAC baseline (before the switch)", "sac/baseline-negative.json"),
                            ("real SAC", "sac/negative.json"), ("real SAC, after the chat", "sac/confirm-negative.json"),
                            ("reputation", "reputation/negative.json"), ("pinned wheels", "pinned/negative.json")):
        section += negative_lines(label, report_dir / relative)
    if section:
        scope = stripped_scope(report_dir)
        lines += ["", "### Negative controls"] + section + ([f"  - _Stripped launcher: {scope}_"] if scope else [])
    section = []
    for label, relative in (("real SAC", "sac/prepare.json"), ("reputation", "reputation/prepare.json"),
                            ("pinned wheels", "pinned/prepare.json")):
        section += prepare_lines(label, report_dir / relative)
    if section:
        lines += ["", "### Prepare-time checks (the first run under each switch or policy)"] + section
    section = []
    for label, relative in (("real SAC", "sac/controls.json"), ("reputation (pure ISG)", "reputation/controls.json"),
                            ("pinned wheels", "pinned/controls.json")):
        section += blocked_lines(label, report_dir / relative)
    for label, relative in (("real SAC", "sac/unused.json"), ("reputation", "reputation/unused.json"),
                            ("pinned wheels", "pinned/unused.json")):
        section += unused_lines(label, report_dir / relative)
    if section:
        lines += ["", "### Positive controls and blocked shipped files"] + section
    section = []
    for label, relative in (("real SAC", "sac/events.json"), ("reputation", "reputation/events.json"),
                            ("pinned wheels", "pinned/events.json")):
        section += event_lines(label, report_dir / relative)
    if section:
        lines += ["", "### CodeIntegrity events"] + section
    lines += ["", f"**Result: {'PASS' if not failed else 'FAIL'}**"
              + (f" - failed gates: {', '.join(failed)}" if failed else "")]
    return not failed, lines


def decide(mode: str, steps: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Whether the real-SAC stages run (else the custom-policy stages), with the reasons."""
    conditions = sac_conditions(steps)
    sac = mode == "sac" and all(conditions.values())
    held = ", ".join(f"{name}={str(value).lower()}" for name, value in conditions.items())
    return sac, [f"mode={mode} ({held}): {'real Smart App Control stages' if sac else 'custom-policy stages'}"]


#: The reputation claims a summary accepts as proven.
PROVEN = (REAL_SAC, SIGNERS_ISG_CLOUD)


def claims_report(needs: Dict[str, Any], event_name: str = "", dispatch_tag: str = "") -> Tuple[bool, List[str]]:
    """The final job: which reputation claim each Windows leg proved, and whether that is enough.

    Fails when no leg proved a reputation claim (real Smart App Control, or signers + ISG
    with cloud protection on). Real Smart App Control specifically is required only for a
    release validation: a ``workflow_dispatch`` with ``runtimeTag``, for that tag. On a
    push or pull request the in-place switch may not take hold on the runner (run
    48432401543: activation logged, nothing blocked); a published runtime tested there
    without real SAC is a ``::warning::`` and a summary line, not a failure. Each leg's own
    gate is not repeated here (its job is already red or green).
    """
    validation = event_name == "workflow_dispatch" and bool(dispatch_tag)
    resolve = needs.get("resolve") if isinstance(needs.get("resolve"), dict) else {}
    chain = needs.get("chain-windows") if isinstance(needs.get("chain-windows"), dict) else {}
    try:
        legs = json.loads((resolve.get("outputs") or {}).get("matrix") or "{}").get("include") or []
    except (ValueError, AttributeError):
        legs = []
    outputs = chain.get("outputs") or {}
    rows = []
    for leg in legs:
        key = str(leg.get("key"))
        rows.append({
            "key": key, "variant": leg.get("variant"), "os": leg.get("os"), "mode": leg.get("mode"),
            "runtime_tag": leg.get("runtime_tag") or "",
            "claim": outputs.get(f"{key}_claim") or "unreported",
            "real_sac": outputs.get(f"{key}_real_sac") or "unreported",
            "cloud": outputs.get(f"{key}_cloud") or "unreported",
            "passed": outputs.get(f"{key}_passed") or "unreported",
        })
    failures = []
    if not rows:
        failures.append("no Windows chain leg was planned (did the resolve job fail?)")
    elif not any(row["claim"] in PROVEN for row in rows):
        failures.append("no Windows leg proved a reputation claim: neither real Smart App Control nor signers + ISG "
                        "with cloud protection on")
    warnings = []
    for tag in sorted({row["runtime_tag"] for row in rows if row["runtime_tag"]}):
        tagged = [row for row in rows if row["runtime_tag"] == tag and row["mode"] == "sac"]
        if not any(row["claim"] == REAL_SAC for row in tagged):
            took_hold = any(row["real_sac"] == "true" for row in tagged)
            problem = (f"the published runtime {tag} was tested, but real Smart App Control did not prove it "
                       + ("(the switch took hold, but a gate of the leg failed: see its summary)" if took_hold
                          else "(the in-place switch did not take hold on the runner)"))
            if validation and tag == dispatch_tag:
                failures.append(problem + "; a runtimeTag dispatch is a release validation and needs real SAC")
            else:
                warnings.append(problem + "; this run is not a release validation (dispatch with runtimeTag to "
                                "validate the release)")
    for row in rows:
        if row["key"] == "released" and row["passed"] == "false" and not validation:
            warnings.append(f"the published runtime {row['runtime_tag']} failed its own gates on {row['variant']} "
                            "(allowed to fail outside a release validation; see the leg's summary)")
    fell_back = [row["variant"] for row in rows if row["mode"] == "sac" and row["real_sac"] != "true"]
    results = ", ".join(f"{job}={entry.get('result', 'unknown')}" for job, entry in sorted(needs.items())
                        if job != "resolve" and isinstance(entry, dict))
    lines = ["## Windows chain: reputation claims", "",
             f"Job results: {results or 'none'} (each leg gates its own stages).", "",
             "| leg | runner | runtime | real SAC bit | cloud protection | claim proven | leg gates passed |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    for row in rows:
        runtime = f"published `{row['runtime_tag']}`" if row["runtime_tag"] else "built from this commit"
        lines.append(f"| {row['variant']} | {row['os']} | {runtime} | {row['real_sac']} | {row['cloud']} | "
                     f"`{row['claim']}` | {row['passed']} |")
    lines.append("")
    for row in rows:
        if row["claim"] in CLAIM_TEXT:
            lines.append(f"- {row['variant']}: {CLAIM_TEXT[row['claim']]}.")
    if fell_back:
        lines.append(f"- Real Smart App Control did not take hold on {', '.join(fell_back)}: "
                     "the leg(s) fell back to the custom App Control policy and claim no real SAC.")
    lines.append(f"- Gate: {'release validation (workflow_dispatch with runtimeTag ' + dispatch_tag + '): real SAC required for it' if validation else 'a reputation claim on any Windows leg is required; real SAC is reported, not required'}.")
    lines += [f"- Warning: {warning}." for warning in warnings]
    lines += ["", f"**Result: {'PASS' if not failures else 'FAIL'}**"]
    lines += [f"::warning title=Windows chain claims::{warning}" for warning in warnings]
    lines += [f"::error title=Windows chain claims::{failure}" for failure in failures]
    return not failures, lines


def _steps_from_env(variable: str) -> Optional[Dict[str, Any]]:
    try:
        value = json.loads(os.environ.get(variable) or "{}")
    except ValueError as error:
        print(f"verdict: {variable} is not JSON: {error}", file=sys.stderr)
        return None
    return value if isinstance(value, dict) else {}


def _append(variable: str, lines: Sequence[str]) -> None:
    target = os.environ.get(variable)
    if target:
        with open(target, "a", encoding="utf-8") as stream:
            for line in lines:
                stream.write(line + "\n")


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "decide":
        parser = argparse.ArgumentParser(prog="verdict.py decide")
        parser.add_argument("--mode", choices=("sac", "custom"), required=True)
        parser.add_argument("--steps-env", default="STEPS_JSON")
        args = parser.parse_args(argv[1:])
        steps = _steps_from_env(args.steps_env)
        if steps is None:
            return 2
        sac, lines = decide(args.mode, steps)
        print("\n".join(lines))
        _append("GITHUB_ENV", [f"CHAIN_SAC={str(sac).lower()}", f"CHAIN_CUSTOM={str(not sac).lower()}"])
        return 0
    if argv and argv[0] == "claims":
        parser = argparse.ArgumentParser(prog="verdict.py claims")
        parser.add_argument("--needs-env", default="NEEDS_JSON", help="environment variable holding toJSON(needs)")
        parser.add_argument("--event-name", default=os.environ.get("GITHUB_EVENT_NAME", ""),
                            help="github.event_name (default: GITHUB_EVENT_NAME)")
        parser.add_argument("--dispatch-tag", default=os.environ.get("CHAIN_DISPATCH_TAG", ""),
                            help="the runtimeTag input of a workflow_dispatch (default: CHAIN_DISPATCH_TAG)")
        args = parser.parse_args(argv[1:])
        needs = _steps_from_env(args.needs_env)
        if needs is None:
            return 2
        ok, lines = claims_report(needs, args.event_name.strip(), args.dispatch_tag.strip())
        text = "\n".join(lines) + "\n"
        print(text)
        _append("GITHUB_STEP_SUMMARY", [line for line in lines if not line.startswith("::")])
        return 0 if ok else 1
    if argv and argv[0] == "gate":
        argv = argv[1:]
    parser = argparse.ArgumentParser(prog="verdict.py", description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=("sac", "custom"), required=True)
    parser.add_argument("--variant", required=True)
    parser.add_argument("--report-dir", type=Path, required=True)
    parser.add_argument("--steps-env", default="STEPS_JSON", help="environment variable holding toJSON(steps)")
    parser.add_argument("--runtime-tag-env", default="CHAIN_RUNTIME_TAG",
                        help="environment variable naming the published runtime under test (empty: built)")
    args = parser.parse_args(argv)
    steps = _steps_from_env(args.steps_env)
    if steps is None:
        return 2
    runtime_tag = (os.environ.get(args.runtime_tag_env) or "").strip()
    ok, lines = summary(args.mode, args.variant, steps, args.report_dir, runtime_tag)
    text = "\n".join(lines) + "\n"
    print(text)
    for line in notices(args.mode, steps):
        print(line)
    args.report_dir.mkdir(parents=True, exist_ok=True)
    (args.report_dir / "verdict.md").write_text(text, encoding="utf-8")
    _append("GITHUB_STEP_SUMMARY", [text.rstrip("\n")])
    real_sac = args.mode == "sac" and sac_bites(steps)
    _append("GITHUB_OUTPUT", [f"real_sac={str(real_sac).lower()}", f"cloud={str(cloud_on(steps)).lower()}",
                              f"claim={claim(args.mode, steps)}", f"passed={str(ok).lower()}"])
    return 0 if ok else 1


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(errors="backslashreplace")
    raise SystemExit(main())
