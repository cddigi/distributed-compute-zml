#Requires -Version 5.1
<#
.SYNOPSIS
    Build workers for all supported architectures on Windows.

.DESCRIPTION
    Builds the ZML worker binary for specified GPU architectures using Bazel.

.PARAMETER Architectures
    List of architectures to build. Valid values: cuda, cpu
    If not specified, builds for cuda and cpu.

.EXAMPLE
    .\scripts\build_all.ps1
    .\scripts\build_all.ps1 cuda
    .\scripts\build_all.ps1 cuda cpu
#>

[CmdletBinding()]
param(
    [Parameter(Position = 0, ValueFromRemainingArguments = $true)]
    [ValidateSet("cuda", "cpu")]
    [string[]]$Architectures
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ScriptDir

Push-Location $ProjectRoot

try {
    # Helper functions
    function Write-LogInfo { param($Message) Write-Host "[INFO] $Message" -ForegroundColor Green }
    function Write-LogWarn { param($Message) Write-Host "[WARN] $Message" -ForegroundColor Yellow }
    function Write-LogError { param($Message) Write-Host "[ERROR] $Message" -ForegroundColor Red }

    # Ensure Python is available for LLVM/XLA configure (required by Bazel repository rules)
    # First add venv Scripts directory to PATH (contains python3.exe)
    $VenvScripts = Join-Path $ProjectRoot ".venv\Scripts"
    if (Test-Path $VenvScripts) {
        $env:PATH = "$VenvScripts;$env:PATH"
        Write-LogInfo "Added venv Scripts to PATH: $VenvScripts"
    }

    # Also check if uv has a managed Python we can use
    $UvPythonPath = $null
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        # Get the Python path from uv
        $UvPythonInfo = & uv python find 2>$null
        if ($UvPythonInfo -and (Test-Path $UvPythonInfo)) {
            $UvPythonPath = Split-Path $UvPythonInfo
            $env:PATH = "$UvPythonPath;$env:PATH"
            Write-LogInfo "Added uv Python to PATH: $UvPythonPath"
        }
    }

    # Now check for Python
    $PythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $PythonCmd) {
        Write-LogError "Python not found in PATH. Please install Python and add to PATH."
        Write-Host "  You can install Python via: winget install Python.Python.3.11"
        Write-Host "  Or use uv: uv python install 3.11"
        exit 1
    }

    $PythonDir = Split-Path $PythonCmd.Source
    Write-LogInfo "Using Python from: $PythonDir"

    # Ensure python3.exe exists (required by LLVM/XLA configure)
    $Python3Path = Join-Path $PythonDir "python3.exe"
    if (-not (Test-Path $Python3Path)) {
        try {
            Copy-Item $PythonCmd.Source $Python3Path
            Write-LogInfo "Created python3.exe at: $Python3Path"
        } catch {
            Write-LogWarn "Could not create python3.exe: $($_.Exception.Message)"
            Write-LogWarn "You may need to run as Administrator or manually copy python.exe to python3.exe"
        }
    }

    # Check for Visual C++ Build Tools (required by Bazel for C++ compilation)
    $VsWherePath = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    if (Test-Path $VsWherePath) {
        $VsInstallPath = & $VsWherePath -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath 2>$null
        if ($VsInstallPath) {
            $VcPath = Join-Path $VsInstallPath "VC"
            if (Test-Path $VcPath) {
                $env:BAZEL_VC = $VcPath
                Write-LogInfo "Visual C++ found: $VcPath"
            }
        }
    }

    if (-not $env:BAZEL_VC) {
        # Try common paths
        $CommonVcPaths = @(
            "$env:ProgramFiles\Microsoft Visual Studio\2022\Community\VC",
            "$env:ProgramFiles\Microsoft Visual Studio\2022\Professional\VC",
            "$env:ProgramFiles\Microsoft Visual Studio\2022\Enterprise\VC",
            "$env:ProgramFiles\Microsoft Visual Studio\2022\BuildTools\VC",
            "${env:ProgramFiles(x86)}\Microsoft Visual Studio\2019\Community\VC",
            "${env:ProgramFiles(x86)}\Microsoft Visual Studio\2019\Professional\VC",
            "${env:ProgramFiles(x86)}\Microsoft Visual Studio\2019\Enterprise\VC",
            "${env:ProgramFiles(x86)}\Microsoft Visual Studio\2019\BuildTools\VC"
        )
        foreach ($VcPath in $CommonVcPaths) {
            if (Test-Path $VcPath) {
                $env:BAZEL_VC = $VcPath
                Write-LogInfo "Visual C++ found: $VcPath"
                break
            }
        }
    }

    if (-not $env:BAZEL_VC) {
        Write-LogError "Visual C++ Build Tools not found."
        Write-Host ""
        Write-Host "  Please install Visual Studio Build Tools with C++ support:"
        Write-Host "    1. Download from: https://visualstudio.microsoft.com/visual-cpp-build-tools/"
        Write-Host "    2. Run the installer and select 'Desktop development with C++'"
        Write-Host "    3. Restart your terminal after installation"
        Write-Host ""
        Write-Host "  Alternatively, install via winget:"
        Write-Host "    winget install Microsoft.VisualStudio.2022.BuildTools --override `"--add Microsoft.VisualStudio.Workload.VCTools --includeRecommended`""
        Write-Host ""
        exit 1
    }

    # Default architectures for Windows (ROCm and Metal not supported)
    if (-not $Architectures -or $Architectures.Count -eq 0) {
        $Architectures = @("cuda", "cpu")
    }

    # Build output directory
    $BuildOutput = Join-Path $ProjectRoot "build"
    if (-not (Test-Path $BuildOutput)) {
        New-Item -ItemType Directory -Path $BuildOutput -Force | Out-Null
    }

    # Check for bazel
    $BazelPath = Get-Command bazel -ErrorAction SilentlyContinue
    if (-not $BazelPath) {
        Write-LogError "bazel not found. Please run setup.ps1 first or install Bazelisk:"
        Write-Host "  winget install Bazel.Bazelisk"
        Write-Host "  choco install bazelisk"
        Write-Host "  scoop install bazelisk"
        exit 1
    }

    Write-LogInfo "Building workers for architectures: $($Architectures -join ', ')"

    $SuccessfulBuilds = @()
    $FailedBuilds = @()

    # Build each architecture
    foreach ($Arch in $Architectures) {
        Write-LogInfo "Building for $Arch..."

        switch ($Arch) {
            "cuda" {
                $BuildFlags = "--config=release --config=cuda --verbose_failures"
                $PlatformDir = "windows-cuda"
            }
            "cpu" {
                $BuildFlags = "--config=release --config=cpu"
                $PlatformDir = "windows-cpu"
            }
            default {
                Write-LogWarn "Unknown architecture: $Arch, skipping"
                continue
            }
        }

        # Create output directory
        $OutputDir = Join-Path $BuildOutput $PlatformDir
        if (-not (Test-Path $OutputDir)) {
            New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
        }

        $BuildLogPath = Join-Path $OutputDir "build.log"

        # Build worker
        Write-LogInfo "Running: bazel build $BuildFlags //worker:worker"
        $BuildProcess = Start-Process -FilePath "bazel" -ArgumentList "build $BuildFlags //worker:worker" `
            -NoNewWindow -PassThru -Wait -RedirectStandardOutput $BuildLogPath -RedirectStandardError "$BuildLogPath.err"

        if ($BuildProcess.ExitCode -eq 0) {
            Write-LogInfo "Built $Arch worker successfully"

            # Find and copy binary
            $BinaryQuery = & bazel cquery $BuildFlags.Split(' ') --output=files //worker:worker 2>$null | Select-Object -First 1
            if ($BinaryQuery -and (Test-Path $BinaryQuery)) {
                $DestPath = Join-Path $OutputDir "worker.exe"
                Copy-Item -Path $BinaryQuery -Destination $DestPath -Force
                Write-LogInfo "Binary copied to $DestPath"
                $SuccessfulBuilds += $Arch
            } else {
                # Try common Bazel output locations
                $CommonPaths = @(
                    "bazel-bin\worker\worker.exe",
                    "bazel-bin\worker\worker"
                )
                foreach ($Path in $CommonPaths) {
                    $FullPath = Join-Path $ProjectRoot $Path
                    if (Test-Path $FullPath) {
                        $DestPath = Join-Path $OutputDir "worker.exe"
                        Copy-Item -Path $FullPath -Destination $DestPath -Force
                        Write-LogInfo "Binary copied to $DestPath"
                        $SuccessfulBuilds += $Arch
                        break
                    }
                }
            }
        } else {
            Write-LogError "Failed to build $Arch worker"
            Write-Host "Build log: $BuildLogPath"
            if (Test-Path "$BuildLogPath.err") {
                Get-Content "$BuildLogPath.err" | Select-Object -First 20 | ForEach-Object { Write-Host $_ }
            }
            $FailedBuilds += $Arch
        }
    }

    # Summary
    Write-Host ""
    Write-LogInfo "Build complete."

    if ($SuccessfulBuilds.Count -gt 0) {
        Write-LogInfo "Successful builds: $($SuccessfulBuilds -join ', ')"
        Write-Host ""
        Write-LogInfo "Build outputs:"
        Get-ChildItem -Path $BuildOutput -Filter "worker.exe" -Recurse | ForEach-Object {
            $Size = "{0:N2} MB" -f ($_.Length / 1MB)
            Write-Host "  $($_.FullName) ($Size)"
        }
    }

    if ($FailedBuilds.Count -gt 0) {
        Write-LogWarn "Failed builds: $($FailedBuilds -join ', ')"
    }

    # Create deployment package
    if ($SuccessfulBuilds.Count -gt 0) {
        Write-Host ""
        Write-LogInfo "Creating deployment package..."

        $PackageName = "distributed-worker-$(Get-Date -Format 'yyyyMMdd')"
        $PackageDir = Join-Path $BuildOutput $PackageName

        if (Test-Path $PackageDir) {
            Remove-Item -Path $PackageDir -Recurse -Force
        }
        New-Item -ItemType Directory -Path $PackageDir -Force | Out-Null

        # Copy binaries
        Get-ChildItem -Path $BuildOutput -Directory | Where-Object { $_.Name -like "windows-*" } | ForEach-Object {
            $WorkerPath = Join-Path $_.FullName "worker.exe"
            if (Test-Path $WorkerPath) {
                $DestName = "worker-$($_.Name).exe"
                Copy-Item -Path $WorkerPath -Destination (Join-Path $PackageDir $DestName)
            }
        }

        # Copy scripts and configs
        Copy-Item -Path (Join-Path $ProjectRoot "scripts") -Destination $PackageDir -Recurse
        Copy-Item -Path (Join-Path $ProjectRoot "coordinator") -Destination $PackageDir -Recurse

        $ImplPlan = Join-Path $ProjectRoot "IMPLEMENTATION_PLAN.md"
        if (Test-Path $ImplPlan) {
            Copy-Item -Path $ImplPlan -Destination $PackageDir
        }

        # Create zip archive
        $ZipPath = "$PackageDir.zip"
        if (Test-Path $ZipPath) {
            Remove-Item -Path $ZipPath -Force
        }
        Compress-Archive -Path $PackageDir -DestinationPath $ZipPath
        Write-LogInfo "Package created: $ZipPath"

        Write-Host ""
        Write-LogInfo "Deployment instructions:"
        Write-Host "  1. Copy the appropriate worker binary to each machine"
        Write-Host "  2. Copy the model shards to each machine"
        Write-Host "  3. Start the coordinator:"
        Write-Host "     uv run python coordinator/main.py --model-path .\models\sharded"
        Write-Host "  4. Start workers on each machine:"
        Write-Host "     .\worker-windows-cuda.exe --shard-path .\models\shard_0 --port 50051"
        Write-Host "     .\worker-windows-cpu.exe --shard-path .\models\shard_1 --port 50052"
    }

} finally {
    Pop-Location
}
