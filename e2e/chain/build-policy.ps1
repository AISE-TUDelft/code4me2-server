<#
.SYNOPSIS
  Build the chain's enforced App Control policy (Windows PowerShell 5.1, ConfigCI module).

.DESCRIPTION
  Called by appcontrol.ps1 `enable` through powershell.exe, because ConfigCI is a Windows
  PowerShell module. Writes <Work>\<Name>.xml and <Work>\<PolicyID>.cip and prints the
  PolicyID as the last output line. Never applies anything: appcontrol.ps1 does that.
#>
param(
    [Parameter(Mandatory = $true)] [string] $Source,
    [Parameter(Mandatory = $true)] [string] $Work,
    [Parameter(Mandatory = $true)] [string] $Name,
    [Parameter(Mandatory = $true)] [string] $RulesFile
)

$ErrorActionPreference = 'Stop'
Import-Module ConfigCI

New-Item -ItemType Directory -Force -Path $Work | Out-Null
$templateCopy = Join-Path $Work 'template.xml'
Copy-Item -LiteralPath $Source -Destination $templateCopy -Force

# Rule options the cmdlets cannot express: Smart App Control's lockdown switch, and audit mode.
[xml] $document = Get-Content -LiteralPath $templateCopy -Raw
$namespaces = New-Object System.Xml.XmlNamespaceManager($document.NameTable)
$namespaces.AddNamespace('si', 'urn:schemas-microsoft-com:sipolicy')
foreach ($option in @('Enabled:Conditional Windows Lockdown Policy', 'Enabled:Audit Mode')) {
    foreach ($node in @($document.SelectNodes("//si:Rules/si:Rule[si:Option='$option']", $namespaces))) {
        [void] $node.ParentNode.RemoveChild($node)
        Write-Host "Removed rule option: $option"
    }
}
$document.Save($templateCopy)

$rules = @()
foreach ($path in @(Get-Content -LiteralPath $RulesFile)) {
    if ($path) { $rules += New-CIPolicyRule -FilePathRule $path }
}

$policy = Join-Path $Work "$Name.xml"
Merge-CIPolicy -PolicyPaths $templateCopy -Rules $rules -OutputFilePath $policy | Out-Null
# 0 UMCI, 6 unsigned policy, 11 script enforcement off (pwsh steps keep FullLanguage),
# 14 ISG reputation, 16 update without reboot, 18 FilePath rules on user-writable runner paths.
foreach ($option in @(0, 6, 11, 14, 16, 18)) { Set-RuleOption -FilePath $policy -Option $option }
try { Set-RuleOption -FilePath $policy -Option 3 -Delete } catch { Write-Host "Audit mode already absent" }
Set-CIPolicyIdInfo -FilePath $policy -PolicyName $Name -ResetPolicyID | Out-Null

[xml] $final = Get-Content -LiteralPath $policy -Raw
$id = [string] $final.SiPolicy.PolicyID
if (-not $id) { throw 'The merged policy has no PolicyID' }
$options = @($final.SiPolicy.Rules.Rule | ForEach-Object { $_.Option })
Write-Host ("Policy options:`n  " + ($options -join "`n  "))
if ($options -contains 'Enabled:Audit Mode') { throw 'The policy is still in audit mode' }
ConvertFrom-CIPolicy -XmlFilePath $policy -BinaryFilePath (Join-Path $Work "$id.cip") | Out-Null
Write-Output $id
