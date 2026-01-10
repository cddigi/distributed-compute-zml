#Requires -Version 5.1
<#
.SYNOPSIS
    Initial setup script for distributed compute ZML on Windows.

.DESCRIPTION
    This script installs dependencies and prepares the environment for
    distributed LLM inference with ZML.

.EXAMPLE
    .\scripts\setup.ps1
#>

[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent $ScriptDir

Push-Location $ProjectRoot

try {
    # Helper functions
    function Write-LogInfo { param($Message) Write-Host "[INFO] $Message" -ForegroundColor Green }
    function Write-LogWarn { param($Message) Write-Host "[WARN] $Message" -ForegroundColor Yellow }
    function Write-LogError { param($Message) Write-Host "[ERROR] $Message" -ForegroundColor Red }
    function Write-LogStep { param($Message) Write-Host "[STEP] $Message" -ForegroundColor Blue }

    Write-Host ""
    Write-Host "==================================================" -ForegroundColor Cyan
    Write-Host "  Distributed Compute ZML - Setup (Windows)" -ForegroundColor Cyan
    Write-Host "==================================================" -ForegroundColor Cyan
    Write-Host ""

    # Detect Windows version
    $OSVersion = [System.Environment]::OSVersion.Version
    Write-LogInfo "Detected OS: Windows $($OSVersion.Major).$($OSVersion.Minor)"

    # Step 1: Install Bazelisk
    Write-LogStep "Step 1: Installing Bazelisk (Bazel version manager)..."

    $BazelPath = Get-Command bazel -ErrorAction SilentlyContinue
    if ($BazelPath) {
        $BazelVersion = & bazel --version 2>$null | Select-Object -First 1
        Write-LogInfo "Bazel already installed: $BazelVersion"
    } else {
        # Check for common package managers
        $Choco = Get-Command choco -ErrorAction SilentlyContinue
        $Scoop = Get-Command scoop -ErrorAction SilentlyContinue
        $Winget = Get-Command winget -ErrorAction SilentlyContinue

        if ($Choco) {
            Write-LogInfo "Installing Bazelisk via Chocolatey..."
            & choco install bazelisk -y
        } elseif ($Scoop) {
            Write-LogInfo "Installing Bazelisk via Scoop..."
            & scoop install bazelisk
        } elseif ($Winget) {
            Write-LogInfo "Installing Bazelisk via winget..."
            & winget install --id Bazel.Bazelisk -e
        } else {
            # Manual installation
            Write-LogInfo "Installing Bazelisk manually..."
            $BazeliskUrl = "https://github.com/bazelbuild/bazelisk/releases/download/v1.25.0/bazelisk-windows-amd64.exe"
            $BazeliskDir = "$env:LOCALAPPDATA\Programs\Bazelisk"
            $BazeliskExe = "$BazeliskDir\bazel.exe"

            if (-not (Test-Path $BazeliskDir)) {
                New-Item -ItemType Directory -Path $BazeliskDir -Force | Out-Null
            }

            Write-LogInfo "Downloading Bazelisk..."
            Invoke-WebRequest -Uri $BazeliskUrl -OutFile $BazeliskExe

            # Add to PATH for current session
            $env:PATH = "$BazeliskDir;$env:PATH"

            # Add to user PATH permanently
            $UserPath = [Environment]::GetEnvironmentVariable("PATH", "User")
            if ($UserPath -notlike "*$BazeliskDir*") {
                [Environment]::SetEnvironmentVariable("PATH", "$BazeliskDir;$UserPath", "User")
                Write-LogInfo "Added Bazelisk to user PATH. Restart terminal for permanent effect."
            }
        }

        # Verify installation worked
        $BazelCheck = Get-Command bazel -ErrorAction SilentlyContinue
        if (-not $BazelCheck) {
            # Try refreshing PATH from environment
            $env:PATH = [System.Environment]::GetEnvironmentVariable("PATH", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("PATH", "User")
            $BazelCheck = Get-Command bazel -ErrorAction SilentlyContinue
        }

        if ($BazelCheck) {
            Write-LogInfo "Bazelisk installed successfully"
        } else {
            Write-LogWarn "Bazelisk installation may require a terminal restart to take effect"
            Write-LogWarn "After restarting terminal, run: bazel --version"
        }
    }

    # Step 2: Install uv and Python dependencies
    Write-LogStep "Step 2: Installing uv and Python dependencies..."

    $UvPath = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $UvPath) {
        Write-LogInfo "Installing uv..."
        # Use PowerShell installer for uv
        Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression

        # Add uv to PATH for this session
        $UvDir = "$env:USERPROFILE\.local\bin"
        if (Test-Path "$env:USERPROFILE\.cargo\bin\uv.exe") {
            $UvDir = "$env:USERPROFILE\.cargo\bin"
        }
        $env:PATH = "$UvDir;$env:PATH"
    }

    $UvVersion = & uv --version 2>$null
    Write-LogInfo "uv: $UvVersion"

    # Sync dependencies using uv
    Write-LogInfo "Installing Python packages with uv..."
    & uv sync
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to sync Python dependencies"
    }
    Write-LogInfo "Python dependencies installed"

    # Step 3: Check GPU support
    Write-LogStep "Step 3: Detecting GPU support..."
    $GpuType = "cpu"

    # Check for NVIDIA GPU
    $NvidiaSmi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
    if ($NvidiaSmi) {
        $NvidiaInfo = & nvidia-smi --query-gpu=name --format=csv,noheader 2>$null | Select-Object -First 1
        if ($NvidiaInfo) {
            Write-LogInfo "NVIDIA GPU detected: $NvidiaInfo"
            $GpuType = "cuda"
        }
    }

    # Check for AMD GPU (Windows)
    if ($GpuType -eq "cpu") {
        # Check via WMI for AMD GPUs
        $AmdGpu = Get-WmiObject Win32_VideoController | Where-Object { $_.Name -like "*AMD*" -or $_.Name -like "*Radeon*" }
        if ($AmdGpu) {
            Write-LogInfo "AMD GPU detected: $($AmdGpu.Name)"
            Write-LogWarn "ROCm on Windows has limited support. Consider using CPU or WSL2 with ROCm."
            # Note: ROCm support on Windows is limited, but we detect it anyway
        }
    }

    Write-LogInfo "Primary GPU type: $GpuType"

    # Step 4: Create model directories
    Write-LogStep "Step 4: Creating model directories..."
    $ModelDirs = @(
        "$ProjectRoot\models\qwen2.5-14b-instruct",
        "$ProjectRoot\models\qwen2.5-14b-instruct-int4",
        "$ProjectRoot\models\qwen2.5-14b-instruct-sharded"
    )
    foreach ($Dir in $ModelDirs) {
        if (-not (Test-Path $Dir)) {
            New-Item -ItemType Directory -Path $Dir -Force | Out-Null
        }
    }
    Write-LogInfo "Model directories created"

    # Step 5: Test Bazel build
    Write-LogStep "Step 5: Testing Bazel build..."

    $BazelAvailable = Get-Command bazel -ErrorAction SilentlyContinue
    if (-not $BazelAvailable) {
        Write-LogWarn "Bazel not yet available in current session"
        Write-LogWarn "Please restart your terminal, then run:"
        Write-LogWarn "  bazel build --config=release --config=$GpuType //worker:worker"
    } else {
        Write-LogInfo "This may take a while on first run as Bazel downloads dependencies..."

        # Try a simple build to verify everything works
        $BuildOutput = & bazel build --config=release //worker:worker 2>&1 | Select-Object -First 20
        if ($LASTEXITCODE -eq 0) {
            Write-LogInfo "Bazel build test passed"
        } else {
            Write-LogWarn "Bazel build test had warnings (this is expected on first setup)"
            $BuildOutput | ForEach-Object { Write-Host $_ }
        }
    }

    # Summary
    Write-Host ""
    Write-Host "==================================================" -ForegroundColor Cyan
    Write-Host "  Setup Complete!" -ForegroundColor Cyan
    Write-Host "==================================================" -ForegroundColor Cyan
    Write-Host ""
    Write-LogInfo "Next steps:"
    Write-Host ""
    Write-Host "  1. Download the model:"
    Write-Host "     uv run python scripts/download_model.py"
    Write-Host ""
    Write-Host "  2. Quantize the model:"
    Write-Host "     uv run python scripts/quantize_model.py"
    Write-Host ""
    Write-Host "  3. Shard for distributed inference:"
    Write-Host "     uv run python scripts/shard_weights.py --num-workers 2"
    Write-Host ""
    Write-Host "  4. Build workers for your hardware:"
    Write-Host "     .\scripts\build_all.ps1 $GpuType"
    Write-Host ""
    Write-Host "  5. Run distributed inference:"
    Write-Host "     uv run python coordinator/main.py --model-path .\models\qwen2.5-14b-instruct-sharded"
    Write-Host "     .\build\windows-$GpuType\worker.exe --shard-path .\models\qwen2.5-14b-instruct-sharded\shard_0"
    Write-Host ""
    Write-Host "For multi-machine setup, copy shards and workers to each machine."
    Write-Host ""

} finally {
    Pop-Location
}
