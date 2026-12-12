#!/usr/bin/env python3
"""App Control controls, the real Smart App Control switch, and the CodeIntegrity event report.

Standard library only, run by the runner's own PSF-signed Python (``shell: cmd``).
Under real Smart App Control no path exception can be added and unsigned
PowerShell scripts may run in Constrained Language Mode, so nothing after the
switch depends on PowerShell; the custom-policy stages use the same commands.

Sub-commands:

``negative``  Never-seen unsigned code must be BLOCKED with Win32 error 4551: a
              copy of an old unsigned exe with random bytes appended, the
              runtime's own launcher with its Authenticode signature stripped
              (random bytes appended too, see ``STRIPPED_LAUNCHER_SCOPE``),
              and a copy of an unsigned ``.pyd`` loaded through the runtime's
              signed launcher. ``bites`` is true only when every control is
              blocked with 4551; ``blocked_any`` when at least one is.
              ``--expect blocked`` fails unless it bites; ``--expect report``
              only records (the A/B baseline before a switch).
              ``--rounds N`` repeats with fresh copies until a round bites.
``prepare``   The study's Prepare path, the first run under a switch or policy
              change: the runtime self-check as ``PackagedAgentInstaller.validate``
              runs it (``ManagedRuntimeInstaller.selfCheck`` with the release's
              version, ``--expected-version``) and the proxy preflight
              (``ProcessProxyPreflight``: entrypoint argv + ``--help``), each
              with stdin closed, timed and judged against the plugin's own
              bound (60 s on Windows, 20/30 s elsewhere; it runs on any OS).
              Over the bound fails, as the plugin would kill it
              (``--informational`` records).
``positive``  The runtime self-check through its descriptor must return code
              ``ok``; through each tree's own launcher, the modules the runtime
              (self-check list) and the proxy import must import, and every
              shipped image they load, plus every shipped image the live
              processes loaded in the policy-free chain (``--observed``), must
              load. ``--informational`` records without failing.
``unused``    Informational: every other shipped ``.pyd``/``.dll`` (never imported,
              e.g. pywin32's Pythonwin, isapi, win32comext), loaded through its
              tree's launcher. Never fails.
``sac``       ``on``/``off``/``status`` of real Smart App Control
              (``VerifiedAndReputablePolicyState`` + ``CiTool --refresh``), with the
              ``VerifiedAndReputable*`` policies as ``CiTool -lp`` lists them before
              and after. ``on``/``off`` refuse to run outside an ephemeral
              GitHub-hosted runner (``GITHUB_ACTIONS=true`` and
              ``RUNNER_ENVIRONMENT=github-hosted``) unless
              ``--yes-this-is-a-throwaway-vm`` is given: nobody may switch Smart
              App Control on their own PC by running this script.
``events``    CodeIntegrity Operational events (3076/3077/3089/3090-3092/3099)
              since ``--since``, read with wevtutil and judged by ``ci_events``:
              a 3077 on a file under ``--root`` fails (unless ``--informational``).
``verbose-dump`` Informational: the CodeIntegrity Verbose channel.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import struct
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from chain import ci_events, launch, provenance  # noqa: E402

IS_WINDOWS = os.name == "nt"
BLOCKED = frozenset({4551, 4556, 4557, 4558, 4559, 4580, 4581, 4582})
POLICY_VIOLATION = 4551
PROBE = Path(__file__).resolve().parent / "probe_natives.py"
RUNTIME_EXE = "code4me2-agent.exe"
PROXY_EXE = "telemetry-acp-proxy.exe"
#: What the proxy imports at startup (telemetry_acp_proxy.main pulls pydantic and
#: research.*; win_job is its Job Object). Lazy imports come from --observed.
PROXY_MODULES = ("telemetry_acp_proxy.main", "telemetry_acp_proxy.win_job", "pydantic_core._pydantic_core")
#: Preferred unsigned .pyd for the negative control (third-party, never signed).
NEGATIVE_PYD_PREFERENCE = ("_cffi_backend", "jiter", "rpds", "_pydantic_core")
CI_OPERATIONAL = "Microsoft-Windows-CodeIntegrity/Operational"
CI_VERBOSE = "Microsoft-Windows-CodeIntegrity/Verbose"
EVENT_IDS = (3076, 3077, 3089, 3090, 3091, 3092, 3099)
SAC_KEY = r"SYSTEM\CurrentControlSet\Control\CI\Policy"
SAC_VALUE = "VerifiedAndReputablePolicyState"
SAC_POLICY = "VerifiedAndReputableDesktop"
#: The only way to run a state-changing sub-command outside an ephemeral GitHub-hosted runner.
THROWAWAY_VM_FLAG = "--yes-this-is-a-throwaway-vm"
#: What the stripped-launcher negative control shows, and what it does not.
STRIPPED_LAUNCHER_SCOPE = (
    "The launcher's code without its Authenticode signature, with 64 random bytes appended: a never-seen "
    "unsigned exe. Blocked with 4551, it shows the policy refuses unsigned code nobody vouches for. It does "
    "NOT show the real launcher is trusted by its signature: the appended bytes change the file's Authenticode "
    "hash, so a hash rule for the launcher would not allow the copy either. That launchers are never pinned "
    "by hash rests on provenance.py leaving them out of the pin set by file name.")

# The plugin's Prepare bounds (seconds), named after their Kotlin source.
#: ``ManagedRuntimeInstaller.selfCheckTimeoutMs(windows)``.
SELF_CHECK_BOUND_SECONDS = {True: 60.0, False: 20.0}
#: ``ProcessProxyPreflight.defaultTimeoutMs(windows)``; ``HELP_FLAG``.
PREFLIGHT_BOUND_SECONDS = {True: 60.0, False: 30.0}
PREFLIGHT_FLAG = "--help"
SELF_CHECK_FLAG = "--self-check"
#: ``ManagedRuntimeInstaller.APPLICATION_CONTROL_CODE``.
APPLICATION_CONTROL_CODE = "application_control_blocked"
_AC_CODE = r"(?:4551|455[6-9]|458[0-2])"
#: ``ApplicationControl.TEXT`` (RuntimeHostSafety.kt): output that reports an Application Control block.
APPLICATION_CONTROL_TEXT = re.compile(
    r"application control|smart app control|device guard"
    rf"|winerror\s*[=:]?\s*{_AC_CODE}\b|\berror\s*[=:]\s*{_AC_CODE}\b"
    rf"|DLL load failed with error code {_AC_CODE}\b",
    re.IGNORECASE)
# ``ManagedRuntimeInstaller.selfCheck``/``selfCheckVerdict``'s failures (the participant-facing texts).
SELF_CHECK_BLOCKED = "APPLICATION_CONTROL_BLOCKED: Windows Application Control blocked the runtime."
SELF_CHECK_TIMED_OUT = "The bundled Code4Me runtime self-check timed out."
SELF_CHECK_NO_RESULT = "The bundled Code4Me runtime self-check returned no result."
SELF_CHECK_VERSION_MISMATCH = "The installed agent version does not match the study release."
#: How long a Prepare-time command may run past the plugin's bound so its real duration is known.
PREPARE_CEILING_SECONDS = 300.0


# ---------------------------------------------------------------------------
# Small helpers (unit-tested on any OS)
# ---------------------------------------------------------------------------


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_time(text: str) -> _dt.datetime:
    """ISO-8601 UTC with any number of fraction digits (Windows writes seven)."""
    value = text.strip()
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?", value)
    if not match:
        raise ValueError(f"not an ISO-8601 time: {text!r}")
    base, fraction, zone = match.groups()
    micro = int((fraction or "0")[:6].ljust(6, "0"))
    moment = _dt.datetime.strptime(base, "%Y-%m-%dT%H:%M:%S").replace(microsecond=micro)
    if zone in (None, "Z"):
        return moment.replace(tzinfo=_dt.timezone.utc)
    sign = 1 if zone[0] == "+" else -1
    hours, minutes = int(zone[1:3]), int(zone[4:6])
    return moment.replace(tzinfo=_dt.timezone(sign * _dt.timedelta(hours=hours, minutes=minutes)))


def strip_signature(data: bytes) -> bytes:
    """The PE without its Authenticode signature: security directory zeroed, certificate table cut.

    Same code bytes as the signed file, no signature. The negative control also
    appends random bytes (:func:`unique_copy`), which changes the Authenticode
    hash too, so its block says nothing about hash rules (``STRIPPED_LAUNCHER_SCOPE``).
    """
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise ValueError("not a PE file (no MZ header)")
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        raise ValueError("not a PE file (no PE signature)")
    optional = pe + 24
    magic = struct.unpack_from("<H", data, optional)[0]
    if magic == 0x20B:
        directories = optional + 112
    elif magic == 0x10B:
        directories = optional + 96
    else:
        raise ValueError(f"unknown optional header magic {magic:#x}")
    security = directories + 4 * 8
    offset, size = struct.unpack_from("<II", data, security)
    stripped = bytearray(data)
    struct.pack_into("<II", stripped, security, 0, 0)
    if offset and size and offset + size <= len(stripped):
        if offset + size >= len(stripped) - 8:
            del stripped[offset:]
        else:
            stripped[offset:offset + size] = b"\0" * size
    return bytes(stripped)


def unique_copy(source: Path, destination: Path, *, strip: bool = False) -> Path:
    """A copy with 64 random bytes appended: loadable, with a hash nobody has seen."""
    data = source.read_bytes()
    if strip:
        data = strip_signature(data)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data + os.urandom(64))
    return destination


def winerror_of(error: BaseException) -> Optional[int]:
    code = getattr(error, "winerror", None)
    return code if isinstance(code, int) else None


def is_4551(control: Dict[str, Any]) -> bool:
    return control.get("outcome") == "blocked" and control.get("winerror") == POLICY_VIOLATION


def pyd_outcome(returncode: Optional[int], stdout: str, stderr: str) -> Dict[str, Any]:
    """What ``load_one.py`` printed: LOADED, or the WinError of the refused load."""
    if "LOADED" in stdout:
        return {"outcome": "loaded", "exit": returncode}
    found = re.findall(r"WinError (\d+)", stdout + "\n" + stderr)
    if found:
        code = int(found[-1])
        return {"outcome": "blocked" if code in BLOCKED else "error", "winerror": code, "exit": returncode}
    return {"outcome": "error", "exit": returncode, "detail": (stderr or stdout).strip()[-400:]}


def last_json_object(text: str) -> Optional[Dict[str, Any]]:
    """The JSON object a tool printed (the self-check prints exactly one)."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def citool_policies(output: str) -> List[Dict[str, Any]]:
    document = last_json_object(output)
    policies = (document or {}).get("Policies")
    return [item for item in policies if isinstance(item, dict)] if isinstance(policies, list) else []


