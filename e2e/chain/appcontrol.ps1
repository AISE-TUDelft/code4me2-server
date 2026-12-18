#Requires -Version 7.0
<#
.SYNOPSIS
  The custom App Control policy for the chain on a GitHub-hosted Windows runner, and the
  Windows-only inputs (signatures, Defender state) the Python controls need.

.DESCRIPTION
  Sub-commands (`disable` must run even after a failure):

    enable      Build an ENFORCED base policy from Microsoft's SignedReputable template
                (vendored in policy/, SHA-256 pinned) or, with -PreferInbox, the inbox
                %WINDIR%\schemas\CodeIntegrity\ExamplePolicies\SmartAppControl.xml: signer
                rules + ISG, script enforcement off, supplemental policies allowed,
                FilePath allow rules for the runner's own directories only (never the test
                directories). Start ISG (appidtel), apply with `CiTool --update-policy`,
                verify with `CiTool -lp` that it is enforced, export C4M_APPCONTROL_STARTED.
                This is the "reputation" stage: whatever runs is trusted by a signature
                or by ISG reputation.
    pin         The "pinned-wheels" stage, independent of cloud reputation: a NEW base
                policy from the same template WITHOUT ISG (signers + the runner paths
                only), a supplemental policy with Hash rules for the files in -PinDir
                (provenance.py copies there only shipped files that are unsigned, or
                signed with an expired certificate, AND byte-identical to a file in the
                locked PyPI wheels or the SHA-256-pinned python.org embeddable
                package), then the reputation base is
                removed. Even if that removal waited for a reboot, two base policies
                must both allow a file, so the ISG-free policy still decides. Export
                C4M_APPCONTROL_PINNED.
    disable     Remove every chain policy (idempotent).
    signatures  Authenticode status of each file listed in -ListFile, as JSON in -OutFile
                (run before any policy; provenance.py joins it with the wheels).
    defender    Defender and cloud-protection state, an attempt to switch cloud-delivered
                protection (MAPS) and real-time monitoring on so ISG can reach the cloud
                (GitHub's images ship MAPSReporting 0), ISG diagnostic events (CI
                TestFlags 0x300) and the CodeIntegrity Verbose channel. Writes the step
                output cloud=true|false (the reputation stage gates only when true).
                Never fails.

  enable, pin, disable and defender change the machine's App Control policies or Defender
  settings. They refuse to run unless on an ephemeral GitHub-hosted runner
  (GITHUB_ACTIONS=true and RUNNER_ENVIRONMENT=github-hosted); on a throwaway VM you will
  discard, pass -YesThisIsAThrowawayVm. Never run them on your own PC. `signatures` only reads.

  The negative/positive controls and the event report are Python (controls.py): they
  must also run under real Smart App Control, where unsigned PowerShell may be
  constrained.

  Template order: -Template; with -PreferInbox the inbox SmartAppControl.xml; the vendored
  SignedReputable.xml (SHA-256 pinned); the inbox SmartAppControl.xml; last, the inbox
  AllowMicrosoft.xml with ISG on, which is STRICTER (no AuthRoot signers).

  PowerShell variable names ignore case: a function-local `$name` silently shadows the
  script parameter `$Name`. tests/test_chain_appcontrol.py checks this file for it.

.EXAMPLE
  pwsh e2e/chain/appcontrol.ps1 enable -RuntimeRoot $rt -ProxyRoot $px -PreferInbox
  pwsh e2e/chain/appcontrol.ps1 pin -PinDir $pins
  pwsh e2e/chain/appcontrol.ps1 disable
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('enable', 'pin', 'disable', 'signatures', 'defender')]
    [string] $Command,
    [string] $StateFile,
    [string] $Template,
    [switch] $PreferInbox,
    [string[]] $AllowPath = @(),
    [string] $RuntimeRoot,
    [string] $ProxyRoot,
    [string] $PinDir,
    [string] $ListFile,
    [string] $OutFile,
    [string] $WorkDir = (Join-Path $env:SystemDrive 'c4m-appcontrol'),
    [string] $OutDir,
    # DANGER: lets enable/pin/disable/defender run outside an ephemeral GitHub-hosted runner.
    [switch] $YesThisIsAThrowawayVm
)

