<#
.SYNOPSIS
  Build the chain's App Control policies (Windows PowerShell 5.1, ConfigCI module).

.DESCRIPTION
  Called by appcontrol.ps1 through powershell.exe, because ConfigCI is a Windows
  PowerShell module. Never applies anything: appcontrol.ps1 does that. Prints the
  PolicyID as the last output line.

  -Mode base          <Work>\<Name>.xml and <Work>\<PolicyID>.cip from the template
                      -Source, with the FilePath allow rules in -RulesFile (runner
                      directories only), enforced, ISG on (off with -NoIsg: then only
                      signers, the runner paths and supplemental rules allow code),
                      script enforcement off, supplemental policies allowed.
  -Mode supplemental  A supplemental policy for -BasePolicyId with one Hash rule set
                      per file in the directory -Source (the pinned wheel files),
                      user-mode. -Expected is the number of files that must each get
                      a SHA-256 hash rule.
#>
param(
    [Parameter(Mandatory = $true)] [string] $Source,
    [Parameter(Mandatory = $true)] [string] $Work,
    [Parameter(Mandatory = $true)] [string] $Name,
    [string] $RulesFile,
    [ValidateSet('base', 'supplemental')] [string] $Mode = 'base',
    [string] $BasePolicyId,
    [int] $Expected = 0,
    [switch] $NoIsg
)

$ErrorActionPreference = 'Stop'
Import-Module ConfigCI
New-Item -ItemType Directory -Force -Path $Work | Out-Null

if ($Mode -eq 'supplemental') {
    if (-not $BasePolicyId) { throw '-BasePolicyId is required for a supplemental policy' }
    # Get-SystemDriver and New-CIPolicyRule each write ONE collection object; the pipeline
    # unrolls it into items (@(...) alone would wrap the collection, which no parameter binds).
    $scanned = @(Get-SystemDriver -ScanPath $Source -UserPEs -NoScript -NoShadowCopy | ForEach-Object { $_ })
    Write-Host "Scanned $($scanned.Count) file(s) in $Source"
    if ($scanned.Count -eq 0) { throw "Get-SystemDriver found no PE file in $Source" }
    $hashRules = @(New-CIPolicyRule -DriverFiles $scanned -Level Hash | ForEach-Object { $_ })
    Write-Host "Hash rules: $($hashRules.Count)"
    $supplemental = Join-Path $Work "$Name.xml"
    New-CIPolicy -FilePath $supplemental -Rules $hashRules -UserPEs -MultiplePolicyFormat | Out-Null
    try { Set-RuleOption -FilePath $supplemental -Option 3 -Delete } catch { Write-Host 'Audit mode already absent' }
    Set-CIPolicyIdInfo -FilePath $supplemental -PolicyName $Name -SupplementsBasePolicyID $BasePolicyId | Out-Null
    [xml] $document = Get-Content -LiteralPath $supplemental -Raw
    $allow = @($document.SiPolicy.FileRules.Allow | Where-Object { $_.Hash })
    # SHA-256 Authenticode (and page) hashes are 64 hex characters; every pinned file needs one.
    $sha256 = @($allow | Where-Object { ([string] $_.Hash).Length -eq 64 })
    Write-Host ("Supplemental $($document.SiPolicy.PolicyID) ($($document.SiPolicy.PolicyType)) for base " +
        "$($document.SiPolicy.BasePolicyID): $($allow.Count) hash rules, $($sha256.Count) of them SHA-256")
    $allow | Select-Object -First 8 | ForEach-Object { Write-Host "  $($_.FriendlyName)" }
    if ($Expected -gt 0 -and $sha256.Count -lt $Expected) {
        throw "Only $($sha256.Count) SHA-256 hash rules for $Expected pinned files"
    }
    $id = [string] $document.SiPolicy.PolicyID
    if (-not $id) { throw 'The supplemental policy has no PolicyID' }
    ConvertFrom-CIPolicy -XmlFilePath $supplemental -BinaryFilePath (Join-Path $Work "$id.cip") | Out-Null
    Write-Output $id
    exit 0
}

if (-not $RulesFile) { throw '-RulesFile is required for a base policy' }
$templateCopy = Join-Path $Work 'template.xml'
Copy-Item -LiteralPath $Source -Destination $templateCopy -Force

# Rule options the cmdlets cannot express: Smart App Control's lockdown switch, and audit mode.
[xml] $template = Get-Content -LiteralPath $templateCopy -Raw
$namespaces = New-Object System.Xml.XmlNamespaceManager($template.NameTable)
$namespaces.AddNamespace('si', 'urn:schemas-microsoft-com:sipolicy')
foreach ($option in @('Enabled:Conditional Windows Lockdown Policy', 'Enabled:Audit Mode')) {
    foreach ($node in @($template.SelectNodes("//si:Rules/si:Rule[si:Option='$option']", $namespaces))) {
        [void] $node.ParentNode.RemoveChild($node)
        Write-Host "Removed rule option: $option"
    }
}
$template.Save($templateCopy)
$signers = @($template.SiPolicy.Signers.Signer | ForEach-Object { [string] $_.Name })
Write-Host "Template signers ($($signers.Count)): $($signers -join '; ')"

$rules = @()
foreach ($path in @(Get-Content -LiteralPath $RulesFile)) {
    if ($path) { $rules += New-CIPolicyRule -FilePathRule $path }
}

$policy = Join-Path $Work "$Name.xml"
Merge-CIPolicy -PolicyPaths $templateCopy -Rules $rules -OutputFilePath $policy | Out-Null
# 0 UMCI, 6 unsigned policy, 11 script enforcement off (pwsh steps keep FullLanguage),
# 14 ISG reputation, 16 update without reboot, 17 supplemental policies (the pinned
# wheels), 18 FilePath rules on user-writable runner paths.
foreach ($option in @(0, 6, 11, 14, 16, 17, 18)) { Set-RuleOption -FilePath $policy -Option $option }
try { Set-RuleOption -FilePath $policy -Option 3 -Delete } catch { Write-Host 'Audit mode already absent' }
if ($NoIsg) { Set-RuleOption -FilePath $policy -Option 14 -Delete }
Set-CIPolicyIdInfo -FilePath $policy -PolicyName $Name -ResetPolicyID | Out-Null

[xml] $final = Get-Content -LiteralPath $policy -Raw
$id = [string] $final.SiPolicy.PolicyID
if (-not $id) { throw 'The merged policy has no PolicyID' }
$options = @($final.SiPolicy.Rules.Rule | ForEach-Object { $_.Option })
Write-Host ("Policy options:`n  " + ($options -join "`n  "))
if ($options -contains 'Enabled:Audit Mode') { throw 'The policy is still in audit mode' }
if ($NoIsg -and ($options -contains 'Enabled:Intelligent Security Graph Authorization')) { throw 'ISG is still enabled' }
ConvertFrom-CIPolicy -XmlFilePath $policy -BinaryFilePath (Join-Path $Work "$id.cip") | Out-Null
Write-Output $id
