"""Chain test: static checks of the App Control scripts (no PowerShell needed).

PowerShell cannot run here, so these catch the mistakes PowerShell makes
silently rather than loudly: variable names ignore case (a function-local
``$name`` shadows the script parameter ``$Name``), automatic variables can be
overwritten, and Span-only .NET APIs cannot be called with a ``byte[]``.
They also keep the vendored policy template byte-identical on Windows checkouts.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Set, Tuple

E2E = Path(__file__).resolve().parents[1]
CHAIN = E2E / "chain"
POLICY = CHAIN / "policy"
SCRIPTS = (CHAIN / "appcontrol.ps1", CHAIN / "build-policy.ps1")

#: PowerShell automatic variables a script must never assign or declare.
AUTOMATIC = {
    "_", "args", "consolefilename", "error", "event", "eventargs", "eventsubscriber", "executioncontext",
    "false", "foreach", "home", "host", "input", "iscoreclr", "islinux", "ismacos", "iswindows",
    "lastexitcode", "matches", "myinvocation", "nestedpromptlevel", "pid", "profile", "psboundparameters",
    "pscmdlet", "pscommandpath", "psculture", "psdebugcontext", "pshome", "psitem", "psscriptroot",
    "pssenderinfo", "psuiculture", "psversiontable", "pwd", "sender", "shellid", "stacktrace", "switch",
    "this", "true",
}
_ASSIGNED = re.compile(r"(?<![\w$:])\$(\w+)(?![\w:])\s*(?:[-+*/%]?=)(?!=)")
_FOREACH = re.compile(r"\bforeach\s*\(\s*\$(\w+)(?![\w:])\s+in\b", re.IGNORECASE)
_VARIABLE = re.compile(r"(?<![\w$:])\$(\w+)(?![\w:])")


def _strip_line_comment(line: str) -> str:
    quote = None
    index = 0
    while index < len(line):
        char = line[index]
        if quote:
            if char == "`" and quote == '"':
                index += 2
                continue
            if char == quote:
                if line[index + 1:index + 2] == quote:
                    index += 2
                    continue
                quote = None
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace() or line[index - 1] in ";{("):
            return line[:index]
        index += 1
    return line


def code_only(text: str) -> str:
    """Drop here-strings, block comments and line comments (keep line structure)."""
    text = re.sub(r"@'\r?\n.*?\r?\n'@", lambda match: "@''@" + "\n" * match.group(0).count("\n"), text, flags=re.S)
    text = re.sub(r'@"\r?\n.*?\r?\n"@', lambda match: '@""@' + "\n" * match.group(0).count("\n"), text, flags=re.S)
    text = re.sub(r"<#.*?#>", lambda match: "\n" * match.group(0).count("\n"), text, flags=re.S)
    return "\n".join(_strip_line_comment(line) for line in text.splitlines())


def _balanced(text: str, start: int) -> int:
    """Index just past the parenthesis group opening at ``text[start]``."""
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "(":
            depth += 1
        elif text[index] == ")":
            depth -= 1
            if depth == 0:
                return index + 1
    raise ValueError("unbalanced parentheses")


def _declared(block: str) -> Set[str]:
    names = set(_VARIABLE.findall(block))
    return {name for name in names if name.lower() not in ("true", "false", "null")}


def _split(code: str) -> Tuple[str, Dict[str, Tuple[str, str]]]:
    """``(top-level code, {function: (signature, body)})``; bodies end at a column-0 ``}``."""
    lines = code.splitlines()
    functions: Dict[str, Tuple[str, str]] = {}
    top_level: List[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        header = re.match(r"^function\s+([\w-]+)\s*(\(.*?\))?\s*\{", line)
        if not header:
            top_level.append(line)
            index += 1
            continue
        start = index
        if line.count("{") != line.count("}"):
            while index < len(lines) and lines[index] != "}":
                index += 1
            if index == len(lines):
                raise ValueError(f"function {header.group(1)} has no closing '}}' at column 0")
        functions[header.group(1)] = (header.group(2) or "", "\n".join(lines[start:index + 1]))
        index += 1
    return "\n".join(top_level), functions


def parse(text: str) -> Tuple[Set[str], Set[str], Dict[str, Tuple[Set[str], Set[str]]]]:
    """``(script parameters, script-level assignments, {function: (parameters, locals)})``."""
    code = code_only(text)
    script_params: Set[str] = set()
    match = re.search(r"^param\s*\(", code, flags=re.M | re.I)
    if match:
        block = code[match.start():_balanced(code, match.end() - 1)]
        script_params = _declared(block[block.index("("):])
        code = code.replace(block, "")
    top, bodies = _split(code)
    functions: Dict[str, Tuple[Set[str], Set[str]]] = {}
    for name, (signature, body) in bodies.items():
        params = _declared(signature)
        inner = re.search(r"\bparam\s*\(", body, flags=re.I)
        if inner:
            params |= _declared(body[inner.end() - 1:_balanced(body, inner.end() - 1)])
        functions[name] = (params, set(_ASSIGNED.findall(body)) | set(_FOREACH.findall(body)))
    assigned = set(_ASSIGNED.findall(top)) | set(_FOREACH.findall(top))
    return script_params, assigned, functions


def undefined_reads(text: str) -> List[str]:
    """Variables a function reads that nothing defines: PowerShell reads them as $null."""
    script_params, assigned, functions = parse(text)
    _, bodies = _split(code_only(text))
    known = {name.lower() for name in script_params | assigned} | {
        "_", "true", "false", "null", "psscriptroot", "lastexitcode", "matches", "error"}
    problems = []
    for function, (signature, body) in sorted(bodies.items()):
        params, locals_ = functions[function]
        defined = known | {name.lower() for name in params | locals_}
        for name in sorted(set(_VARIABLE.findall(body))):
            if name.lower() not in defined:
                problems.append(f"{function}: ${name}")
    return problems


def shadowing(text: str) -> List[str]:
    """Function locals/parameters that hide a script parameter or script variable (case ignored)."""
    script_params, assigned, functions = parse(text)
    script_scope = {name.lower(): name for name in script_params | assigned}
    problems = []
    for function, (params, locals_) in sorted(functions.items()):
        for name in sorted(params | locals_):
            if name.lower() in script_scope:
                problems.append(f"{function}: ${name} shadows script-scope ${script_scope[name.lower()]}")
    return problems


def automatic_assignments(text: str) -> List[str]:
    script_params, assigned, functions = parse(text)
    names = {("script", name) for name in script_params | assigned}
    for function, (params, locals_) in functions.items():
        names |= {(function, name) for name in params | locals_}
    return sorted(f"{where}: ${name}" for where, name in names if name.lower() in AUTOMATIC)


class DetectorSelfTest(unittest.TestCase):
    """The detectors catch the bug that shipped in the first version of appcontrol.ps1."""

    SAMPLE = "\n".join([
        "param(",
        "    [Parameter(Mandatory = $true, Position = 0)] [string] $Command,",
        "    [string] $NegativeExe,",
        "    [string] $WorkDir = (Join-Path $env:SystemDrive 'x')",
        ")",
        "$PolicyName = 'p'",
        "function Invoke-Controls {",
        "    # $negativeExe = 'only a comment'",
        "    $negativeExe = Join-Path $WorkDir \"neg-$([guid]::NewGuid()).exe\"",
        "    if ($NegativeExe) { Copy-Item $NegativeExe $negativeExe }",
        "    foreach ($input in @(1)) { }",
        "}",
        "function Get-Name([string] $policyname) { return $policyname }",
        "function Fine([string] $Path) { $copy = $Path; return $copy }",
        "$text = @'",
        "$Command = 'inside a here-string'",
        "'@",
    ])

    def test_shadowing_is_found_case_insensitively(self):
        self.assertEqual(shadowing(self.SAMPLE), [
            "Get-Name: $policyname shadows script-scope $PolicyName",
            "Invoke-Controls: $negativeExe shadows script-scope $NegativeExe",
        ])

    def test_automatic_variables_are_found(self):
        self.assertEqual(automatic_assignments(self.SAMPLE), ["Invoke-Controls: $input"])

    def test_undefined_reads_are_found(self):
        sample = self.SAMPLE + "\nfunction Typo { return $negativeCopy }"
        self.assertEqual(undefined_reads(sample), ["Typo: $negativeCopy"])

    def test_parser_sees_the_real_scripts(self):
        params, assigned, functions = parse((CHAIN / "appcontrol.ps1").read_text(encoding="utf-8"))
        self.assertIn("PinDir", params)
        self.assertIn("RuntimeRoot", params)
        self.assertNotIn("true", {name.lower() for name in params})
        self.assertIn("PolicyName", assigned)
        self.assertIn("SupplementalName", assigned)
        self.assertIn("Invoke-Pin", functions)
        self.assertIn("pinned", functions["Invoke-Pin"][1])
        self.assertIn("Arguments", functions["Invoke-PolicyBuild"][0])


class AppControlScriptTest(unittest.TestCase):
    def test_no_function_shadows_a_script_parameter_or_variable(self):
        for script in SCRIPTS:
            with self.subTest(script=script.name):
                self.assertEqual(shadowing(script.read_text(encoding="utf-8")), [])

    def test_no_automatic_variable_is_assigned(self):
        for script in SCRIPTS:
            with self.subTest(script=script.name):
                self.assertEqual(automatic_assignments(script.read_text(encoding="utf-8")), [])

    def test_every_variable_a_function_reads_is_defined(self):
        for script in SCRIPTS:
            with self.subTest(script=script.name):
                self.assertEqual(undefined_reads(script.read_text(encoding="utf-8")), [])

    def test_no_span_only_dotnet_api(self):
        # RandomNumberGenerator.Fill has one overload, Fill(Span<byte>), which
        # PowerShell cannot bind a byte[] to.
        for script in SCRIPTS:
            with self.subTest(script=script.name):
                self.assertNotRegex(code_only(script.read_text(encoding="utf-8")), r"RandomNumberGenerator\]::Fill\s*\(")

    def test_controls_and_the_event_report_are_python(self):
        # Under real Smart App Control unsigned PowerShell may run constrained, so the
        # controls and the event verdict live in controls.py / ci_events.py.
        text = code_only((CHAIN / "appcontrol.ps1").read_text(encoding="utf-8"))
        for gone in ("function Invoke-Controls", "function Invoke-Report", "ctypes.WinDLL", "Start-Native"):
            self.assertNotIn(gone, text)
        controls = (CHAIN / "controls.py").read_text(encoding="utf-8")
        self.assertIn("ci_events.offending", controls)
        self.assertIn("ci_events.classify_all", controls)

    def test_pinned_rules_are_a_hash_only_supplemental_policy(self):
        text = code_only((CHAIN / "build-policy.ps1").read_text(encoding="utf-8"))
        supplemental = text[text.index("if ($Mode -eq 'supplemental')"):text.index("if (-not $RulesFile)")]
        self.assertIn("-Level Hash", supplemental)
        self.assertIn("-SupplementsBasePolicyID", supplemental)
        self.assertNotIn("-FilePathRule", supplemental)
        # Both cmdlets return one collection object: unroll it, or the next cmdlet cannot bind it.
        self.assertRegex(supplemental, r"@\(Get-SystemDriver [^\n]*\| ForEach-Object \{ \$_ \}\)")
        self.assertRegex(supplemental, r"@\(New-CIPolicyRule [^\n]*\| ForEach-Object \{ \$_ \}\)")
        self.assertNotRegex(supplemental, r"-Level\s+(?!Hash)\w+")
        # The base policy must accept the supplemental one (option 17).
        self.assertRegex(text, r"foreach \(\$option in @\([^)]*\b17\b")
        # The pinned stage's base drops ISG, so its claim does not lean on cloud reputation.
        self.assertRegex(text, r"if \(\$NoIsg\) \{ Set-RuleOption -FilePath \$policy -Option 14 -Delete \}")
        pin = code_only((CHAIN / "appcontrol.ps1").read_text(encoding="utf-8"))
        pin = pin[pin.index("function Invoke-Pin"):pin.index("function Invoke-Disable")]
        self.assertIn("'-NoIsg'", pin)
        self.assertIn("'--remove-policy', ([string] $state.policy_id)", pin)

    def test_every_subcommand_is_dispatched(self):
        text = (CHAIN / "appcontrol.ps1").read_text(encoding="utf-8")
        for command in ("enable", "pin", "disable", "signatures", "defender"):
            self.assertRegex(text, rf"(?m)^\s*'{re.escape(command)}'\s*\{{")


class EphemeralRunnerGuardTest(unittest.TestCase):
    """enable/pin/disable/defender must never change App Control or Defender on somebody's own PC."""

    SCRIPT = CHAIN / "appcontrol.ps1"

    def code(self) -> str:
        return code_only(self.SCRIPT.read_text(encoding="utf-8"))

    def test_the_guard_checks_both_runner_variables_and_otherwise_throws(self):
        _, bodies = _split(self.code())
        guard = bodies["Assert-EphemeralRunner"][1]
        self.assertIn("$env:GITHUB_ACTIONS -eq 'true' -and $env:RUNNER_ENVIRONMENT -eq 'github-hosted'", guard)
        self.assertIn("if ($YesThisIsAThrowawayVm)", guard)
        self.assertRegex(guard, r"\bthrow\b")
        self.assertLess(guard.index("github-hosted"), guard.index("throw"))

    def test_every_state_changing_command_is_guarded_before_dispatch(self):
        code = self.code()
        params, _, _ = parse(self.SCRIPT.read_text(encoding="utf-8"))
        self.assertIn("YesThisIsAThrowawayVm", params)
        self.assertRegex(code, r"\[switch\]\s*\$YesThisIsAThrowawayVm")
        guard_call = re.search(r"(?m)^if \(\$Command -in @\(([^)]*)\)\) \{ Assert-EphemeralRunner \}$", code)
        self.assertIsNotNone(guard_call, "the guard must run at top level")
        guarded = set(re.findall(r"'(\w+)'", guard_call.group(1)))
        self.assertEqual(guarded, {"enable", "pin", "disable", "defender"})  # `signatures` only reads
        self.assertLess(guard_call.start(), code.index("switch ($Command)"))
        # Nothing at top level before the guard changes the machine.
        top, _ = _split(code)
        before = top[:top.index("Assert-EphemeralRunner")]
        for changing in ("CiTool", "Set-MpPreference", "New-ItemProperty", "wevtutil", "Invoke-"):
            self.assertNotIn(changing, before)

    @unittest.skipUnless(shutil.which("pwsh") and os.name == "nt", "needs PowerShell 7 on Windows")
    def test_the_script_refuses_outside_a_github_hosted_runner(self):
        # `disable` with an absent state file changes nothing even if the guard let it through.
        with tempfile.TemporaryDirectory() as temporary:
            state = str(Path(temporary) / "absent-state.json")
            argv = [shutil.which("pwsh"), "-NoProfile", "-NonInteractive", "-File", str(self.SCRIPT), "disable",
                    "-StateFile", state]
            base = {key: value for key, value in os.environ.items()
                    if key not in ("GITHUB_ACTIONS", "RUNNER_ENVIRONMENT")}
            refused = subprocess.run(argv, env={**base, "RUNNER_ENVIRONMENT": "self-hosted", "GITHUB_ACTIONS": "true"},
                                     capture_output=True, text=True, timeout=120)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("REFUSED", refused.stdout + refused.stderr)
            self.assertNotIn("nothing to remove", refused.stdout)
            allowed = subprocess.run(argv, env={**base, "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"},
                                     capture_output=True, text=True, timeout=120)
            self.assertEqual(allowed.returncode, 0, allowed.stdout + allowed.stderr)
            self.assertIn("nothing to remove", allowed.stdout)
            override = subprocess.run(argv + ["-YesThisIsAThrowawayVm"], env=base, capture_output=True, text=True,
                                      timeout=120)
            self.assertEqual(override.returncode, 0, override.stdout + override.stderr)