$ErrorActionPreference = 'Stop'
# Native exit codes are checked explicitly below.
$PSNativeCommandUseErrorActionPreference = $false
$PolicyName = 'c4m-chain-signed-reputable'
$SupplementalName = 'c4m-chain-pinned-wheels'
$PinnedBaseName = 'c4m-chain-signers-no-isg'
$ExamplePolicies = Join-Path $env:windir 'schemas\CodeIntegrity\ExamplePolicies'
$InboxSac = Join-Path $ExamplePolicies 'SmartAppControl.xml'
$InboxAllowMicrosoft = Join-Path $ExamplePolicies 'AllowMicrosoft.xml'
$VendoredTemplate = Join-Path $PSScriptRoot 'policy\SignedReputable.xml'
$VendoredPin = Join-Path $PSScriptRoot 'policy\SignedReputable.xml.sha256'
$StatusFields = @('AMServiceEnabled', 'AntivirusEnabled', 'RealTimeProtectionEnabled', 'BehaviorMonitorEnabled',
    'IoavProtectionEnabled', 'OnAccessProtectionEnabled', 'IsTamperProtected', 'AMRunningMode', 'AMProductVersion',
    'AntivirusSignatureVersion', 'DefenderSignaturesOutOfDate')
$PreferenceFields = @('MAPSReporting', 'SubmitSamplesConsent', 'DisableRealtimeMonitoring', 'DisableBlockAtFirstSeen',
    'DisableIOAVProtection', 'CloudBlockLevel', 'CloudExtendedTimeout', 'ExclusionPath', 'ExclusionProcess')
if (-not $StateFile) {
    $base = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { $env:TEMP }
    $StateFile = Join-Path $base 'c4m-appcontrol-state.json'
}

function Write-Section([string] $Title) { Write-Host "::group::$Title" }
function Close-Section { Write-Host '::endgroup::' }

# Every command that deploys or removes a policy or changes Defender settings calls this first.
function Assert-EphemeralRunner {
    if ($env:GITHUB_ACTIONS -eq 'true' -and $env:RUNNER_ENVIRONMENT -eq 'github-hosted') { return }
    if ($YesThisIsAThrowawayVm) {
        Write-Warning "-YesThisIsAThrowawayVm: '$Command' changes App Control / Defender state on a machine that is not a GitHub-hosted runner."
        return
    }
    throw ("REFUSED: '$Command' changes this machine's App Control policies or Defender settings and runs only on an " +
        "ephemeral GitHub-hosted runner (GITHUB_ACTIONS=true and RUNNER_ENVIRONMENT=github-hosted; here " +
        "GITHUB_ACTIONS='$($env:GITHUB_ACTIONS)', RUNNER_ENVIRONMENT='$($env:RUNNER_ENVIRONMENT)'). On a throwaway VM " +
        'you will discard, pass -YesThisIsAThrowawayVm. Never on your own PC.')
}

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

