# Check Visual C++ installation and write results to file
$ResultFile = Join-Path $PSScriptRoot "..\vc_status.txt"

$Results = @()
$Results += "=== Visual C++ Check ==="
$Results += "Date: $(Get-Date)"
$Results += ""

# Check vswhere
$VsWherePath = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
if (Test-Path $VsWherePath) {
    $Results += "vswhere found: $VsWherePath"
    $VsInstallPath = & $VsWherePath -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath 2>$null
    if ($VsInstallPath) {
        $Results += "VS with VC++ found: $VsInstallPath"
        $VcPath = Join-Path $VsInstallPath "VC"
        if (Test-Path $VcPath) {
            $Results += "VC path: $VcPath"
            $Results += "STATUS: FOUND"
        } else {
            $Results += "VC path not found at: $VcPath"
        }
    } else {
        $Results += "No VS installation with VC.Tools found"
    }
} else {
    $Results += "vswhere not found"
}

# Check common paths
$Results += ""
$Results += "=== Common Paths Check ==="
$CommonPaths = @(
    "C:\Program Files\Microsoft Visual Studio\2022\Community\VC",
    "C:\Program Files\Microsoft Visual Studio\2022\Professional\VC",
    "C:\Program Files\Microsoft Visual Studio\2022\BuildTools\VC",
    "C:\Program Files (x86)\Microsoft Visual Studio\2019\Community\VC",
    "C:\Program Files (x86)\Microsoft Visual Studio\2019\BuildTools\VC"
)
foreach ($Path in $CommonPaths) {
    if (Test-Path $Path) {
        $Results += "FOUND: $Path"
    }
}

# Check BAZEL_VC env var
$Results += ""
$Results += "=== Environment ==="
$Results += "BAZEL_VC: $env:BAZEL_VC"

$Results | Out-File -FilePath $ResultFile -Encoding utf8
Write-Output "Results written to: $ResultFile"
