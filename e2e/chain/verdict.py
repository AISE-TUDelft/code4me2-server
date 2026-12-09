#!/usr/bin/env python3
"""The Windows chain job's verdict: which claims each stage proved, and the gate.

Every stage step in ``windows-chain.yml`` runs with ``continue-on-error`` so one
failing stage never hides the others. This script reads the step outcomes
(``toJSON(steps)`` in ``--steps-env``) and the stage reports under
``--report-dir``, writes a Markdown summary (``GITHUB_STEP_SUMMARY`` and
``verdict.md``), and exits 1 when a gating stage did not succeed.

Variants (``--mode``):

* ``sac``: real Smart App Control on a Windows 11 client. Gates: the
  policy-free chain, provenance, the switch, the negative controls. When the
  switch bites: positive controls, the chain and the event report under it.
  When it does not bite: the custom-policy gates (fallback).
* ``custom``: the custom App Control policy. The ``reputation`` stage (signers
  + ISG) gates when Defender's cloud-delivered protection is on (the
  ``defender`` step's ``cloud`` output), else it only records; the
  ``pinned-wheels`` stage (no ISG, hash rules for the wheel files) always gates.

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
             "kill, image names, path lengths with LongPathsEnabled=0).",
    "provenance": "The two launchers (renamed python.exe) are validly PSF-signed; every other shipped PE file is "
                  "byte-identical (SHA-256) to a file in the exact PyPI wheels the lock files name or in the "
                  "SHA-256-pinned python.org embeddable package (or validly signed); nothing else ships.",
    "sac-on": "Real Smart App Control (VerifiedAndReputableDesktop) was switched on in place.",
    "sac-negative": "Under real Smart App Control, never-seen unsigned code is refused (the controls ran).",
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
    "rep-positive": "Cloud reputation (Defender cloud protection on; signers + ISG only, no hash or path rule for "
                    "any shipped file): the self-check is ok and every native file the runtime and proxy load, loads.",
    "rep-chain": "Cloud reputation (signers + ISG only): the whole chat works.",
    "rep-events": "Cloud reputation (signers + ISG only): no 3077 block for any shipped file.",
    "pin": "A NEW base policy WITHOUT ISG (signers + runner paths only) plus hash allow rules ONLY for shipped files "
           "proven identical to the locked PyPI wheels or the SHA-256-pinned python.org embeddable package, never "
           "for the launchers; the reputation base is removed.",
    "pin-negative": "With the pinned rules, never-seen unsigned code is still blocked with 4551.",
    "pin-positive": "Pinned wheels, no reputation: the PSF-signed launcher is trusted by its signature; the "
                    "self-check is ok; every native file the runtime and proxy load, loads.",
    "pin-chain": "Pinned wheels, no reputation: the whole chat works under enforcement.",
    "pin-events": "Pinned wheels, no reputation: no 3077 block for any shipped file.",
}
INFORMATIONAL: Dict[str, str] = {
    "defender": "Defender state; cloud-delivered protection (MAPS) and real-time monitoring switched on; ISG "
                "diagnostics. Its `cloud` output decides whether the reputation stage gates.",
    "sac-baseline": "Before the switch the same negative controls run (A/B: the switch causes the blocks).",
    "sac-unused": "Under real SAC: never-imported shipped natives (report only).",
    "rep-positive": "Pure ISG reputation with cloud protection OFF: which shipped natives it vouches for (report only).",
    "rep-events": "Pure ISG reputation with cloud protection OFF: CodeIntegrity events (report only).",
    "rep-unused": "Cloud reputation: never-imported shipped natives (report only).",
    "pin-unused": "Pinned wheels: never-imported shipped natives (report only).",
    "verbose": "CodeIntegrity Verbose channel (3092: a file ISG did not vouch for).",
}
COMMON_GATES = ("plain", "provenance")
SAC_GATES = ("sac-on", "sac-negative")
SAC_BITE_GATES = ("sac-positive", "sac-chain", "sac-events", "sac-confirm")
REP_GATES = ("rep-enable", "rep-negative")
REP_CLOUD_GATES = ("rep-positive", "rep-chain", "rep-events")
PIN_GATES = ("pin", "pin-negative", "pin-positive", "pin-chain", "pin-events")
CUSTOM_GATES = REP_GATES + REP_CLOUD_GATES + PIN_GATES
PINNED_SCOPE = ("Pinned wheels proves: our launchers are trusted by their PSF signature (never pinned; the same bytes "
                "without the signature are blocked), every other native file is an unmodified file of the locked PyPI "
                "wheels or the pinned python.org embeddable package, and the whole chat works under enforcement. It does NOT prove the cloud "
                "reputation of those wheel files: the reputation stage with cloud protection on (or real Smart App "
                "Control on the owner's machine) does.")


def outcome(steps: Dict[str, Any], step: str) -> str:
    entry = steps.get(step)
    return str(entry.get("outcome")) if isinstance(entry, dict) else "not run"


def sac_bites(steps: Dict[str, Any]) -> bool:
    entry = steps.get("sac-negative") or {}
    return (entry.get("outputs") or {}).get("bites") == "true"


def cloud_on(steps: Dict[str, Any]) -> bool:
    entry = steps.get("defender") or {}
    return (entry.get("outputs") or {}).get("cloud") == "true"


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


def negative_lines(label: str, path: Path) -> List[str]:
    document = _load(path)
    if not isinstance(document, dict):
        return []
    rounds = document.get("rounds") or [document]
    lines = [f"- **{label}** (bites={str(document.get('bites')).lower()}, {len(rounds)} round(s)):"]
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


def summary(mode: str, variant: str, steps: Dict[str, Any], report_dir: Path) -> Tuple[bool, List[str]]:
    required, bites = gates(mode, steps)
    failed = failed_gates(mode, steps)
    lines = [f"## Windows chain verdict: {variant} ({mode})", ""]
    if mode == "sac":
        if bites:
            lines.append("**Real Smart App Control was active and bit**: every negative control was blocked with "
                         "Win32 error 4551 after the switch (see the baseline before it).")
        else:
            lines.append("**Real Smart App Control did NOT bite** (or its controls could not run): nothing under it "
                         "is claimed; the custom enforced policy ran on this runner instead.")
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
        lines += ["", "### Negative controls"] + section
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


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="verdict.py", description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=("sac", "custom"), required=True)
    parser.add_argument("--variant", required=True)
    parser.add_argument("--report-dir", type=Path, required=True)
    parser.add_argument("--steps-env", default="STEPS_JSON", help="environment variable holding toJSON(steps)")
    args = parser.parse_args(argv)
    try:
        steps = json.loads(os.environ.get(args.steps_env) or "{}")
    except ValueError as error:
        print(f"verdict: {args.steps_env} is not JSON: {error}", file=sys.stderr)
        return 2
    ok, lines = summary(args.mode, args.variant, steps, args.report_dir)
    text = "\n".join(lines) + "\n"
    print(text)
    args.report_dir.mkdir(parents=True, exist_ok=True)
    (args.report_dir / "verdict.md").write_text(text, encoding="utf-8")
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as stream:
            stream.write(text)
    return 0 if ok else 1


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(errors="backslashreplace")
    raise SystemExit(main())