class VendoredPolicyTest(unittest.TestCase):
    TEMPLATE = POLICY / "SignedReputable.xml"
    PIN = POLICY / "SignedReputable.xml.sha256"

    def test_policy_xml_is_never_line_ending_converted(self):
        # Windows runners check out with core.autocrlf=true; the SHA-256 pin needs the exact bytes.
        attributes = (POLICY / ".gitattributes").read_text(encoding="utf-8")
        self.assertRegex(attributes, r"(?m)^\*\.xml\s+(?:-text|binary)\b")
        git = shutil.which("git")
        if git is None:
            self.skipTest("git not installed")
        repository = E2E.parent
        result = subprocess.run([git, "check-attr", "text", "eol", "--", "e2e/chain/policy/SignedReputable.xml"],
                                cwd=repository, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            self.skipTest(f"not a git checkout: {result.stderr.strip()}")
        self.assertIn("text: unset", result.stdout)

    def test_no_chain_source_is_git_ignored(self):
        # The root .gitignore ignores *.md: PROVENANCE.md must still be committed.
        git = shutil.which("git")
        if git is None:
            self.skipTest("git not installed")
        result = subprocess.run([git, "ls-files", "--others", "--ignored", "--exclude-standard", "--", "e2e/chain"],
                                cwd=E2E.parent, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            self.skipTest(f"not a git checkout: {result.stderr.strip()}")
        ignored = [line for line in result.stdout.splitlines() if "__pycache__" not in line]
        self.assertEqual(ignored, [])
        self.assertTrue((POLICY / "PROVENANCE.md").exists())

    def test_vendored_template_matches_its_pin(self):
        if not self.TEMPLATE.exists():
            self.skipTest("SignedReputable.xml is not vendored yet (see e2e/chain/policy/PROVENANCE.md)")
        self.assertTrue(self.PIN.exists(), "a vendored template needs its SHA-256 pin")
        expected = self.PIN.read_text(encoding="utf-8").split()[0].lower()
        self.assertEqual(hashlib.sha256(self.TEMPLATE.read_bytes()).hexdigest(), expected)


if __name__ == "__main__":
    unittest.main()
