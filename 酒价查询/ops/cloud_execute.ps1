param(
    [Parameter(Mandatory=$true)][string]$PythonPath
)
$ErrorActionPreference = 'Stop'
$temporaryKey = Join-Path ([System.IO.Path]::GetTempPath()) ('wine-release-' + [guid]::NewGuid().ToString() + '.pem')
try {
    Copy-Item -LiteralPath 'C:\Users\LENOVO\Downloads\12231.pem' -Destination $temporaryKey
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    $acl = New-Object System.Security.AccessControl.FileSecurity
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner([System.Security.Principal.NTAccount]::new($identity))
    $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($identity, 'FullControl', 'Allow'))
    Set-Acl -LiteralPath $temporaryKey -AclObject $acl
    Get-Content -Raw -LiteralPath $PythonPath | & ssh -i $temporaryKey -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15 ubuntu@62.234.20.43 'python3 -'
    if ($LASTEXITCODE -ne 0) { throw "Remote operation failed: $LASTEXITCODE" }
} finally {
    if (Test-Path -LiteralPath $temporaryKey) { Remove-Item -LiteralPath $temporaryKey -Force }
}