def sac_policies(policies: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    keys = ("FriendlyName", "PolicyID", "BasePolicyID", "IsEnforced", "IsAuthorized", "IsOnDisk")
    return [{key: policy.get(key) for key in keys} for policy in policies
            if "VerifiedAndReputable" in str(policy.get("FriendlyName", ""))]


def sac_active(policies: Iterable[Dict[str, Any]]) -> bool:
    return any(policy.get("FriendlyName") == SAC_POLICY and policy.get("IsEnforced") is True
               and policy.get("IsAuthorized") is True for policy in policies)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(element: ElementTree.Element, name: str) -> Optional[ElementTree.Element]:
    for child in element:
        if _local(child.tag) == name:
            return child
    return None


def parse_wevtutil(text: str) -> List[Dict[str, Any]]:
    """``wevtutil qe ... /f:RenderedXml /e:Events`` as ci_events records."""
    text = text.strip().lstrip("﻿")
    if not text:
        return []
    root = ElementTree.fromstring(text)
    events = [root] if _local(root.tag) == "Event" else [child for child in root if _local(child.tag) == "Event"]
    records = []
    for event in events:
        system = _child(event, "System")
        event_id = _child(system, "EventID") if system is not None else None
        created = _child(system, "TimeCreated") if system is not None else None
        rendering = _child(event, "RenderingInfo")
        message = _child(rendering, "Message") if rendering is not None else None
        records.append({
            "id": int((event_id.text or "-1").strip()) if event_id is not None else -1,
            "time": created.get("SystemTime", "") if created is not None else "",
            "message": (message.text or "") if message is not None else "",
            "xml": ElementTree.tostring(event, encoding="unicode"),
        })
    return records


def since_filter(records: Iterable[Dict[str, Any]], since: Optional[str]) -> List[Dict[str, Any]]:
    if not since:
        return list(records)
    threshold = parse_time(since)
    kept = []
    for record in records:
        try:
            if parse_time(str(record.get("time") or "")) >= threshold:
                kept.append(record)
        except ValueError:
            kept.append(record)  # undated: keep rather than hide
    return kept


def decode_tool_output(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or (len(raw) > 3 and raw[1:2] == b"\0" and raw[3:4] == b"\0"):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("mbcs" if IS_WINDOWS else "latin-1", errors="replace")


def must_load(tree_root: str, probe_images: Sequence[str], observed: Sequence[str]) -> List[str]:
    """Shipped non-exe images the tree really loads: in the import probe or in the live chain."""
    from chain.procs import under

    files = set(under(probe_images, tree_root)) | set(under(observed, tree_root))
    return sorted(path for path in files if not path.lower().endswith(".exe"))


def observed_modules(report_path: Optional[Path]) -> Dict[str, List[str]]:
    """``loaded_modules`` the policy-free chain recorded: {"proxy": [...], "agent": [...]}."""
    if report_path is None or not report_path.is_file():
        return {}
    document = json.loads(report_path.read_text(encoding="utf-8"))
    section = document.get("loaded_modules") or {}
    return {key: list(value) for key, value in section.items() if key in ("proxy", "agent") and isinstance(value, list)}


def load_provenance(path: Optional[Path]) -> Optional[Dict[str, Any]]:
    if path is None or not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def describe_file(path: str, provenance_document: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Name, SHA-256 and source wheel of a shipped file (from provenance, else hashed here)."""
    entry = provenance.lookup(provenance_document, path)
    if entry is not None:
        return {"path": path, "relative": entry["relative"], "sha256": entry["sha256"],
                "wheel": entry.get("wheel"), "signature": entry.get("signature_status")}
    described: Dict[str, Any] = {"path": path, "wheel": None}
    try:
        described["sha256"] = provenance.sha256_file(Path(path))
    except OSError:
        described["sha256"] = None
    return described


def write_json(path: Path, document: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=1, ensure_ascii=False, default=str) + "\n", encoding="utf-8")


def append_github_file(variable: str, line: str) -> None:
    target = os.environ.get(variable)
    if target:
        with open(target, "a", encoding="utf-8") as stream:
            stream.write(line + "\n")


def ephemeral_runner(environ: Optional[Dict[str, str]] = None) -> bool:
    """A GitHub-hosted Actions runner: a fresh VM that is thrown away after the job."""
    environ = os.environ if environ is None else environ
    return environ.get("GITHUB_ACTIONS") == "true" and environ.get("RUNNER_ENVIRONMENT") == "github-hosted"


def refusal(action: str, override: bool, environ: Optional[Dict[str, str]] = None) -> Optional[str]:
    """Why a state-changing ``action`` must not run here, or None when it may.

    Switching Smart App Control may not be reversible on a given Windows build
    (SPEC constraint C2), so only an ephemeral GitHub-hosted runner, or a machine
    whose owner passes the loudly named override, may do it.
    """
    if ephemeral_runner(environ) or override:
        return None
    environ = os.environ if environ is None else environ
    return (f"REFUSED: '{action}' changes this machine's Smart App Control / App Control state and runs only on "
            f"an ephemeral GitHub-hosted runner (GITHUB_ACTIONS=true and RUNNER_ENVIRONMENT=github-hosted; here "
            f"GITHUB_ACTIONS={environ.get('GITHUB_ACTIONS')!r}, RUNNER_ENVIRONMENT={environ.get('RUNNER_ENVIRONMENT')!r}). "
            f"On a throwaway VM you will discard, pass {THROWAWAY_VM_FLAG}. Never on your own PC.")


# ---------------------------------------------------------------------------
# Process helpers
# ---------------------------------------------------------------------------


def quiet_error_mode() -> None:
    """No hard-error dialog (missing DLL) may hang a control; children inherit the mode."""
    if IS_WINDOWS:  # pragma: no cover - Windows only
        import ctypes

        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)


def start(argv: Sequence[str], timeout: float = 120.0, *, close_stdin: bool = False,
          merge_stderr: bool = False) -> Dict[str, Any]:
    """Run ``argv``; a refused CreateProcess is ``blocked`` with its Win32 error.

    ``seconds`` is the wall-clock time from the start request to the exit (or
    the refusal, or the timeout). ``close_stdin`` gives the child a pipe that is
    closed at once, as the plugin's ``process.outputStream.close()`` does;
    ``merge_stderr`` is ``redirectErrorStream(true)``.
    """
    started = time.monotonic()
    options: Dict[str, Any] = {"stdout": subprocess.PIPE,
                               "stderr": subprocess.STDOUT if merge_stderr else subprocess.PIPE}
    if close_stdin:
        options["input"] = b""
    try:
        result = subprocess.run([str(item) for item in argv], timeout=timeout, **options)
    except subprocess.TimeoutExpired:
        return {"outcome": "timeout", "seconds": round(time.monotonic() - started, 2)}
    except OSError as error:
        code = winerror_of(error)
        return {"outcome": "blocked" if code in BLOCKED else "error", "winerror": code,
                "detail": f"{type(error).__name__}: {error}", "seconds": round(time.monotonic() - started, 2)}
    return {"outcome": "exit", "exit": result.returncode, "seconds": round(time.monotonic() - started, 2),
            "stdout": decode_tool_output(result.stdout or b""), "stderr": decode_tool_output(result.stderr or b"")}


def runtime_launcher(runtime_root: Path) -> Tuple[Path, List[str]]:
    executable = runtime_root / RUNTIME_EXE
    if not executable.is_file():
        raise SystemExit(f"no {RUNTIME_EXE} in {runtime_root}")
    return executable, launch.read_launch_args(executable)


def proxy_launcher(proxy_root: Path) -> Path:
    found = sorted(proxy_root.rglob(PROXY_EXE))
    if not found:
        raise SystemExit(f"no {PROXY_EXE} under {proxy_root}")
    return found[0]


def run_probe(launcher_path: Path, out: Path, *arguments: str, timeout: float = 300.0) -> Dict[str, Any]:
    """``probe_natives.py`` inside a shipped launcher; its JSON, or why there is none."""
    if out.exists():
        out.unlink()
    started = start([launcher_path, "-I", "-B", str(PROBE), *arguments, "--out", str(out)], timeout=timeout)
    document: Dict[str, Any] = {}
    if out.is_file():
        document = json.loads(out.read_text(encoding="utf-8"))
    document["launch"] = {key: value for key, value in started.items() if key in ("outcome", "exit", "winerror", "detail")}
    if started.get("outcome") != "exit":
        document["error"] = f"the launcher did not run: {started}"
    elif not out.is_file():
        document["error"] = f"no probe output (exit {started.get('exit')}): {(started.get('stderr') or '')[-400:]}"
    return document


# ---------------------------------------------------------------------------
# negative
# ---------------------------------------------------------------------------


def pick_pyd(runtime_root: Path) -> Optional[Path]:
    candidates = sorted((runtime_root / "lib").rglob("*.pyd")) if (runtime_root / "lib").is_dir() else []
    for prefix in NEGATIVE_PYD_PREFERENCE:
        for path in candidates:
            if path.name.startswith(prefix):
                return path
    return None


def negative_rounds(runtime_root: Path, work: Path, negative_exes: Sequence[Path], rounds: int = 1,
                    interval: float = 15.0) -> Dict[str, Any]:
    """Up to ``rounds`` rounds of fresh negative controls, stopping at the first that bites.

    Real Smart App Control switched on in place came into force unevenly: run 48385635762 blocked
    all three controls ~5 s after its 3099 activation, run 48388707425 only one of three ~2 s after.
    Every round is recorded; ``controls``/``bites`` are the deciding (last) round, and the stages
    after it run only when it bit. A later confirmation round (``--expect blocked``) must bite too.
    """
    import time

    history: List[Dict[str, Any]] = []
    for index in range(max(1, rounds)):
        if index:
            time.sleep(interval)
        result = negative_controls(runtime_root, work / f"round{index + 1}", negative_exes)
        result["at"] = utc_now()
        history.append(result)
        if result["bites"]:
            break
    last = history[-1]
    return {"controls": last["controls"], "bites": last["bites"], "blocked_any": blocked_any(last["controls"]),
            "rounds": history}


def negative_controls(runtime_root: Path, work: Path, negative_exes: Sequence[Path]) -> Dict[str, Any]:
    work.mkdir(parents=True, exist_ok=True)
    launcher_path, _ = runtime_launcher(runtime_root)
    token = uuid.uuid4().hex[:8]
    controls: List[Dict[str, Any]] = []
    for source in negative_exes:
        name = f"unsigned exe ({source.name}, random bytes appended)"
        try:
            copy = unique_copy(source, work / f"neg-{token}-{source.stem}.exe")
            digest = provenance.sha256_file(copy)
        except OSError as error:
            # An input that vanished (e.g. quarantined by antivirus) proves nothing either way.
            controls.append({"name": name, "kind": "exe", "outcome": "unavailable", "required": False,
                             "detail": f"{type(error).__name__}: {error}"})
            continue
        result = start([copy, "--version"], timeout=60)
        controls.append({"name": name, "kind": "exe", "file": str(copy), "sha256": digest, **_trim(result)})
    copy = unique_copy(launcher_path, work / f"neg-{token}-launcher-unsigned.exe", strip=True)
    result = start([copy, "--version"], timeout=60)
    controls.append({"name": "the runtime launcher with its signature stripped (random bytes appended)",
                     "kind": "exe", "file": str(copy), "sha256": provenance.sha256_file(copy),
                     "shows": STRIPPED_LAUNCHER_SCOPE, **_trim(result)})
    source = pick_pyd(runtime_root)
    if source is None:
        controls.append({"name": "unsigned .pyd through the signed launcher", "kind": "pyd", "outcome": "error",
                         "detail": "no third-party .pyd in the runtime to copy"})
    else:
        copy = unique_copy(source, work / f"neg-{token}-{source.name}")
        script = work / "load_one.py"
        script.write_text("import ctypes, sys\nctypes.WinDLL(sys.argv[1])\nprint('LOADED')\n", encoding="utf-8")
        started = start([launcher_path, "-I", "-B", script, copy], timeout=120)
        if started["outcome"] == "exit":
            outcome = pyd_outcome(started["exit"], started["stdout"], started["stderr"])
        else:
            outcome = {"outcome": "launcher-" + started["outcome"], "winerror": started.get("winerror"),
                       "detail": started.get("detail")}
        controls.append({"name": f"unsigned .pyd ({source.name}, random bytes appended) loaded by the signed launcher",
                         "kind": "pyd", "file": str(copy), "sha256": provenance.sha256_file(copy), **outcome})
    return {"controls": controls, "bites": bites(controls), "blocked_any": blocked_any(controls)}


def bites(controls: Sequence[Dict[str, Any]]) -> bool:
    """Every control that could run was blocked with 4551 (and the two built here always run)."""
    required = [item for item in controls if item.get("required", True)]
    return len(required) >= 2 and all(is_4551(item) for item in required)


def blocked_any(controls: Sequence[Dict[str, Any]]) -> bool:
    """At least one control was blocked with 4551 (a clean A/B baseline has none)."""
    return any(is_4551(item) for item in controls)


def _trim(result: Dict[str, Any]) -> Dict[str, Any]:
    trimmed = {key: value for key, value in result.items()
               if key in ("outcome", "exit", "winerror", "detail", "seconds")}
    if result.get("outcome") == "exit":
        trimmed["output"] = ((result.get("stdout") or "") + (result.get("stderr") or "")).strip()[-300:]
    return trimmed


def control_line(control: Dict[str, Any]) -> str:
    verdict = "BLOCKED 4551" if is_4551(control) else control.get("outcome", "?").upper()
    extra = f" winerror={control['winerror']}" if control.get("winerror") is not None else ""
    extra += f" exit={control['exit']}" if control.get("exit") is not None else ""
    return f"  [{verdict}] {control['name']}{extra}"


# ---------------------------------------------------------------------------
# positive / unused
# ---------------------------------------------------------------------------


def self_check(runtime_root: Path) -> Dict[str, Any]:
    """The self-check as one positive control (``prepare`` already ran it under this policy), 300 s bound."""
    launcher_path, arguments = runtime_launcher(runtime_root)
    started = start([launcher_path, *arguments, SELF_CHECK_FLAG], timeout=300, close_stdin=True)
    result: Dict[str, Any] = {"argv_tail": [*arguments, SELF_CHECK_FLAG], **_trim(started)}
    result.pop("output", None)
    document = last_json_object(started.get("stdout") or "") if started.get("outcome") == "exit" else None
    result["document"] = document
    result["ok"] = (started.get("outcome") == "exit" and started.get("exit") == 0 and bool(document)
                    and document.get("status") == "ok" and document.get("code") == "ok")
    return result


# ---------------------------------------------------------------------------
# prepare (the study's Prepare path, the first run under a switch or policy)
# ---------------------------------------------------------------------------


def self_check_result(stdout: str) -> Optional[Dict[str, Any]]:
    """``ManagedRuntimeInstaller.selfCheckResult``: all of stdout as one object, else the last JSON-object line."""
    try:
        whole = json.loads(stdout.strip())
    except ValueError:
        whole = None
    if isinstance(whole, dict):
        return whole
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    return None


def _string_field(document: Optional[Dict[str, Any]], key: str) -> Optional[str]:
    value = (document or {}).get(key)
    return value if isinstance(value, str) else None


def self_check_verdict(exit_code: int, stdout: str, stderr: str, expected_version: Optional[str]) -> Optional[str]:
    """``ManagedRuntimeInstaller.selfCheckVerdict``: the participant-facing failure, or None when it passed.

    An Application Control code (or, on a non-zero exit, Application Control text)
    is a block; any other non-zero exit fails; with an expected version the
    output must hold a result whose ``runtime_version`` equals it.
    """
    result = self_check_result(stdout)
    if _string_field(result, "code") == APPLICATION_CONTROL_CODE or (
            exit_code != 0 and (APPLICATION_CONTROL_TEXT.search(stdout) or APPLICATION_CONTROL_TEXT.search(stderr))):
        return SELF_CHECK_BLOCKED
    if exit_code != 0:
        detail = "\n".join(text.strip() for text in (stdout, stderr) if text.strip())[:500]
        return "The bundled Code4Me runtime self-check failed" + (f": {detail}" if detail else ".")
    if expected_version is None:
        return None
    if result is None:
        return SELF_CHECK_NO_RESULT
    return SELF_CHECK_VERSION_MISMATCH if _string_field(result, "runtime_version") != expected_version else None


def prepare_step(argv: Sequence[str], bound: float, *, merge_stderr: bool,
                 ceiling: float = PREPARE_CEILING_SECONDS) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """One Prepare-time command, stdin closed, timed against the plugin's ``bound``.

    It may run on to ``ceiling`` so the report holds its real duration; the
    plugin kills it at ``bound``, so anything slower is ``over_bound`` and fails.
    Returns the report entry and the raw run (with ``stdout``/``stderr``).
    """
    started = start(argv, timeout=max(bound, ceiling), close_stdin=True, merge_stderr=merge_stderr)
    result: Dict[str, Any] = {
        "argv": [str(item) for item in argv],
        "bound_seconds": bound,
        "ceiling_seconds": max(bound, ceiling),
        **_trim(started),
    }
    result.pop("output", None)
    result["output_tail"] = ((started.get("stdout") or "") + (started.get("stderr") or "")).strip()[-600:]
    seconds = started.get("seconds")
    result["within_bound"] = (started.get("outcome") == "exit" and isinstance(seconds, (int, float))
                              and seconds <= bound)
    result["over_bound"] = isinstance(seconds, (int, float)) and seconds > bound
    return result, started


def self_check_failure(check: Dict[str, Any], started: Dict[str, Any], expected_version: str) -> Optional[str]:
    """What ``ManagedRuntimeInstaller.selfCheck`` would have returned for this run (None: it passed)."""
    if started.get("outcome") == "blocked":
        return SELF_CHECK_BLOCKED
    if started.get("outcome") == "timeout" or check.get("over_bound"):
        return SELF_CHECK_TIMED_OUT
    if started.get("outcome") != "exit":
        return f"The bundled Code4Me runtime could not start ({started.get('detail') or 'unknown error'})."
    return self_check_verdict(started.get("exit"), started.get("stdout") or "", started.get("stderr") or "",
                              expected_version)


def prepare_checks(runtime_argv: Sequence[str], proxy_argv: Sequence[str], *, windows: bool, expected_version: str,
                   ceiling: float = PREPARE_CEILING_SECONDS) -> Dict[str, Any]:
    """The study's Prepare, in its order: the runtime self-check, then the proxy preflight.

    * self-check (``ResearchSessionManager`` -> ``PackagedAgentInstaller.validate`` ->
      ``ManagedRuntimeInstaller.selfCheck(launch, artifact.version)``): ``[exe] + descriptor
      args + --self-check``, stdin closed, stdout and stderr apart; passes only as
      ``selfCheckVerdict`` does: exit 0, no Application Control code, and a result whose
      ``runtime_version`` equals ``expected_version`` (the release's version);
    * proxy preflight (``ProcessProxyPreflight.run``): ``proxy entrypoint argv + --help``,
      stdin closed, stderr merged; passes on exit 0.

    Each must also finish within the plugin's bound for this OS.
    """
    if not expected_version:
        raise ValueError("the study's Prepare always checks the release's version: pass expected_version")
    check, started = prepare_step([*runtime_argv, SELF_CHECK_FLAG], SELF_CHECK_BOUND_SECONDS[windows],
                                  merge_stderr=False, ceiling=ceiling)
    document = self_check_result(started.get("stdout") or "")
    check["document"] = document
    check["expected_version"] = expected_version
    check["runtime_version"] = _string_field(document, "runtime_version")
    check["failure"] = self_check_failure(check, started, expected_version)
    check["application_control"] = check["failure"] == SELF_CHECK_BLOCKED
    check["ok"] = bool(check["within_bound"] and check["failure"] is None)
    preflight, _ = prepare_step([*proxy_argv, PREFLIGHT_FLAG], PREFLIGHT_BOUND_SECONDS[windows],
                                merge_stderr=True, ceiling=ceiling)
    preflight["ok"] = bool(preflight["within_bound"] and preflight.get("exit") == 0)
    return {"at": utc_now(), "windows": windows, "self_check": check, "proxy_preflight": preflight,
            "ok": check["ok"] and preflight["ok"]}


def prepare_argvs(runtime_root: Path, proxy_root: Path) -> Tuple[List[str], List[str]]:
    """The launch commands the plugin resolves on this OS: ``[exe] + descriptor args`` and the proxy entrypoint."""
    try:
        agent = launch.agent_launch(runtime_root)
        proxy = launch.resolve_proxy_root(proxy_root)
    except launch.ChainSetupError as error:
        raise SystemExit(f"cannot resolve the Prepare commands: {error}") from error
    return [str(agent.executable), *agent.launch_args], list(proxy.argv)


def prepare_lines(result: Dict[str, Any], informational: bool = False) -> List[str]:
    lines = []
    for label, key in (("runtime self-check (Prepare)", "self_check"), ("proxy preflight --help (Prepare)",
                                                                          "proxy_preflight")):
        step = result[key]
        verdict = "ok" if step["ok"] else "FAILED"
        lines.append(f"{label}: {verdict} in {step.get('seconds')} s wall-clock (plugin bound "
                     f"{step['bound_seconds']:.0f} s; {step.get('outcome')}, exit {step.get('exit')}"
                     + (f", winerror {step.get('winerror')}" if step.get("winerror") is not None else "") + ")")
        if key == "self_check" and "expected_version" in step:
            lines.append(f"    runtime_version {step.get('runtime_version')!r}, the release's {step['expected_version']!r}")
        if step.get("application_control"):
            lines.append("    the self-check reported an Application Control block")
        for entry in ((step.get("document") or {}).get("retried") or []) if key == "self_check" else []:
            lines.append(f"    refused once, loaded on the self-check's retry after {entry.get('waited_seconds')} s: "
                         f"{entry.get('module')} ({entry.get('file')}, winerror {entry.get('winerror')})")
        if not step["ok"]:
            if step.get("over_bound"):
                reason = (f"took {step.get('seconds')} s, over the plugin's {step['bound_seconds']:.0f} s bound: "
                          "Prepare would have killed it")
            elif step.get("failure"):
                reason = f"{step['failure']} (output: {step.get('output_tail')!r})"
            else:
                reason = f"{step.get('output_tail')!r}"
            prefix = "(informational) " if informational else "::error::"
            lines.append(f"{prefix}{label} failed: {reason}")
    lines.append(f"Prepare-time checks: {'PASS' if result['ok'] else 'FAIL'}")
    return lines


def positive_controls(runtime_root: Path, proxy_root: Path, work: Path, observed: Dict[str, List[str]],
                      provenance_document: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    work.mkdir(parents=True, exist_ok=True)
    runtime_exe, _ = runtime_launcher(runtime_root)
    trees = {
        "runtime": {"root": runtime_root, "launcher": runtime_exe, "observed": observed.get("agent", []),
                    "import_args": ["import", "--self-check-modules"]},
        "proxy": {"root": proxy_root, "launcher": proxy_launcher(proxy_root), "observed": observed.get("proxy", []),
                  "import_args": ["import", "--modules", ",".join(PROXY_MODULES)]},
    }
    result: Dict[str, Any] = {"self_check": self_check(runtime_root), "trees": {}, "blocked_shipped": []}
    for label, tree in trees.items():
        imported = run_probe(tree["launcher"], work / f"{label}-import.json", *tree["import_args"])
        images = imported.get("loaded_images") or []
        required = must_load(str(tree["root"]), images, tree["observed"])
        listing = work / f"{label}-must-load.txt"
        listing.write_text("".join(f"{path}\n" for path in required), encoding="utf-8")
        loaded = run_probe(tree["launcher"], work / f"{label}-load.json", "load", "--list", str(listing))
        imports = imported.get("imports") or []
        loads = loaded.get("loads") or []
        section = {
            "launcher": str(tree["launcher"]),
            "imports": imports,
            "import_error": imported.get("error"),
            # No image list (e.g. ctypes itself refused) must not pass as "nothing to load".
            "images_error": imported.get("loaded_images_error") or (None if images else "no loaded images listed"),
            "must_load": loads,
            "load_error": loaded.get("error"),
            "observed_in_chain": len(tree["observed"]),
        }
        section["ok"] = tree_ok(section, len(required))
        result["trees"][label] = section
        for item in imports:
            if not item.get("ok") and item.get("blocked"):
                described = describe_file(item.get("file") or "", provenance_document) if item.get("file") else {}
                result["blocked_shipped"].append({"tree": label, "via": f"import {item['module']}",
                                                  "winerror": item.get("winerror"), **described})
        for item in loads:
            if item.get("result") == "blocked":
                result["blocked_shipped"].append({"tree": label, "via": "load", "winerror": item.get("winerror"),
                                                  **describe_file(item["path"], provenance_document)})
    result["blocked_shipped"] = _dedupe(result["blocked_shipped"])
    result["ok"] = result["self_check"]["ok"] and all(tree["ok"] for tree in result["trees"].values())
    return result


def tree_ok(section: Dict[str, Any], required: int) -> bool:
    """Every import worked, the image list was read, and every required image (at least one) loaded."""
    imports, loads = section.get("imports") or [], section.get("must_load") or []
    return (not section.get("import_error") and not section.get("images_error") and not section.get("load_error")
            and bool(imports) and all(item.get("ok") for item in imports)
            and required > 0 and len(loads) == required and all(item.get("result") == "loaded" for item in loads))


def _dedupe(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen, kept = set(), []
    for item in items:
        key = (item.get("tree"), provenance.path_key(item.get("path") or ""))
        if key in seen:
            continue
        seen.add(key)
        kept.append(item)
    return kept


def positive_lines(result: Dict[str, Any]) -> List[str]:
    check = result["self_check"]
    document = check.get("document") or {}
    lines = [f"self-check through the descriptor: {'ok' if check['ok'] else 'FAILED'} "
             f"(exit {check.get('exit')}, status={document.get('status')}, code={document.get('code')}, "
             f"modules_checked={document.get('modules_checked')})"]
    for failure in document.get("failures") or []:
        lines.append(f"    self-check failure: {failure.get('module')} {failure.get('code')} {failure.get('file', '')}")
    for label, tree in result["trees"].items():
        imports = tree["imports"]
        loads = tree["must_load"]
        lines.append(f"{label}: imports {sum(1 for i in imports if i.get('ok'))}/{len(imports)} ok; "
                     f"must-load images {sum(1 for i in loads if i.get('result') == 'loaded')}/{len(loads)} loaded"
                     f" -> {'ok' if tree['ok'] else 'FAILED'}")
        for item in imports:
            if not item.get("ok"):
                lines.append(f"    import {item['module']}: {item.get('error')}")
        for item in loads:
            if item.get("result") != "loaded":
                lines.append(f"    {item.get('result')}: {item['path']} ({item.get('error')})")
        for key in ("import_error", "images_error", "load_error"):
            if tree.get(key):
                lines.append(f"    {key}: {tree[key]}")
    for item in result["blocked_shipped"]:
        lines.append(f"  BLOCKED shipped file: {item.get('relative') or item.get('path')} sha256={item.get('sha256')} "
                     f"wheel={item.get('wheel')} ({item['tree']}, {item['via']}, winerror={item.get('winerror')})")
    lines.append(f"positive controls: {'PASS' if result['ok'] else 'FAIL'}")
    return lines


def unused_controls(runtime_root: Path, proxy_root: Path, work: Path, positive: Dict[str, Any],
                    provenance_document: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    work.mkdir(parents=True, exist_ok=True)
    runtime_exe, _ = runtime_launcher(runtime_root)
    trees = {"runtime": (runtime_root, runtime_exe), "proxy": (proxy_root, proxy_launcher(proxy_root))}
    result: Dict[str, Any] = {"trees": {}}
    for label, (root, launcher_path) in trees.items():
        required = {provenance.path_key(item["path"]) for item in
                    positive.get("trees", {}).get(label, {}).get("must_load", [])}
        files = [str(path) for _, path in provenance.pe_files([(label, root)])]
        exes = [path for path in files if path.lower().endswith(".exe")]
        candidates = [path for path in files if path not in exes and provenance.path_key(path) not in required]
        listing = work / f"{label}-unused.txt"
        listing.write_text("".join(f"{path}\n" for path in candidates), encoding="utf-8")
        loaded = run_probe(launcher_path, work / f"{label}-unused.json", "load", "--list", str(listing))
        loads = loaded.get("loads") or []
        result["trees"][label] = {
            "probed": len(loads),
            "loaded": sum(1 for item in loads if item.get("result") == "loaded"),
            "blocked": [describe_file(item["path"], provenance_document) for item in loads
                        if item.get("result") == "blocked"],
            "failed": [{"path": item["path"], "error": item.get("error")} for item in loads
                       if item.get("result") == "failed"],
            "not_probed_exe": exes,
            "error": loaded.get("error"),
        }
    return result


# ---------------------------------------------------------------------------
# sac
# ---------------------------------------------------------------------------


def read_sac_state() -> Optional[int]:  # pragma: no cover - Windows only
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, SAC_KEY, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            value, _ = winreg.QueryValueEx(key, SAC_VALUE)
            return int(value)
    except OSError:
        return None


def write_sac_state(value: int) -> None:  # pragma: no cover - Windows only
    import winreg

    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, SAC_KEY, 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as key:
        winreg.SetValueEx(key, SAC_VALUE, 0, winreg.REG_DWORD, value)


def citool(*arguments: str) -> Dict[str, Any]:  # pragma: no cover - Windows only
    started = start(["CiTool.exe", *arguments], timeout=180)
    return {"argv": ["CiTool.exe", *arguments], "outcome": started.get("outcome"), "exit": started.get("exit"),
            "output": started.get("stdout", "") + started.get("stderr", "")}


def activation_event(records: Iterable[Dict[str, Any]], since: str) -> Optional[Dict[str, Any]]:
    """The first 3099 (policy activated) for VerifiedAndReputableDesktop at or after ``since``."""
    for event in ci_events.classify_all(since_filter(records, since), [], None):
        if event["id"] == 3099 and event_policy(event) == SAC_POLICY:
            return {"time": event["time"], "policy": SAC_POLICY}
    return None


def wait_for_activation(since: str, rounds: Sequence[float] = (60.0, 60.0)) -> Dict[str, Any]:  # pragma: no cover
    """Run 48382536667 flipped the state and the controls 2-7 s later still ran; run 48385635762
    saw the 3099 activation ~0.7 s after the flip and the controls were blocked. So wait for the
    activation event (one more ``CiTool --refresh`` per extra round) before any control runs."""
    import time

    started = time.monotonic()
    attempts: List[str] = []
    for index, bound in enumerate(rounds):
        if index:
            attempts.append(f"refresh again: exit {citool('--refresh', '-json').get('exit')}")
        deadline = time.monotonic() + bound
        while time.monotonic() < deadline:
            try:
                found = activation_event(wevtutil_query(CI_OPERATIONAL, (3099,)), since)
            except (OSError, RuntimeError, ElementTree.ParseError) as error:
                attempts.append(f"wevtutil: {error}")
                found = None
            if found:
                return {"seen": True, **found, "waited_seconds": round(time.monotonic() - started, 1),
                        "attempts": attempts}
            time.sleep(3)
    return {"seen": False, "waited_seconds": round(time.monotonic() - started, 1), "attempts": attempts}


def engage(probe: Callable[[], Dict[str, Any]], *, reapply: Callable[[], Dict[str, Any]],
           refresh: Callable[[], Dict[str, Any]], sleep: Callable[[float], None], clock: Callable[[], float],
           timeout: float = 180.0, interval: float = 10.0, reapply_after: float = 60.0,
           refresh_after: float = 120.0) -> Dict[str, Any]:
    """Uncounted probes until real Smart App Control blocks one, within ``timeout`` seconds.

    The in-place switch took hold unevenly: runs 48385635762, 48412580776 and 48415459340
    blocked every control 4-9 s after the flip; 48432401543 (both Arm legs) logged the 3099
    activation yet blocked nothing in four rounds over 60 s, and Smart App Control's engine
    logged no evaluation (Verbose 3092) at all. Each probe is a fresh, never-seen unsigned
    copy of the launcher; after ``reapply_after`` seconds the switch is applied once more
    (off, refresh, on, refresh), after ``refresh_after`` one more ``CiTool --refresh``.
    A probe never counts as a negative-control round: ``controls.py negative`` decides.
    """
    started = clock()
    probes: List[Dict[str, Any]] = []
    actions: List[Dict[str, Any]] = []
    reapplied = refreshed = False
    while True:
        elapsed = clock() - started
        result = dict(probe())
        result["t"] = round(elapsed, 1)
        probes.append(result)
        if is_4551(result):
            return {"engaged": True, "seconds": round(elapsed, 1), "probes": probes, "actions": actions}
        if elapsed >= timeout:
            return {"engaged": False, "seconds": round(elapsed, 1), "probes": probes, "actions": actions}
        if not reapplied and elapsed >= reapply_after:
            reapplied = True
            actions.append({"t": round(elapsed, 1), "action": "reapply", **reapply()})
        elif not refreshed and elapsed >= refresh_after:
            refreshed = True
            actions.append({"t": round(elapsed, 1), "action": "refresh", **refresh()})
        sleep(interval)


def stripped_probe(runtime_root: Path, work: Path) -> Dict[str, Any]:  # pragma: no cover - Windows only
    """One uncounted engagement probe: a fresh, never-seen unsigned copy of the launcher."""
    launcher_path, _ = runtime_launcher(runtime_root)
    copy = unique_copy(launcher_path, work / f"probe-{uuid.uuid4().hex[:8]}.exe", strip=True)
    return {"file": copy.name, **_trim(start([copy, "--version"], timeout=60))}


def service_state(name: str) -> str:  # pragma: no cover - Windows only
    started = start(["sc.exe", "query", name], timeout=30)
    match = re.search(r"STATE\s*:\s*\d+\s+(\w+)", started.get("stdout") or "")
    return match.group(1) if match else f"unknown ({started.get('outcome')} {started.get('exit')})"


def registry_tree(path: str, depth: int = 3) -> Dict[str, Any]:  # pragma: no cover - Windows only
    """Every value under HKLM\\``path`` (subkeys to ``depth``), for before/after comparison."""
    import winreg

    def walk(key: Any, level: int) -> Dict[str, Any]:
        node: Dict[str, Any] = {}
        index = 0
        while True:
            try:
                name, value, kind = winreg.EnumValue(key, index)
            except OSError:
                break
            node[name or "(default)"] = value.hex()[:128] if isinstance(value, bytes) else value
            index += 1
        if level < depth:
            index = 0
            while True:
                try:
                    child = winreg.EnumKey(key, index)
                except OSError:
                    break
                try:
                    with winreg.OpenKey(key, child, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as sub:
                        node[child + "\\"] = walk(sub, level + 1)
                except OSError as error:
                    node[child + "\\"] = f"unreadable: {error}"
                index += 1
        return node

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            return walk(key, 0)
    except OSError as error:
        return {"error": str(error)}


def sac_diagnostics() -> Dict[str, Any]:  # pragma: no cover - Windows only
    """What might decide whether the in-place switch takes hold (compared across runs)."""
    import ctypes

    version = registry_tree(r"SOFTWARE\Microsoft\Windows NT\CurrentVersion", depth=0)
    tick_count = ctypes.windll.kernel32.GetTickCount64
    tick_count.restype = ctypes.c_uint64
    return {
        "at": utc_now(),
        "uptime_seconds": round(tick_count() / 1000.0, 1),
        "os": {key: version.get(key) for key in ("CurrentBuild", "UBR", "DisplayVersion", "EditionID", "BuildLabEx")},
        "services": {name: service_state(name) for name in ("AppIDSvc", "appid", "applockerfltr", "WinDefend",
                                                             "SecurityHealthService", "wscsvc")},
        "ci_registry": registry_tree(r"SYSTEM\CurrentControlSet\Control\CI"),
        "sac_policies_full": [policy for policy in citool_policies(citool("--list-policies", "-json")["output"])
                              if "VerifiedAndReputable" in str(policy.get("FriendlyName", ""))],
    }


def recent_events(since: str) -> Dict[str, Any]:  # pragma: no cover - Windows only
    """Every CodeIntegrity Operational event since ``since``: ids, times, policy and file."""
    try:
        records = since_filter(wevtutil_query(CI_OPERATIONAL, ()), since)
    except (OSError, RuntimeError, ElementTree.ParseError) as error:
        return {"error": str(error)}
    counts: Dict[int, int] = {}
    listing = []
    for event in ci_events.classify_all(records, [], None):
        counts[event["id"]] = counts.get(event["id"], 0) + 1
        listing.append({"id": event["id"], "time": event["time"], "policy": event_policy(event),
                        "file": event["file"], "message": (event.get("message") or "")[:240]})
    return {"since": since, "counts": counts, "events": listing[-400:]}


def sac_switch(action: str, runtime_root: Optional[Path] = None, work: Optional[Path] = None,
               engage_timeout: float = 180.0) -> Dict[str, Any]:  # pragma: no cover - Windows only
    import time

    document: Dict[str, Any] = {"action": action, "at": utc_now(), "state_before": read_sac_state()}
    document["policies_before"] = sac_policies(citool_policies(citool("--list-policies", "-json")["output"]))
    if action == "on":
        # (`appcontrol.ps1 defender` started the AppID plumbing before the A/B baseline.)
        document["diagnostics_before"] = sac_diagnostics()
        document["at"] = utc_now()
    if action in ("on", "off"):
        write_sac_state(1 if action == "on" else 0)
        refresh = citool("--refresh", "-json")
        document["refresh"] = {key: refresh[key] for key in ("exit", "output")}
    if action == "on":
        document["activation"] = wait_for_activation(document["at"])
        if runtime_root is not None and work is not None:
            work.mkdir(parents=True, exist_ok=True)

            def reapply() -> Dict[str, Any]:
                write_sac_state(0)
                off = citool("--refresh", "-json")
                time.sleep(5)
                since = utc_now()
                write_sac_state(1)
                on = citool("--refresh", "-json")
                return {"refresh_off": off.get("exit"), "refresh_on": on.get("exit"),
                        "activation": wait_for_activation(since, rounds=(30.0,))}

            document["engagement"] = engage(
                lambda: stripped_probe(runtime_root, work), reapply=reapply,
                refresh=lambda: {"exit": citool("--refresh", "-json").get("exit")},
                sleep=time.sleep, clock=time.monotonic, timeout=engage_timeout)
        document["diagnostics_after"] = sac_diagnostics()
        document["events"] = recent_events(
            (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    document["state_after"] = read_sac_state()
    document["policies_after"] = sac_policies(citool_policies(citool("--list-policies", "-json")["output"]))
    document["active_before"] = sac_active(document["policies_before"])
    document["active_after"] = sac_active(document["policies_after"])
    document["ok"] = action == "status" or document.get("refresh", {}).get("exit") == 0
    return document


def sac_lines(document: Dict[str, Any]) -> List[str]:
    lines = [f"{SAC_VALUE}: {document.get('state_before')} -> {document.get('state_after')} "
             f"(action {document['action']} at {document['at']})"]
    if "refresh" in document:
        lines.append(f"CiTool --refresh exit {document['refresh'].get('exit')}: {document['refresh'].get('output', '').strip()}")
    for when in ("before", "after"):
        for policy in document.get(f"policies_{when}", []):
            lines.append(f"  {when}: {policy.get('FriendlyName')} IsEnforced={policy.get('IsEnforced')} "
                         f"IsAuthorized={policy.get('IsAuthorized')}")
    lines.append(f"{SAC_POLICY} enforced and authorized: before={document.get('active_before')} "
                 f"after={document.get('active_after')}")
    activation = document.get("activation")
    if activation is not None:
        lines.append(f"3099 activation of {SAC_POLICY} seen: {activation.get('seen')} at {activation.get('time')} "
                     f"(waited {activation.get('waited_seconds')} s; {activation.get('attempts')})")
    engagement = document.get("engagement")
    if engagement is not None:
        outcomes = ", ".join(f"{probe.get('t')}s:{'BLOCKED' if is_4551(probe) else probe.get('outcome')}"
                             for probe in engagement.get("probes", []))
        lines.append(f"engagement (uncounted probes): engaged={engagement.get('engaged')} after "
                     f"{engagement.get('seconds')} s; probes {outcomes}; actions {engagement.get('actions')}")
    for when in ("before", "after"):
        diagnostics = document.get(f"diagnostics_{when}")
        if diagnostics:
            lines.append(f"diagnostics {when}: uptime {diagnostics.get('uptime_seconds')} s, os {diagnostics.get('os')}, "
                         f"services {diagnostics.get('services')}")
    events = document.get("events") or {}
    if events.get("counts") is not None:
        lines.append(f"CodeIntegrity Operational events in the last 10 min: {events.get('counts')}")
    return lines


# ---------------------------------------------------------------------------
# events
# ---------------------------------------------------------------------------


def wevtutil_query(log: str, ids: Sequence[int]) -> List[Dict[str, Any]]:  # pragma: no cover - Windows only
    query = "*[System[(" + " or ".join(f"EventID={event_id}" for event_id in ids) + ")]]" if ids else "*"
    command = ["wevtutil", "qe", log, f"/q:{query}", "/f:RenderedXml", "/e:Events"]
    result = subprocess.run([*command, "/uni:true"], capture_output=True, timeout=300)
    if result.returncode != 0:
        result = subprocess.run(command, capture_output=True, timeout=300)
    if result.returncode != 0:
        raise RuntimeError(f"wevtutil qe {log} exit {result.returncode}: {decode_tool_output(result.stderr).strip()}")
    return parse_wevtutil(decode_tool_output(result.stdout))


def event_policy(event: Dict[str, Any]) -> str:
    data = event.get("data") or {}
    for key in ("PolicyName", "PolicyNameBuffer", "Policy Name"):
        if data.get(key):
            return str(data[key])
    for key in ("PolicyGUID", "PolicyID", "PolicyIdBuffer"):
        if data.get(key):
            return str(data[key])
    return ""


RECOVERED = "shipped-recovered"


def recovered_files(prepare_documents: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Shipped files the Prepare self-check saw refused once and then loaded on its retry.

    ``volume_relative(path) -> retry entry``. Smart App Control's first evaluation of a
    file can refuse it (run 48436407464); the runtime's self-check retries such a module
    (``APPLICATION_CONTROL_RETRY_DELAYS``) and lists it under ``retried`` when it loaded.
    """
    found: Dict[str, Dict[str, Any]] = {}
    for document in prepare_documents:
        self_check_document = ((document or {}).get("self_check") or {}).get("document") or {}
        for entry in self_check_document.get("retried") or []:
            if isinstance(entry, dict) and entry.get("loaded_on_retry") is True and entry.get("file"):
                found[ci_events.volume_relative(str(entry["file"]))] = entry
    return found


def judge_events(records: List[Dict[str, Any]], roots: Sequence[str], controls_dir: Optional[str],
                 provenance_document: Optional[Dict[str, Any]],
                 recovered: Optional[Dict[str, Dict[str, Any]]] = None) -> Tuple[List[Dict[str, Any]], List[str]]:
    events = ci_events.classify_all(records, roots, controls_dir)
    recovered_lines = []
    for event in events:
        entry = (recovered or {}).get(ci_events.volume_relative(event["file"] or ""))
        if event["id"] == 3077 and event["class"] == ci_events.SHIPPED and entry is not None:
            # Not a lasting block: the same file loaded on the self-check's retry.
            event["class"] = RECOVERED
            event["recovered"] = {"module": entry.get("module"), "waited_seconds": entry.get("waited_seconds")}
            recovered_lines.append(f"  3077 on a shipped file that the self-check's retry then loaded "
                                   f"({entry.get('waited_seconds')} s later, module {entry.get('module')}): "
                                   f"{event['file']}")
    lines = ci_events.summary_lines(events, roots) + recovered_lines
    for event in events:
        if event["id"] in (3077, 3076):
            policy = event_policy(event)
            if policy:
                lines.append(f"  {event['id']} {event['class']} blocked by policy {policy}: {event['file']}")
        if event["id"] in (3090, 3091, 3092):
            lines.append(f"  {event['id']} ISG diagnostic: {event['file']} (process {event['process']})")
    by_volume = {}
    for entry in (provenance_document or {}).get("files", []):
        by_volume[ci_events.volume_relative(entry["path"])] = entry
    for event in ci_events.offending(events) + [event for event in events if event["class"] == RECOVERED]:
        entry = by_volume.get(ci_events.volume_relative(event["file"] or ""))
        if entry:
            event["shipped"] = {"relative": entry["relative"], "sha256": entry["sha256"], "wheel": entry.get("wheel"),
                                "signature": entry.get("signature_status")}
            lines.append(f"  3077 {'(recovered on retry) ' if event['class'] == RECOVERED else ''}shipped "
                         f"{entry['root']}:{entry['relative']} sha256={entry['sha256']} wheel={entry.get('wheel')}")
    return events, lines


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _negative_exes(directory: Optional[Path]) -> List[Path]:
    if directory is None or not directory.is_dir():
        return []
    return sorted(directory.glob("*.exe"))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="controls.py", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    negative = commands.add_parser("negative")
    negative.add_argument("--runtime-root", type=Path, required=True)
    negative.add_argument("--negative-exe-dir", type=Path)
    negative.add_argument("--work", type=Path, required=True)
    negative.add_argument("--out", type=Path, required=True)
    negative.add_argument("--expect", choices=("blocked", "report"), default="blocked")
    negative.add_argument("--github-output", metavar="NAME", help="write NAME=true|false (bites) to GITHUB_OUTPUT")
    negative.add_argument("--github-output-any", metavar="NAME",
                          help="write NAME=true|false (at least one control blocked with 4551) to GITHUB_OUTPUT")
    negative.add_argument("--rounds", type=int, default=1, help="rounds until one bites (all are recorded)")
    negative.add_argument("--interval", type=float, default=15.0, help="seconds between rounds")

    prepare = commands.add_parser("prepare", help="the study's Prepare-time checks (any OS; per-OS bounds)")
    prepare.add_argument("--runtime-root", type=Path, required=True)
    prepare.add_argument("--proxy-root", type=Path, required=True)
    prepare.add_argument("--expected-version", required=True,
                         help="the release's runtime_version (stage.py exports CHAIN_RUNTIME_VERSION); the self-check "
                              "must report it, as PackagedAgentInstaller.validate requires")
    prepare.add_argument("--out", type=Path, required=True)
    prepare.add_argument("--ceiling", type=float, default=PREPARE_CEILING_SECONDS,
                         help="seconds a command may run past the plugin's bound so its real duration is recorded")
    prepare_strictness = prepare.add_mutually_exclusive_group()
    prepare_strictness.add_argument("--informational", action="store_true", help="record, never fail")
    prepare_strictness.add_argument("--strict", action="store_true", help="fail on any problem (the default)")

    positive = commands.add_parser("positive")
    positive.add_argument("--runtime-root", type=Path, required=True)
    positive.add_argument("--proxy-root", type=Path, required=True)
    positive.add_argument("--work", type=Path, required=True)
    positive.add_argument("--out", type=Path, required=True)
    positive.add_argument("--observed", type=Path, help="the policy-free chain's report.json (loaded_modules)")
    positive.add_argument("--provenance", type=Path)
    strictness = positive.add_mutually_exclusive_group()
    strictness.add_argument("--informational", action="store_true", help="record, never fail")
    strictness.add_argument("--strict", action="store_true", help="fail on any problem (the default)")

    unused = commands.add_parser("unused")
    unused.add_argument("--runtime-root", type=Path, required=True)
    unused.add_argument("--proxy-root", type=Path, required=True)
    unused.add_argument("--work", type=Path, required=True)
    unused.add_argument("--positive", type=Path, required=True, help="the positive controls' JSON (must-load sets)")
    unused.add_argument("--out", type=Path, required=True)
    unused.add_argument("--provenance", type=Path)

    sac = commands.add_parser("sac")
    sac.add_argument("action", choices=("on", "off", "status"))
    sac.add_argument("--out", type=Path, required=True)
    sac.add_argument("--github-env", action="store_true", help="export C4M_SAC_SINCE (the switch time)")
    sac.add_argument("--github-output", action="store_true",
                     help="write active_after and activation_seen (true|false) to GITHUB_OUTPUT")
    sac.add_argument("--runtime-root", type=Path, help="with --work: probe until the switch takes hold (uncounted)")
    sac.add_argument("--work", type=Path, help="directory for the uncounted engagement probes")
    sac.add_argument("--engage-timeout", type=float, default=180.0, help="seconds to wait for a probe to be blocked")
    sac.add_argument(THROWAWAY_VM_FLAG, dest="throwaway_vm", action="store_true",
                     help="DANGER: allow on/off outside an ephemeral GitHub-hosted runner (a VM you will discard)")

    events = commands.add_parser("events")
    events.add_argument("--since", required=True)
    events.add_argument("--root", action="append", default=[])
    events.add_argument("--controls", help="directory holding the negative controls (expected blocks)")
    events.add_argument("--provenance", type=Path)
    events.add_argument("--out", type=Path, required=True)
    events.add_argument("--recovered-from", type=Path, action="append", default=[],
                        help="a Prepare report (prepare.json): its self-check's recovered retries are not lasting blocks")
    event_strictness = events.add_mutually_exclusive_group()
    event_strictness.add_argument("--informational", action="store_true", help="record, never fail")
    event_strictness.add_argument("--strict", action="store_true", help="fail on a shipped 3077 (the default)")

    verbose = commands.add_parser("verbose-dump")
    verbose.add_argument("--out", type=Path, required=True)

    args = parser.parse_args(argv)
    quiet_error_mode()

    if args.command == "negative":
        result = negative_rounds(args.runtime_root, args.work, _negative_exes(args.negative_exe_dir),
                                 args.rounds, args.interval)
        result.update({"expect": args.expect, "at": utc_now()})
        write_json(args.out, result)
        for number, current in enumerate(result["rounds"], 1):
            print(f"negative controls (never-seen unsigned code), round {number} at {current['at']}:")
            for control in current["controls"]:
                print(control_line(control))
        print(f"bites (every control blocked with 4551): {str(result['bites']).lower()} "
              f"after {len(result['rounds'])} round(s)")
        print(f"blocked_any (at least one control blocked with 4551): {str(result['blocked_any']).lower()}")
        if args.github_output:
            append_github_file("GITHUB_OUTPUT", f"{args.github_output}={str(result['bites']).lower()}")
        if args.github_output_any:
            append_github_file("GITHUB_OUTPUT", f"{args.github_output_any}={str(result['blocked_any']).lower()}")
        if args.expect == "blocked" and not result["bites"]:
            print("::error::a negative control was NOT blocked with 4551: the policy is not biting")
            return 1
        return 0

    if args.command == "prepare":
        expected_version = args.expected_version.strip()
        if not expected_version:
            # An unset CHAIN_RUNTIME_VERSION expands to nothing: never fall back to not checking.
            print("::error::prepare needs --expected-version (the release's runtime_version); none was given")
            return 2
        runtime_argv, proxy_argv = prepare_argvs(args.runtime_root, args.proxy_root)
        result = prepare_checks(runtime_argv, proxy_argv, windows=IS_WINDOWS, expected_version=expected_version,
                                ceiling=args.ceiling)
        result["informational"] = args.informational
        write_json(args.out, result)
        for line in prepare_lines(result, args.informational):
            print(line)
        return 0 if result["ok"] or args.informational else 1

    if args.command == "positive":
        provenance_document = load_provenance(args.provenance)
        result = positive_controls(args.runtime_root, args.proxy_root, args.work, observed_modules(args.observed),
                                   provenance_document)
        result["informational"] = args.informational
        write_json(args.out, result)
        for line in positive_lines(result):
            print(line)
        return 0 if result["ok"] or args.informational else 1

    if args.command == "unused":
        positive_document = json.loads(args.positive.read_text(encoding="utf-8")) if args.positive.is_file() else {}
        result = unused_controls(args.runtime_root, args.proxy_root, args.work, positive_document,
                                 load_provenance(args.provenance))
        write_json(args.out, result)
        for label, tree in result["trees"].items():
            print(f"{label}: never-imported images probed {tree['probed']}, loaded {tree['loaded']}, "
                  f"blocked {len(tree['blocked'])}, failed {len(tree['failed'])}, exe not probed {len(tree['not_probed_exe'])}")
            for item in tree["blocked"]:
                print(f"    blocked (report only): {item.get('relative') or item['path']} wheel={item.get('wheel')}")
            if tree["error"]:
                print(f"    probe error: {tree['error']}")
        return 0

    if args.command == "sac":
        refused = refusal(f"sac {args.action}", args.throwaway_vm) if args.action in ("on", "off") else None
        if refused:
            print(f"::error::{refused}", file=sys.stderr)
            return 3
        if args.throwaway_vm and not ephemeral_runner():
            print(f"WARNING: {THROWAWAY_VM_FLAG}: switching Smart App Control on a machine that is not a "
                  "GitHub-hosted runner; it may not be reversible.", file=sys.stderr)
        document = sac_switch(args.action, args.runtime_root, args.work, args.engage_timeout)
        write_json(args.out, document)
        for line in sac_lines(document):
            print(line)
        if args.github_env and args.action == "on":
            append_github_file("GITHUB_ENV", f"C4M_SAC_SINCE={document['at']}")
        if args.github_output:
            activation = document.get("activation") or {}
            append_github_file("GITHUB_OUTPUT", f"active_after={str(document.get('active_after') is True).lower()}")
            append_github_file("GITHUB_OUTPUT", f"activation_seen={str(activation.get('seen') is True).lower()}")
            engagement = document.get("engagement") or {}
            append_github_file("GITHUB_OUTPUT", f"engaged={str(engagement.get('engaged') is True).lower()}")
        return 0 if document["ok"] else 1

    if args.command == "events":
        provenance_document = load_provenance(args.provenance)
        try:
            records = since_filter(wevtutil_query(CI_OPERATIONAL, EVENT_IDS), args.since)
        except (OSError, RuntimeError, ElementTree.ParseError) as error:
            print(f"::error::cannot read {CI_OPERATIONAL}: {error}")
            return 0 if args.informational else 2
        write_json(args.out.with_name(args.out.stem + ".raw.json"), records)
        roots = [root for root in args.root if root]
        prepare_documents = [json.loads(path.read_text(encoding="utf-8")) for path in args.recovered_from
                             if path.is_file()]
        classified, lines = judge_events(records, roots, args.controls, provenance_document,
                                         recovered_files(prepare_documents))
        write_json(args.out, {"since": args.since, "events": classified, "offending": ci_events.offending(classified),
                              "recovered": [event for event in classified if event["class"] == RECOVERED]})
        for line in lines:
            if args.informational:
                line = line.replace("::error::", "(informational) ")
            print(line)
        return 0 if args.informational or not ci_events.offending(classified) else 1

    if args.command == "verbose-dump":
        try:
            # Disabling the channel is a (small) machine setting: only where `defender` enabled it.
            if ephemeral_runner():
                subprocess.run(["wevtutil", "sl", CI_VERBOSE, "/e:false", "/q:true"], capture_output=True, timeout=60)
            records = wevtutil_query(CI_VERBOSE, (3090, 3091, 3092, 3076, 3077))
        except (OSError, RuntimeError, ElementTree.ParseError, subprocess.SubprocessError) as error:
            print(f"cannot read {CI_VERBOSE}: {error}")
            return 0
        write_json(args.out, records)
        counts: Dict[int, int] = {}
        for record in records:
            counts[record["id"]] = counts.get(record["id"], 0) + 1
        print(f"{CI_VERBOSE}: {len(records)} events {counts}")
        for event in ci_events.classify_all(records, [], None)[:200]:
            print(f"  {event['id']} {event['time']} file={event['file']} process={event['process']}")
        return 0
    return 2


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(errors="backslashreplace")
    raise SystemExit(main())