function Save-State($State) {
    $State | ConvertTo-Json | Set-Content -LiteralPath $StateFile -Encoding utf8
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
        Write-Warning 'The vendored SignedReputable.xml is missing; using the inbox SmartAppControl.xml.'
        return @{ Path = $InboxSac; Kind = 'inbox-smart-app-control-fallback' }
    }
    if (Test-Path -LiteralPath $InboxAllowMicrosoft) {
        Write-Warning ('Neither SignedReputable.xml nor SmartAppControl.xml exists; using the inbox AllowMicrosoft.xml ' +
            'with ISG. It is STRICTER than Smart App Control (no AuthRoot signers).')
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

function Invoke-PolicyBuild([string[]] $Arguments) {
    # ConfigCI is a Windows PowerShell module: build there. The PolicyID is the last line.
    $built = @(& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot 'build-policy.ps1') @Arguments 2>&1 |
            ForEach-Object { "$_" })
    $buildExit = $LASTEXITCODE
    $built | ForEach-Object { Write-Host $_ }
    $id = (@($built | Where-Object { $_.Trim() }) | Select-Object -Last 1)
    if ($buildExit -ne 0 -or -not $id -or $id.Trim() -notmatch '^\{?[0-9a-fA-F-]{36}\}?$') {
        throw "Building the policy failed (exit $buildExit)"
    }
    return $id.Trim()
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

    Write-Section 'Build the base policy (Windows PowerShell, ConfigCI)'
    $policyId = Invoke-PolicyBuild @('-Mode', 'base', '-Source', $source.Path, '-Work', $work, '-Name', $PolicyName, '-RulesFile', $rulesFile)
    Close-Section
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
    Save-State ([ordered]@{
            policy_id     = $policyId
            policy_name   = $PolicyName
            template      = $source.Kind
            template_path = $source.Path
            started_at    = $startedAt.ToString('o')
            allow_rules   = $allowRules
            work_dir      = $WorkDir
        })
    $applied = Invoke-CiTool @('--update-policy', $binary, '-json')
    if ($applied.ExitCode -ne 0) { throw "CiTool --update-policy failed with exit $($applied.ExitCode)" }
    $wanted = Get-NormalizedId $policyId
    $active = Get-CiPolicies | Where-Object { (Get-NormalizedId ([string] $_.PolicyID)) -eq $wanted }
    if (-not $active) { throw "Policy $policyId is not listed by CiTool -lp" }
    if (-not ($active | Where-Object { $_.IsEnforced -eq $true })) { throw "Policy $policyId is listed but not enforced" }
    Write-Host "ENFORCED: $policyId ($($source.Kind)) since $($startedAt.ToString('o'))"
    if ($env:GITHUB_ENV) { "C4M_APPCONTROL_STARTED=$($startedAt.ToString('o'))" | Add-Content -LiteralPath $env:GITHUB_ENV }
}

