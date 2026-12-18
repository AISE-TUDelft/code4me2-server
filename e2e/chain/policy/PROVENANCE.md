# App Control policy template provenance

`appcontrol.ps1 enable` builds its enforced policy from Microsoft's **SignedReputable**
template, vendored here so CI never downloads policy XML at run time.

| Field | Value |
| --- | --- |
| Source repository | https://github.com/MicrosoftDocs/WDAC-Toolkit |
| Path | `WDAC-Policy-Wizard/app/MSIX/Templates/SignedReputable.xml` |
| Commit | `ed938312102c6fd8a210b63836888fb867d00c35` |
| Raw URL | https://raw.githubusercontent.com/MicrosoftDocs/WDAC-Toolkit/ed938312102c6fd8a210b63836888fb867d00c35/WDAC-Policy-Wizard/app/MSIX/Templates/SignedReputable.xml |
| Vendored file | `SignedReputable.xml` (byte-identical, never edited) |
| SHA-256 | recorded in `SignedReputable.xml.sha256` (first token), checked by `appcontrol.ps1` |

## Status

**Not vendored yet.** Fetching it is a download that needs the owner's explicit OK, and
no work package so far had it. The commit and path above come from the research notes
and have not been fetched or checked; confirm both when vendoring.

`policy/.gitattributes` marks `*.xml` (and the pin) `-text`, so a Windows checkout with
`core.autocrlf=true` keeps the bytes the pin was computed on. Add the files only after
that attribute is in place (it is).

To vendor (from the server repository root):

```bash
curl -fsSL -o e2e/chain/policy/SignedReputable.xml \
  https://raw.githubusercontent.com/MicrosoftDocs/WDAC-Toolkit/ed938312102c6fd8a210b63836888fb867d00c35/WDAC-Policy-Wizard/app/MSIX/Templates/SignedReputable.xml
shasum -a 256 e2e/chain/policy/SignedReputable.xml > e2e/chain/policy/SignedReputable.xml.sha256
(cd e2e && python3 -m unittest tests.test_chain_appcontrol -v)   # checks the pin and the attribute
```

Then check the repository's license for redistribution, note it in the table, and replace
this "Status" section with the date it was vendored.

Until then `enable` picks, in order: `-Template`; with `-PreferInbox` the inbox
`SmartAppControl.xml`; the vendored file (pin checked); the inbox
`%WINDIR%\schemas\CodeIntegrity\ExamplePolicies\SmartAppControl.xml` (present on
`windows-2025` too, run 48373003162; CI passes `-PreferInbox`); last, the inbox `AllowMicrosoft.xml`
with ISG on. That last one is STRICTER than SignedReputable (it lacks the AuthRoot and
Azure Code Signing signers), so a blocked PSF-signed launcher under it can be a false
failure; the log says which template was used and lists the inbox example policies.

## What `enable` changes (in a copy, never in the vendored file)

- removes `Enabled:Audit Mode` and, for the inbox Smart App Control template,
  `Enabled:Conditional Windows Lockdown Policy`;
- sets options 0 (UMCI), 6 (unsigned policy), 11 (script enforcement off, so `pwsh`
  steps keep FullLanguage), 14 (Intelligent Security Graph), 16 (no reboot), 17
  (supplemental policies: `pin` adds the pinned-wheels hash rules as one) and 18
  (FilePath rules on user-writable runner paths);
- merges FilePath allow rules for the runner's own directories only (runner install,
  tool cache, Program Files, Windows); it refuses to run if a rule covers the runtime,
  proxy or controls directory;
- resets the policy id and names it `c4m-chain-signed-reputable`.
