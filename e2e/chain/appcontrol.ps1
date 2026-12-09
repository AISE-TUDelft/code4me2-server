#Requires -Version 7.0
<#
.SYNOPSIS
  Enforce a Smart App Control equivalent (App Control for Business) on a GitHub-hosted
  Windows runner, prove it bites, and report what it blocked.

.DESCRIPTION
  Sub-commands (run them in this order; `disable` must run even after a failure):

    enable     Build an ENFORCED App Control policy from Microsoft's SignedReputable
               template (vendored in policy/, SHA-256 pinned) or, with -PreferInbox, from
               %WINDIR%\schemas\CodeIntegrity\ExamplePolicies\SmartAppControl.xml. ISG on,
               script enforcement off, FilePath allow rules for the runner's own directories
               only (never the test directories), start ISG (appidtel), apply with
               `CiTool --update-policy`, verify with `CiTool -lp` that it is enforced, record
               the start time.
    controls   Negative controls (must be BLOCKED with Win32 error 4551): a never-seen
               unsigned exe, and a never-seen unsigned .pyd loaded through the runtime's
               signed launcher. Positive controls: the runtime self-check through its
               descriptor, and every .pyd/.dll of the runtime and proxy trees loads.
               If a negative control is not blocked the policy is not biting: fail.
    report     Print CodeIntegrity Operational events 3076/3077/3089/3099 since `enable`;
               fail if any 3077 BLOCKS a file under the runtime or proxy roots. The
               blocked file is the event's `File Name` field, not the loading process
               (the .pyd control is loaded by the runtime's own launcher). The events are
               classified by ci_events.py (unit-tested) with -Python (default: python).
    disable    Remove the policy (idempotent; never fails when there is nothing to remove).
    probe-sac  Informational: try to switch real Smart App Control on in place
               (VerifiedAndReputablePolicyState=1 + CiTool --refresh) and report whether
               VerifiedAndReputableDesktop shows as enforced. Never fails.

  Template order: -Template; with -PreferInbox the inbox SmartAppControl.xml; the vendored
  SignedReputable.xml (SHA-256 pinned); the inbox SmartAppControl.xml; last, the inbox
  AllowMicrosoft.xml with ISG on, which is STRICTER than SignedReputable (no AuthRoot
  signers), so a positive control failing under it may be a false failure.

  Unverified on hosted runners (see .agent run evidence map-2026-12-09-sac.md): ISG
  verdicts versus consumer Smart App Control, policy removal without a reboot on Server
  2025, and whether SmartAppControl.xml exists on Server 2025 (`enable` lists the inbox
  example policies so the log answers it).

  PowerShell variable names ignore case: a function-local `$name` silently shadows the
  script parameter `$Name`. tests/test_chain_appcontrol.py checks this file for it.

.EXAMPLE
  pwsh e2e/chain/appcontrol.ps1 enable -RuntimeRoot $rt -ProxyRoot $px
  pwsh e2e/chain/appcontrol.ps1 controls -RuntimeRoot $rt -ProxyRoot $px -NegativeExe old\code4me2-agent.exe
  pwsh e2e/chain/appcontrol.ps1 report -RuntimeRoot $rt -ProxyRoot $px -OutDir $out
  pwsh e2e/chain/appcontrol.ps1 disable
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('enable', 'controls', 'report', 'disable', 'probe-sac')]
    [string] $Command,
    [string] $StateFile,
    [string] $Template,
    [switch] $PreferInbox,
    [string[]] $AllowPath = @(),
    [string] $RuntimeRoot,
    [string] $ProxyRoot,
    [string] $NegativeExe,
    [string] $WorkDir = (Join-Path $env:SystemDrive 'c4m-appcontrol'),
    [string] $OutDir,
    [string] $Python = 'python'
)