function Invoke-Pin {
    $state = Read-State
    if (-not $state -or -not $state.policy_id) { throw "No base policy recorded in $StateFile; run 'enable' first." }
    if ($state.PSObject.Properties['supplemental_id'] -and $state.supplemental_id) {
        throw "Pinned rules are already applied ($($state.supplemental_id))."
    }
    if (-not $PinDir -or -not (Test-Path -LiteralPath $PinDir)) { throw '-PinDir (from provenance.py check --pin-dir) is required' }
    $pinned = @(Get-ChildItem -LiteralPath $PinDir -File | Where-Object { $_.Extension -in '.dll', '.exe' })
    if ($pinned.Count -eq 0) { throw "No file to pin in $PinDir" }
    Write-Host "Pinning $($pinned.Count) distinct wheel-identical file(s) by hash:"
    $pinned | ForEach-Object { Write-Host "  $($_.Name)" }
    $work = Join-Path $WorkDir 'policy-pinned'
    New-Item -ItemType Directory -Force -Path $work | Out-Null
    $rulesFile = Join-Path $work 'allow-rules.txt'
    Set-Content -LiteralPath $rulesFile -Value @($state.allow_rules) -Encoding utf8BOM

    Write-Section 'Build the ISG-free base policy (Windows PowerShell, ConfigCI)'
    $pinnedBaseId = Invoke-PolicyBuild @('-Mode', 'base', '-Source', ([string] $state.template_path), '-Work', $work,
        '-Name', $PinnedBaseName, '-RulesFile', $rulesFile, '-NoIsg')
    Close-Section
    Write-Section 'Build the pinned-wheels supplemental policy (Windows PowerShell, ConfigCI)'
    $supplementalId = Invoke-PolicyBuild @('-Mode', 'supplemental', '-Source', $PinDir, '-Work', $work, '-Name', $SupplementalName,
        '-BasePolicyId', $pinnedBaseId, '-Expected', [string] $pinned.Count)
    Close-Section
    foreach ($id in @($pinnedBaseId, $supplementalId)) {
        if (-not (Test-Path -LiteralPath (Join-Path $work "$id.cip"))) { throw "The compiled policy $id.cip is missing" }
    }

    # Record before applying, so `disable` removes whatever got applied.
    $state | Add-Member -NotePropertyName pinned_base_id -NotePropertyValue $pinnedBaseId -Force
    $state | Add-Member -NotePropertyName supplemental_id -NotePropertyValue $supplementalId -Force
    Save-State $state
    foreach ($id in @($pinnedBaseId, $supplementalId)) {
        $applied = Invoke-CiTool @('--update-policy', (Join-Path $work "$id.cip"), '-json')
        if ($applied.ExitCode -ne 0) { throw "CiTool --update-policy $id failed with exit $($applied.ExitCode)" }
    }
    $removed = Invoke-CiTool @('--remove-policy', ([string] $state.policy_id), '-json')
    Write-Host "Removed the reputation base $($state.policy_id) (CiTool exit $($removed.ExitCode))"
    $listing = Get-CiPolicies
    foreach ($id in @($pinnedBaseId, $supplementalId, [string] $state.policy_id)) {
        $wanted = Get-NormalizedId $id
        $found = @($listing | Where-Object { (Get-NormalizedId ([string] $_.PolicyID)) -eq $wanted })
        if ($found.Count -eq 0) { Write-Host "Not listed: $id" }
        $found | ForEach-Object { Write-Host "Listed: $($_.FriendlyName) $($_.PolicyID) base=$($_.BasePolicyID) IsEnforced=$($_.IsEnforced) IsAuthorized=$($_.IsAuthorized)" }
    }
    $enforcedBase = @($listing | Where-Object { (Get-NormalizedId ([string] $_.PolicyID)) -eq (Get-NormalizedId $pinnedBaseId) -and $_.IsEnforced -eq $true })
    if ($enforcedBase.Count -eq 0) { throw "The ISG-free base policy $pinnedBaseId is not enforced" }
    $supplemental = @($listing | Where-Object { (Get-NormalizedId ([string] $_.PolicyID)) -eq (Get-NormalizedId $supplementalId) })
    if ($supplemental.Count -eq 0) { throw "The supplemental policy $supplementalId is not listed" }

    $pinnedAt = (Get-Date).ToUniversalTime()
    $state | Add-Member -NotePropertyName pinned_at -NotePropertyValue $pinnedAt.ToString('o') -Force
    Save-State $state
    Write-Host "PINNED: base $pinnedBaseId (no ISG) + supplemental $supplementalId since $($pinnedAt.ToString('o'))"
    if ($env:GITHUB_ENV) { "C4M_APPCONTROL_PINNED=$($pinnedAt.ToString('o'))" | Add-Content -LiteralPath $env:GITHUB_ENV }
}

function Invoke-Disable {
    $state = Read-State
    if (-not $state -or -not $state.policy_id) { Write-Host "No chain policy recorded in $StateFile; nothing to remove."; return }
    $ids = @()
    foreach ($key in 'supplemental_id', 'pinned_base_id') {
        if ($state.PSObject.Properties[$key] -and $state.$key) { $ids += [string] $state.$key }
    }
    $ids += [string] $state.policy_id
    foreach ($id in $ids) {
        $removed = Invoke-CiTool @('--remove-policy', $id, '-json')
        $wanted = Get-NormalizedId $id
        $still = @(Get-CiPolicies | Where-Object { (Get-NormalizedId ([string] $_.PolicyID)) -eq $wanted -and $_.IsEnforced -eq $true })
        if ($still.Count -gt 0) { Write-Warning "Policy $id is still listed as enforced (a reboot may be required)." }
        else { Write-Host "Removed policy $id (CiTool exit $($removed.ExitCode))." }
    }
    Remove-Item -LiteralPath $StateFile -Force
}

