<#
.SYNOPSIS
    Interactive Windows installer & configurator for codex-bridge.
.EXAMPLE
    .\install.ps1
    .\install.ps1 --yes
    .\install.ps1 --target gemini-cli
#>
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$SetupArgs
)

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$setupPy = Join-Path $scriptDir 'scripts\setup.py'

function Resolve-Python {
    foreach ($candidate in @('python', 'python3', 'py')) {
        $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        try {
            if ($candidate -eq 'py') {
                $ver = & $cmd.Source -3 -c "import sys; print(sys.version_info >= (3, 10))" 2>$null
                if ($ver -eq 'True') { return @($cmd.Source, '-3') }
            } else {
                $ver = & $cmd.Source -c "import sys; print(sys.version_info >= (3, 10))" 2>$null
                if ($ver -eq 'True') { return @($cmd.Source) }
            }
        } catch {}
    }
    throw "Python 3.10+ not found on PATH. Please install Python 3.10+ and retry."
}

$py = Resolve-Python
$pyExe = $py[0]
$pyPrefix = if ($py.Length -gt 1) { $py[1..($py.Length - 1)] } else { @() }
& $pyExe @pyPrefix $setupPy @SetupArgs
exit $LASTEXITCODE