$ErrorActionPreference = 'Stop'
# Native exit codes are checked explicitly below; a failing control must not throw early.
$PSNativeCommandUseErrorActionPreference = $false
$PolicyName = 'c4m-chain-signed-reputable'
$BlockedErrors = @(4551, 4556, 4557, 4558, 4559)
$ExamplePolicies = Join-Path $env:windir 'schemas\CodeIntegrity\ExamplePolicies'
$InboxSac = Join-Path $ExamplePolicies 'SmartAppControl.xml'
$InboxAllowMicrosoft = Join-Path $ExamplePolicies 'AllowMicrosoft.xml'
$VendoredTemplate = Join-Path $PSScriptRoot 'policy\SignedReputable.xml'
$VendoredPin = Join-Path $PSScriptRoot 'policy\SignedReputable.xml.sha256'
$SacPolicyId = '0283ac0f-fff1-49ae-ada1-8a933130cad6'
if (-not $StateFile) {
    $base = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { $env:TEMP }
    $StateFile = Join-Path $base 'c4m-appcontrol-state.json'
}

function Write-Section([string] $Title) { Write-Host "::group::$Title" }
function Close-Section { Write-Host '::endgroup::' }

function Invoke-CiTool([string[]] $Arguments) {
    $output = & CiTool.exe @Arguments 2>&1 | Out-String
    $code = $LASTEXITCODE
    Write-Host "CiTool $($Arguments -join ' ') -> exit $code"
    Write-Host $output
    return [pscustomobject]@{ ExitCode = $code; Output = $output }
}

function Get-CiPolicies {
    $result = Invoke-CiTool @('--list-policies', '-json')
    $text = $result.Output
    $start = $text.IndexOf('{')
    if ($start -lt 0) { throw "CiTool --list-policies -json printed no JSON" }
    return @(($text.Substring($start) | ConvertFrom-Json).Policies)
}

function Get-NormalizedId([string] $Id) { return $Id.Trim().Trim('{', '}').ToLowerInvariant() }

function Read-State {
    if (-not (Test-Path -LiteralPath $StateFile)) { return $null }
    return Get-Content -LiteralPath $StateFile -Raw | ConvertFrom-Json
}