function Invoke-Signatures {
    if (-not $ListFile -or -not $OutFile) { throw '-ListFile and -OutFile are required' }
    $paths = @(Get-Content -LiteralPath $ListFile -Encoding utf8 | Where-Object { $_.Trim() })
    $records = [System.Collections.Generic.List[object]]::new()
    foreach ($file in $paths) {
        $signature = Get-AuthenticodeSignature -LiteralPath $file
        $certificate = $signature.SignerCertificate
        # App Control policies with "Revoked Expired As Unsigned" (the Smart App Control template)
        # treat a signature whose signer certificate has expired as unsigned: record its validity.
        $records.Add([ordered]@{
                path        = $file
                status      = [string] $signature.Status
                type        = [string] $signature.SignatureType
                signer      = if ($certificate) { $certificate.Subject } else { $null }
                issuer      = if ($certificate) { $certificate.Issuer } else { $null }
                not_before  = if ($certificate) { $certificate.NotBefore.ToUniversalTime().ToString('o') } else { $null }
                not_after   = if ($certificate) { $certificate.NotAfter.ToUniversalTime().ToString('o') } else { $null }
                timestamped = [bool] $signature.TimeStamperCertificate
                message     = [string] $signature.StatusMessage
            })
    }
    $folder = Split-Path -Parent $OutFile
    if ($folder) { New-Item -ItemType Directory -Force -Path $folder | Out-Null }
    ConvertTo-Json -InputObject @($records) -Depth 3 | Set-Content -LiteralPath $OutFile -Encoding utf8
    $records | Group-Object { $_.status } | ForEach-Object { Write-Host "$($_.Name): $($_.Count)" }
    $records | Where-Object { $_.status -eq 'Valid' } | Group-Object { $_.signer } |
        ForEach-Object { Write-Host "  signed by $($_.Name): $($_.Count)" }
}

function Get-DefenderState {
    $snapshot = [ordered]@{}
    try { $snapshot.status = Get-MpComputerStatus -ErrorAction Stop | Select-Object $StatusFields }
    catch { $snapshot.status_error = $_.Exception.Message }
    try { $snapshot.preferences = Get-MpPreference -ErrorAction Stop | Select-Object $PreferenceFields }
    catch { $snapshot.preferences_error = $_.Exception.Message }
    try {
        $service = Get-Service -Name WinDefend -ErrorAction Stop
        $snapshot.windefend = "$($service.Status) ($($service.StartType))"
    } catch { $snapshot.windefend = "absent: $($_.Exception.Message)" }
    return $snapshot
}

function Get-AppIdServices {
    $states = [ordered]@{}
    foreach ($service in 'AppIDSvc', 'appid', 'applockerfltr') {
        $query = (& sc.exe query $service 2>&1 | Out-String)
        $states[$service] = if ($query -match 'STATE\s*:\s*\d+\s+(\w+)') { $Matches[1] } else { "unknown (exit $LASTEXITCODE)" }
    }
    return $states
}

