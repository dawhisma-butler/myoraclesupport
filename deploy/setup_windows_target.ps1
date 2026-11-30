<#
.SYNOPSIS
    Prepare a Windows server to receive patch files from opatchbot (`opatchbot distribute`).

.DESCRIPTION
    Run once per Windows server, in PowerShell as administrator. Safe to run again: each step checks
    what is already there and only changes what is missing.

      1. Installs and starts Windows' OpenSSH Server (sshd), set to start automatically.
      2. Allows TCP 22 only from the staging server (firewall rule OpenSSH-Server-In-TCP).
      3. Creates an unprivileged local account (default: opatchbot), not in Administrators.
      4. Creates the patch folder (default: E:\patch) and gives that account Modify on it.
      5. Creates the account's profile and installs the staging server's public key in
         <profile>\.ssh\authorized_keys, limited with from="<staging IP>".
      6. Checks that the SSH default shell is cmd.exe (opatchbot sends cmd.exe commands).

    Afterwards, on the staging server as oracle (records the host key on first connection):
      ssh -i ~/.ssh/opatchbot_ed25519 -o StrictHostKeyChecking=accept-new opatchbot@<this server> "hostname && whoami"

    If scripts are blocked: powershell -ExecutionPolicy Bypass -File .\setup_windows_target.ps1 -StagingIP ... -PublicKey '...'
    (a copied file may also need: Unblock-File .\setup_windows_target.ps1)

.PARAMETER StagingIP
    IP address of the staging server (pscs-dev-db1). On it: hostname -I

.PARAMETER PublicKey
    The whole line from ~/.ssh/opatchbot_ed25519.pub on the staging server (starts with ssh-ed25519).

.EXAMPLE
    .\setup_windows_target.ps1 -StagingIP 10.131.40.12 -PublicKey 'ssh-ed25519 AAAAC3... opatchbot key from pscs-dev-db1'
#>
#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$StagingIP,
    [Parameter(Mandatory = $true)][string]$PublicKey,
    [string]$UserName = 'opatchbot',
    [string]$PatchDir = 'E:\patch',
    [System.Security.SecureString]$Password
)

$ErrorActionPreference = 'Stop'
function Step($text) { Write-Host "`n== $text" -ForegroundColor Cyan }
function Ok($text)   { Write-Host "   ok: $text" -ForegroundColor Green }
function Warn($text) { Write-Host "   WARNING: $text" -ForegroundColor Yellow }