function Get-FullPath([string] $Path) {
    if (-not $Path) { return $null }
    return (Get-Item -LiteralPath $Path).FullName.TrimEnd('\')
}

function Test-Covered([string] $Path, [string[]] $Rules) {
    foreach ($rule in $Rules) {
        $prefix = $rule.TrimEnd('*').TrimEnd('\')
        if ($Path.StartsWith($prefix + '\', [StringComparison]::OrdinalIgnoreCase) -or
            $Path.Equals($prefix, [StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

function Resolve-Template {
    $inbox = @(Get-ChildItem -LiteralPath $ExamplePolicies -Filter '*.xml' -File -ErrorAction SilentlyContinue | ForEach-Object Name)
    Write-Host "Inbox example policies in ${ExamplePolicies}: $(if ($inbox) { $inbox -join ', ' } else { '(none)' })"
    if (Test-Path -LiteralPath $InboxSac) { Write-Host "Inbox template present: $InboxSac" }
    else { Write-Host "Inbox template absent: $InboxSac" }
    if ($Template) { return @{ Path = $Template; Kind = 'explicit' } }
    if ($PreferInbox -and (Test-Path -LiteralPath $InboxSac)) { return @{ Path = $InboxSac; Kind = 'inbox-smart-app-control' } }
    if (Test-Path -LiteralPath $VendoredTemplate) {
        if (-not (Test-Path -LiteralPath $VendoredPin)) { throw "Missing $VendoredPin (the vendored template's pinned SHA-256)" }
        $expected = ((Get-Content -LiteralPath $VendoredPin -Raw).Trim() -split '\s+')[0].ToLowerInvariant()
        $actual = (Get-FileHash -LiteralPath $VendoredTemplate -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actual -ne $expected) { throw "Vendored template SHA-256 $actual does not match the pin $expected" }
        return @{ Path = $VendoredTemplate; Kind = 'signed-reputable-vendored' }
    }
    if (Test-Path -LiteralPath $InboxSac) {
        Write-Warning 'The vendored SignedReputable.xml is missing; falling back to the inbox SmartAppControl.xml.'
        return @{ Path = $InboxSac; Kind = 'inbox-smart-app-control-fallback' }
    }
    if (Test-Path -LiteralPath $InboxAllowMicrosoft) {
        # SignedReputable = AllowMicrosoft + AuthRoot/ACS signers + ISG. build-policy.ps1
        # sets ISG (option 14); the AuthRoot signers are missing, so this is stricter.
        Write-Warning ('Neither the vendored SignedReputable.xml nor SmartAppControl.xml exists; using the inbox ' +
            'AllowMicrosoft.xml with ISG. It is STRICTER than Smart App Control (no AuthRoot signers): a blocked ' +
            'PSF-signed launcher here can be a false failure. Vendor SignedReputable.xml (policy/PROVENANCE.md).')
        return @{ Path = $InboxAllowMicrosoft; Kind = 'inbox-allow-microsoft-isg-fallback' }
    }
    throw "No App Control template: vendor policy/SignedReputable.xml (see e2e/chain/policy/PROVENANCE.md) or pass -Template."
}

function Get-RunnerAllowRules {
    $rules = [System.Collections.Generic.List[string]]::new()
    $worker = Get-Process -Name 'Runner.Worker' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($worker -and $worker.Path) { $rules.Add((Split-Path (Split-Path $worker.Path)) + '\*') }
    foreach ($directory in @($env:RUNNER_TOOL_CACHE, $env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:windir)) {
        if ($directory -and (Test-Path -LiteralPath $directory)) { $rules.Add($directory.TrimEnd('\') + '\*') }
    }
    foreach ($extra in $AllowPath) { if ($extra) { $rules.Add($extra) } }
    return @($rules | Select-Object -Unique)
}

function Invoke-Enable {
    $previous = Read-State
    if ($previous -and $previous.policy_id) { throw "A chain policy is already recorded in $StateFile; run 'disable' first." }
    $source = Resolve-Template
    Write-Host "Template: $($source.Kind) $($source.Path)"
    $work = Join-Path $WorkDir 'policy'
    New-Item -ItemType Directory -Force -Path $work | Out-Null

    $allowRules = Get-RunnerAllowRules
    foreach ($root in @($RuntimeRoot, $ProxyRoot, $WorkDir)) {
        $full = Get-FullPath $root
        if ($full -and (Test-Covered $full $allowRules)) { throw "An allow rule covers the test directory $full; refusing to enable." }
    }
    Write-Host "FilePath allow rules (runner only):`n  $($allowRules -join "`n  ")"
    $rulesFile = Join-Path $work 'allow-rules.txt'
    # With a BOM, so Windows PowerShell 5.1 reads it as UTF-8.
    Set-Content -LiteralPath $rulesFile -Value $allowRules -Encoding utf8BOM

    # ConfigCI is a Windows PowerShell module: build the policy there.
    Write-Section 'Build the policy (Windows PowerShell, ConfigCI)'
    $built = @(& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'build-policy.ps1') `
            -Source $source.Path -Work $work -Name $PolicyName -RulesFile $rulesFile 2>&1 | ForEach-Object { "$_" })
    $buildExit = $LASTEXITCODE
    $built | ForEach-Object { Write-Host $_ }
    Close-Section
    $policyId = (@($built | Where-Object { $_.Trim() }) | Select-Object -Last 1)
    if ($buildExit -ne 0 -or -not $policyId -or $policyId.Trim() -notmatch '^\{?[0-9a-fA-F-]{36}\}?$') {
        throw "Building the policy failed (exit $buildExit)"
    }
    $policyId = $policyId.Trim()
    $binary = Join-Path $work "$policyId.cip"
    if (-not (Test-Path -LiteralPath $binary)) { throw "The compiled policy $binary is missing" }

    Write-Section 'Intelligent Security Graph'
    try {
        & appidtel.exe start
        Write-Host "appidtel start -> exit $LASTEXITCODE"
    } catch {
        Write-Warning "appidtel start failed: $($_.Exception.Message) (ISG verdicts may be missing)"
    }
    foreach ($service in 'AppIDSvc', 'AppLockerFltr') {
        $query = (& sc.exe query $service | Out-String)
        Write-Host "$service`n$query"
    }
    Close-Section

    $startedAt = (Get-Date).ToUniversalTime()
    $state = [ordered]@{
        policy_id   = $policyId
        policy_name = $PolicyName
        template    = $source.Kind
        template_path = $source.Path
        started_at  = $startedAt.ToString('o')
        allow_rules = $allowRules
        work_dir    = $WorkDir
    }
    $state | ConvertTo-Json | Set-Content -LiteralPath $StateFile -Encoding utf8

    $applied = Invoke-CiTool @('--update-policy', $binary, '-json')
    if ($applied.ExitCode -ne 0) { throw "CiTool --update-policy failed with exit $($applied.ExitCode)" }
    $wanted = Get-NormalizedId $policyId
    $active = Get-CiPolicies | Where-Object { (Get-NormalizedId ([string] $_.PolicyID)) -eq $wanted }
    if (-not $active) { throw "Policy $policyId is not listed by CiTool -lp" }
    if (-not ($active | Where-Object { $_.IsEnforced -eq $true })) { throw "Policy $policyId is listed but not enforced" }
    Write-Host "ENFORCED: $policyId ($($source.Kind)) since $($state.started_at)"
    if ($env:GITHUB_ENV) { "C4M_APPCONTROL_STARTED=$($state.started_at)" | Add-Content -LiteralPath $env:GITHUB_ENV }
}

function New-UniqueCopy([string] $Source, [string] $Destination) {
    # Appended bytes leave the PE loadable but give it a hash nobody has seen.
    Copy-Item -LiteralPath $Source -Destination $Destination -Force
    # Not RandomNumberGenerator::Fill: its only overload takes a Span<byte>, which
    # PowerShell cannot bind a byte[] to. The instance GetBytes(byte[]) works everywhere.
    $random = [byte[]]::new(64)
    $generator = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $generator.GetBytes($random) } finally { $generator.Dispose() }
    $stream = [IO.File]::Open($Destination, [IO.FileMode]::Append)
    try { $stream.Write($random, 0, $random.Length) } finally { $stream.Dispose() }
    return $Destination
}

function New-UnsignedExe([string] $Destination) {
    # Fallback when no old unsigned exe is supplied: compile one with Windows PowerShell's csc.
    $source = 'public static class C4mNegative { public static int Main() { return 7; } }'
    $escaped = $Destination.Replace("'", "''")
    # Out-Host: anything the child prints must not become part of this function's return value.
    & powershell.exe -NoProfile -Command "Add-Type -TypeDefinition '$source' -Language CSharp -OutputAssembly '$escaped' -OutputType ConsoleApplication" 2>&1 | Out-Host
    if (-not (Test-Path -LiteralPath $Destination)) { throw "Could not build an unsigned negative-control exe" }
    return $Destination
}

function Start-Native([string] $Path, [string] $Arguments) {
    $info = [Diagnostics.ProcessStartInfo]::new($Path, $Arguments)
    $info.UseShellExecute = $false
    try {
        $process = [Diagnostics.Process]::Start($info)
        if (-not $process.WaitForExit(60000)) { $process.Kill(); return 'timeout' }
        return "exit:$($process.ExitCode)"
    } catch {
        $exception = $_.Exception
        while ($exception -and $exception -isnot [ComponentModel.Win32Exception]) { $exception = $exception.InnerException }
        if ($exception) { return "win32:$($exception.NativeErrorCode)" }
        return "error:$($_.Exception.Message)"
    }
}

function Get-Launcher([string] $Root, [string] $Name) {
    $launcher = Get-ChildItem -LiteralPath $Root -Recurse -File -Filter $Name | Select-Object -First 1
    if (-not $launcher) { throw "No $Name under $Root" }
    $descriptor = Join-Path $launcher.DirectoryName 'code4me-launch.json'
    $arguments = @()
    if (Test-Path -LiteralPath $descriptor) { $arguments = @((Get-Content -LiteralPath $descriptor -Raw | ConvertFrom-Json).args) }
    return [pscustomobject]@{ Path = $launcher.FullName; Directory = $launcher.DirectoryName; Args = $arguments }
}

$LoadAllScript = @'
import ctypes, json, os, sys
BLOCKED = {4551, 4556, 4557, 4558, 4559}
root = sys.argv[1]
loaded, blocked, other = 0, [], []
for directory, _, files in os.walk(root):
    for name in sorted(files):
        if not name.lower().endswith((".pyd", ".dll")):
            continue
        path = os.path.join(directory, name)
        try:
            ctypes.WinDLL(path)
            loaded += 1
        except OSError as error:
            text = f"{path}: {error}"
            if getattr(error, "winerror", None) in BLOCKED or "Application Control" in str(error):
                blocked.append(text)
            else:
                other.append(text)
print(json.dumps({"root": root, "loaded": loaded, "blocked": blocked, "other_failures": other}, indent=1))
sys.exit(1 if blocked else 0)
'@

function Invoke-Controls {
    $state = Read-State
    if (-not $state) { throw "No enforced policy recorded in $StateFile; run 'enable' first." }
    if (-not $RuntimeRoot -or -not $ProxyRoot) { throw "-RuntimeRoot and -ProxyRoot are required" }
    $controls = Join-Path $WorkDir 'controls'
    New-Item -ItemType Directory -Force -Path $controls | Out-Null
    $failures = [System.Collections.Generic.List[string]]::new()
    $runtime = Get-Launcher $RuntimeRoot 'code4me2-agent.exe'
    $proxy = Get-Launcher $ProxyRoot 'telemetry-acp-proxy.exe'

    Write-Section 'Negative control: never-seen unsigned exe'
    # Not `$negativeExe`: names ignore case, so that local would shadow -NegativeExe.
    $unsignedCopy = Join-Path $controls "neg-$([guid]::NewGuid().ToString('N').Substring(0, 8)).exe"
    if ($NegativeExe) {
        Write-Host "Source: $NegativeExe (supplied)"
        New-UniqueCopy $NegativeExe $unsignedCopy | Out-Null
    } else {
        Write-Host 'Source: an exe compiled here (no -NegativeExe supplied)'
        New-UniqueCopy (New-UnsignedExe (Join-Path $controls 'neg-source.exe')) $unsignedCopy | Out-Null
    }
    $signature = Get-AuthenticodeSignature -LiteralPath $unsignedCopy
    Write-Host "$unsignedCopy signature: $($signature.Status)"
    $outcome = Start-Native $unsignedCopy '--version'
    Write-Host "start -> $outcome"
    if ($outcome -ne 'win32:4551') { $failures.Add("unsigned exe was NOT blocked ($outcome): the policy is not biting") }
    Close-Section

    Write-Section 'Negative control: never-seen unsigned .pyd through the signed launcher'
    $pyds = @(Get-ChildItem -LiteralPath $RuntimeRoot -Recurse -File -Filter '*.pyd')
    $candidate = $pyds | Where-Object { $_.Name -like '_cffi_backend*' } | Select-Object -First 1
    if (-not $candidate) { $candidate = $pyds | Where-Object { (Get-AuthenticodeSignature -LiteralPath $_.FullName).Status -ne 'Valid' } | Select-Object -First 1 }
    if (-not $candidate) { $failures.Add('no unsigned .pyd in the runtime to build the .pyd control from') }
    else {
        $negativePyd = New-UniqueCopy $candidate.FullName (Join-Path $controls "neg-$([guid]::NewGuid().ToString('N').Substring(0, 8)).pyd")
        $loadOne = Join-Path $controls 'load_one.py'
        Set-Content -LiteralPath $loadOne -Value "import ctypes, sys`nctypes.WinDLL(sys.argv[1])`nprint('LOADED')" -Encoding utf8
        $output = & $runtime.Path -I -B $loadOne $negativePyd 2>&1 | Out-String
        Write-Host "from $($candidate.Name): $output"
        if ($output -notmatch 'WinError 4551') { $failures.Add("unsigned .pyd was NOT blocked: $($output.Trim())") }
    }
    Close-Section

    Write-Section 'Positive control: runtime self-check through its descriptor'
    $selfCheck = & $runtime.Path @($runtime.Args) --self-check 2>&1 | Out-String
    $selfCheckExit = $LASTEXITCODE
    Write-Host "exit $selfCheckExit`n$selfCheck"
    if ($selfCheckExit -ne 0 -or $selfCheck -notmatch '"status":\s*"ok"') { $failures.Add("runtime self-check failed (exit $selfCheckExit)") }
    Close-Section

    $loader = Join-Path $controls 'load_all.py'
    Set-Content -LiteralPath $loader -Value $LoadAllScript -Encoding utf8
    foreach ($tree in @(@{ Label = 'runtime'; Launcher = $runtime; Root = $RuntimeRoot }, @{ Label = 'proxy'; Launcher = $proxy; Root = $ProxyRoot })) {
        Write-Section "Positive control: every .pyd/.dll of the $($tree.Label) tree loads"
        $output = & $tree.Launcher.Path -I -B $loader $tree.Root 2>&1 | Out-String
        $code = $LASTEXITCODE
        Write-Host $output
        if ($code -ne 0) { $failures.Add("$($tree.Label) tree: a shipped native file was blocked (exit $code)") }
        Close-Section
    }

    if ($failures.Count -gt 0) {
        $failures | ForEach-Object { Write-Host "::error::$_" }
        throw "App Control controls failed: $($failures.Count) problem(s)"
    }
    Write-Host 'Controls passed: unsigned exe and .pyd blocked (4551); shipped files load; self-check ok.'
}

function Invoke-Report {
    $state = Read-State
    $since = (Get-Date).AddHours(-6)
    if ($state -and $state.started_at) {
        # ConvertFrom-Json (pwsh 7) already turns ISO-8601 strings into DateTime values.
        $raw = $state.started_at
        if ($raw -is [datetime]) { $since = $raw.ToLocalTime() }
        else {
            $since = [datetime]::Parse([string] $raw, [Globalization.CultureInfo]::InvariantCulture,
                [Globalization.DateTimeStyles]::RoundtripKind).ToLocalTime()
        }
    }
    $events = @(Get-WinEvent -FilterHashtable @{ LogName = 'Microsoft-Windows-CodeIntegrity/Operational'; Id = 3076, 3077, 3089, 3099; StartTime = $since } -ErrorAction SilentlyContinue |
        Sort-Object TimeCreated)
    Write-Host "CodeIntegrity Operational events since $($since.ToString('o')): $($events.Count)"
    Write-Section 'Events 3076/3077/3099'
    $events | Where-Object { $_.Id -ne 3089 } | Format-List TimeCreated, Id, Message | Out-String -Width 400 | Write-Host
    Close-Section
    Write-Section 'Events 3089 (signature information)'
    $events | Where-Object { $_.Id -eq 3089 } | Format-List TimeCreated, Message | Out-String -Width 400 | Write-Host
    Close-Section

    # The verdict needs the blocked FILE of each 3077 (its `File Name` field), not the
    # whole message, which also names the loading process: ci_events.py decides.
    $folder = if ($OutDir) { $OutDir } else { $WorkDir }
    New-Item -ItemType Directory -Force -Path $folder | Out-Null
    $records = @($events | ForEach-Object {
            [ordered]@{
                id      = $_.Id
                time    = if ($_.TimeCreated) { $_.TimeCreated.ToUniversalTime().ToString('o') } else { '' }
                message = [string] $_.Message
                xml     = $_.ToXml()
            }
        })
    $dump = Join-Path $folder 'codeintegrity-events.raw.json'
    ConvertTo-Json -InputObject $records -Depth 3 | Set-Content -LiteralPath $dump -Encoding utf8
    $classifier = @((Join-Path $PSScriptRoot 'ci_events.py'), '--events', $dump, '--controls', (Join-Path $WorkDir 'controls'))
    foreach ($tree in @($RuntimeRoot, $ProxyRoot)) { if ($tree) { $classifier += @('--root', $tree) } }
    if ($OutDir) { $classifier += @('--out', (Join-Path $OutDir 'codeintegrity-events.json')) }
    # Not in a collapsed group: the verdict lines are the point of this step.
    & $Python @classifier
    $verdict = $LASTEXITCODE
    if ($verdict -eq 1) { throw "A 3077 event blocked a file under the runtime or proxy roots (see above)" }
    if ($verdict -ne 0) { throw "ci_events.py could not classify the events (exit $verdict)" }
}

function Invoke-Disable {
    $state = Read-State
    if (-not $state -or -not $state.policy_id) { Write-Host "No chain policy recorded in $StateFile; nothing to remove."; return }
    $removed = Invoke-CiTool @('--remove-policy', [string] $state.policy_id, '-json')
    $wanted = Get-NormalizedId ([string] $state.policy_id)
    $still = @(Get-CiPolicies | Where-Object { (Get-NormalizedId ([string] $_.PolicyID)) -eq $wanted -and $_.IsEnforced -eq $true })
    if ($still.Count -gt 0) { Write-Warning "Policy $($state.policy_id) is still listed as enforced (a reboot may be required)." }
    else { Write-Host "Removed policy $($state.policy_id) (CiTool exit $($removed.ExitCode))." }
    Remove-Item -LiteralPath $StateFile -Force
}

function Invoke-ProbeSac {
    $key = 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy'
    $summary = [System.Collections.Generic.List[string]]::new()
    try {
        $before = (Get-ItemProperty -LiteralPath $key -ErrorAction SilentlyContinue).VerifiedAndReputablePolicyState
        $summary.Add("VerifiedAndReputablePolicyState before: $before")
        if (-not (Test-Path -LiteralPath $key)) { New-Item -Path $key -Force | Out-Null }
        New-ItemProperty -LiteralPath $key -Name 'VerifiedAndReputablePolicyState' -Value 1 -PropertyType DWord -Force | Out-Null
        $refresh = Invoke-CiTool @('--refresh', '-json')
        $summary.Add("CiTool --refresh exit $($refresh.ExitCode)")
        $sac = @(Get-CiPolicies | Where-Object { [string] $_.FriendlyName -match 'VerifiedAndReputable' -or (Get-NormalizedId ([string] $_.PolicyID)) -eq $SacPolicyId })
        if ($sac.Count -eq 0) { $summary.Add('VerifiedAndReputableDesktop is not listed') }
        foreach ($policy in $sac) { $summary.Add("$($policy.FriendlyName) $($policy.PolicyID): IsEnforced=$($policy.IsEnforced)") }
        $enforced = @($sac | Where-Object { $_.IsEnforced -eq $true }).Count -gt 0
        $summary.Add("Real Smart App Control enforced in place: $enforced")
    } catch {
        $summary.Add("probe error: $($_.Exception.Message)")
    }
    $summary | ForEach-Object { Write-Host $_ }
    if ($env:GITHUB_STEP_SUMMARY) {
        @('### Smart App Control probe (informational)', '') + @($summary | ForEach-Object { "- $_" }) |
            Add-Content -LiteralPath $env:GITHUB_STEP_SUMMARY
    }
}

switch ($Command) {
    'enable' { Invoke-Enable }
    'controls' { Invoke-Controls }
    'report' { Invoke-Report }
    'disable' { Invoke-Disable }
    'probe-sac' {
        try { Invoke-ProbeSac } catch { Write-Host "probe-sac: $($_.Exception.Message)" }
    }
}
# A failure above has already thrown; leave no stale native exit code behind for the caller.
exit 0