function Invoke-Defender {
    $folder = if ($OutDir) { $OutDir } else { $WorkDir }
    New-Item -ItemType Directory -Force -Path $folder | Out-Null
    $document = [ordered]@{ at = (Get-Date).ToUniversalTime().ToString('o') }
    $document.before = Get-DefenderState
    Write-Section 'Defender before'
    $document.before | ConvertTo-Json -Depth 4 | Write-Host
    Close-Section

    $attempts = [System.Collections.Generic.List[string]]::new()
    foreach ($setting in @(@{ MAPSReporting = 'Advanced' }, @{ SubmitSamplesConsent = 'SendSafeSamples' },
            @{ DisableRealtimeMonitoring = $false }, @{ DisableBlockAtFirstSeen = $false }, @{ DisableIOAVProtection = $false })) {
        $label = ($setting.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value)" }) -join ' '
        try { Set-MpPreference @setting -ErrorAction Stop; $attempts.Add("set $label") }
        catch { $attempts.Add("could not set ${label}: $($_.Exception.Message)") }
    }
    $document.attempts = $attempts
    $attempts | ForEach-Object { Write-Host $_ }
    Start-Sleep -Seconds 5
    $document.after = Get-DefenderState
    Write-Section 'Defender after'
    $document.after | ConvertTo-Json -Depth 4 | Write-Host
    Close-Section

    # ISG/managed-installer diagnostics: 0x300 adds 3090 (allowed by ISG) to 3091/3092.
    try {
        New-ItemProperty -LiteralPath 'HKLM:\SYSTEM\CurrentControlSet\Control\CI' -Name TestFlags -Value 0x300 -PropertyType DWord -Force | Out-Null
        $document.ci_testflags = '0x300'
    } catch { $document.ci_testflags = "failed: $($_.Exception.Message)" }
    $verbose = (& wevtutil.exe sl 'Microsoft-Windows-CodeIntegrity/Verbose' /e:true /q:true 2>&1 | Out-String).Trim()
    $document.verbose_channel = "wevtutil sl /e:true exit $LASTEXITCODE $verbose"
    try {
        $document.ci_policy_registry = Get-ItemProperty -LiteralPath 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy' -ErrorAction Stop |
            Select-Object * -ExcludeProperty PS*
    } catch { $document.ci_policy_registry = "unreadable: $($_.Exception.Message)" }
    Write-Host "CI TestFlags: $($document.ci_testflags); $($document.verbose_channel)"
    # The AppID plumbing ISG (and Smart App Control's reputation check) uses: record whether it
    # ran by itself, then start it, BEFORE the A/B baseline of the real-SAC leg, so the baseline
    # and the switched-on rounds differ only in the switch.
    $document.appid_services_before = Get-AppIdServices
    $appidtel = (& appidtel.exe start 2>&1 | Out-String).Trim()
    $document.appidtel_start = "exit $LASTEXITCODE $appidtel"
    $document.appid_services_after = Get-AppIdServices
    Write-Host "AppID services before: $($document.appid_services_before | ConvertTo-Json -Compress); appidtel start: $($document.appidtel_start); after: $($document.appid_services_after | ConvertTo-Json -Compress)"
    # Cloud-delivered protection on (MAPS reporting, antimalware service running): ISG can ask
    # Microsoft's cloud, as on a consumer Windows 11 where it is on by default.
    $maps = if ($document.after.preferences) { [int] $document.after.preferences.MAPSReporting } else { 0 }
    $service = $document.after.status -and $document.after.status.AMServiceEnabled -eq $true
    $document.cloud_protection = ($maps -ne 0) -and $service
    Write-Host "Cloud-delivered protection on: $($document.cloud_protection) (MAPSReporting=$maps, AMServiceEnabled=$service)"
    if ($env:GITHUB_OUTPUT) { "cloud=$(([string] $document.cloud_protection).ToLowerInvariant())" | Add-Content -LiteralPath $env:GITHUB_OUTPUT }
    $document | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $folder 'defender.json') -Encoding utf8
    $global:LASTEXITCODE = 0
}

if ($Command -in @('enable', 'pin', 'disable', 'defender')) { Assert-EphemeralRunner }
switch ($Command) {
    'enable' { Invoke-Enable }
    'pin' { Invoke-Pin }
    'disable' { Invoke-Disable }
    'signatures' { Invoke-Signatures }
    'defender' { Invoke-Defender }
}
# A failure above has already thrown; leave no stale native exit code behind for the caller.
exit 0