# -- check the inputs before changing anything ---------------------------------------------------------------
$PublicKey = $PublicKey.Trim()
if ($PublicKey -notmatch '^ssh-(ed25519|rsa) [A-Za-z0-9+/=]+( .*)?$') {
    throw "PublicKey must be the single line from opatchbot_ed25519.pub, starting with ssh-ed25519 (got: $($PublicKey.Substring(0, [Math]::Min(40, $PublicKey.Length)))...)"
}
$ip = $null
if (-not [System.Net.IPAddress]::TryParse($StagingIP, [ref]$ip)) { throw "StagingIP '$StagingIP' is not an IP address" }
$drive = Split-Path -Qualifier $PatchDir
if (-not (Test-Path "$drive\")) { throw "Drive $drive does not exist on this server; pass -PatchDir with the right drive" }

function Get-AccountPassword {
    if (-not $script:Password) {
        $script:Password = Read-Host -AsSecureString "Password for $UserName (new, or the existing one)"
    }
    return $script:Password
}

# -- 1. OpenSSH Server -----------------------------------------------------------------------------------------
Step "OpenSSH Server"
$cap = Get-WindowsCapability -Online -Name 'OpenSSH.Server*' | Select-Object -First 1
if (-not (Get-Service sshd -ErrorAction SilentlyContinue) -and $cap.State -ne 'Installed') {  # MSI installs have no capability
    Write-Host "   installing $($cap.Name) from Windows Update (a minute or two)..."
    try {
        Add-WindowsCapability -Online -Name $cap.Name | Out-Null
    } catch {
        throw ("Add-WindowsCapability failed: $($_.Exception.Message)`n" +
               "If this server cannot reach Windows Update (WSUS without Features on Demand), install Microsoft's " +
               "OpenSSH-Win64 MSI from github.com/PowerShell/Win32-OpenSSH/releases, then run this script again.")
    }
}
if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) { throw "OpenSSH is installed but the sshd service is missing" }
Set-Service -Name sshd -StartupType Automatic
if ((Get-Service sshd).Status -ne 'Running') { Start-Service sshd }
Ok "sshd running, starts automatically"

# -- 2. Firewall: port 22 from the staging server only ---------------------------------------------------------
Step "Firewall"
$rule = Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue
if ($rule) {
    Set-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -RemoteAddress $StagingIP -Enabled True -Action Allow
} else {
    New-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -DisplayName "OpenSSH Server (sshd) from $StagingIP" `
        -Direction Inbound -Protocol TCP -LocalPort 22 -RemoteAddress $StagingIP -Action Allow | Out-Null
}
$profiles = Get-NetFirewallProfile | Where-Object Enabled -eq 'True' | Select-Object -ExpandProperty Name
Ok ("TCP 22 allowed from $StagingIP only" + $(if ($profiles) { " (firewall on for: $($profiles -join ', '))" } else { " (Windows Firewall is off on every profile)" }))

# -- 3. Unprivileged account -----------------------------------------------------------------------------------
Step "Account $UserName"
$user = Get-LocalUser -Name $UserName -ErrorAction SilentlyContinue
if (-not $user) {
    $user = New-LocalUser -Name $UserName -Password (Get-AccountPassword) -PasswordNeverExpires `
        -Description "opatchbot patch copies from $StagingIP"
    Ok "created (not in Administrators)"
} else {
    if (-not $user.Enabled) { Enable-LocalUser -Name $UserName; Ok "existing account enabled" } else { Ok "already exists" }
}
try {
    $admins = Get-LocalGroupMember -Group Administrators | Where-Object { $_.SID.Value -eq $user.SID.Value }
} catch {  # Get-LocalGroupMember fails on groups that contain orphaned SIDs; fall back to net.exe
    $admins = (& net.exe localgroup Administrators) -match "(^|\\)$([regex]::Escape($UserName))$"
}
if ($admins) {
    Warn "$UserName is in Administrators. Its key would then be read from C:\ProgramData\ssh\administrators_authorized_keys, not the profile; remove it from Administrators for this setup."
}

# -- 4. Patch folder -------------------------------------------------------------------------------------------
Step "Patch folder $PatchDir"
New-Item -ItemType Directory -Force -Path $PatchDir | Out-Null
& icacls.exe $PatchDir /grant "${UserName}:(OI)(CI)M" | Out-Null
if ($LASTEXITCODE -ne 0) { throw "icacls could not grant $UserName Modify on $PatchDir" }
Ok "$UserName can create and replace files in $PatchDir"

# -- 5. Profile and authorized_keys ----------------------------------------------------------------------------
Step "SSH key"
$sid = $user.SID.Value
$prof = Get-CimInstance Win32_UserProfile | Where-Object SID -eq $sid
if (-not $prof) {
    # A profile is created at the account's first logon; do that logon here so the key can go in place now.
    Write-Host "   creating the profile for $UserName (one local logon)..."
    $cred = New-Object System.Management.Automation.PSCredential("$env:COMPUTERNAME\$UserName", (Get-AccountPassword))
    try {
        Start-Process -FilePath cmd.exe -ArgumentList '/c', 'exit' -Credential $cred -LoadUserProfile `
            -WorkingDirectory $env:SystemRoot -WindowStyle Hidden -Wait
    } catch {
        $msg = $_.Exception.Message
        $next = ("From the staging server, as oracle, run once with $UserName's password:`n" +
                 "    ssh $UserName@$($env:COMPUTERNAME.ToLower()) ""mkdir .ssh""`n" +
                 "then run this script again (steps 1-4 are already done; it will install the key).")
        if ($msg -match 'not been granted the requested logon type') {
            # normal on production servers: policy allows network (ssh) logons but not local ones
            throw ("Group policy does not allow $UserName to log on locally here, so its profile cannot be created " +
                   "from this session. That is normal and the password is fine.`n" + $next)
        }
        throw ("Could not log on as $UserName to create its profile: $msg`n" +
               "Possible causes: wrong password, or the Secondary Logon service (seclogon) is disabled.`n" + $next)
    }
    $prof = Get-CimInstance Win32_UserProfile | Where-Object SID -eq $sid
    if (-not $prof) { throw "The logon succeeded but no profile appeared for $UserName" }
}
$sshDir = Join-Path $prof.LocalPath '.ssh'
$keys = Join-Path $sshDir 'authorized_keys'
New-Item -ItemType Directory -Force -Path $sshDir | Out-Null
$line = "from=""$StagingIP"" $PublicKey"
$existing = if (Test-Path $keys) { @(Get-Content $keys) } else { @() }
$body = $PublicKey.Split(' ')[1]
$kept = @($existing | Where-Object { $_ -and ($_ -notmatch [regex]::Escape($body)) })  # replace an older copy of this key
Set-Content -Path $keys -Value (@($kept) + $line) -Encoding Ascii                    # ASCII: sshd cannot read UTF-16
# sshd ignores authorized_keys unless only the user, SYSTEM and Administrators can access it
& icacls.exe $keys /inheritance:r /grant "${UserName}:F" /grant "SYSTEM:F" /grant "Administrators:F" | Out-Null
if ($LASTEXITCODE -ne 0) { throw "icacls could not set permissions on $keys" }
& icacls.exe $keys /setowner $UserName | Out-Null
if ($LASTEXITCODE -ne 0) { throw "icacls could not make $UserName the owner of $keys" }
Ok "key installed in $keys (only from $StagingIP)"

# -- 6. Default shell ------------------------------------------------------------------------------------------
Step "Default SSH shell"
$shell = (Get-ItemProperty -Path 'HKLM:\SOFTWARE\OpenSSH' -Name DefaultShell -ErrorAction SilentlyContinue).DefaultShell
if ($shell -and ($shell -notmatch 'cmd\.exe$')) {
    Warn "DefaultShell is $shell. opatchbot sends cmd.exe commands; remove that registry value or set it to C:\Windows\System32\cmd.exe."
} else {
    Ok "cmd.exe"
}

Write-Host "`nDone. Test from the staging server, as oracle (the first connection records this server's host key):" -ForegroundColor Cyan
Write-Host "  ssh -i ~/.ssh/opatchbot_ed25519 -o StrictHostKeyChecking=accept-new $UserName@$env:COMPUTERNAME ""hostname && whoami"""
Write-Host "  opatchbot distribute <cycle> --host $($env:COMPUTERNAME.ToLower()) --dry-run"
