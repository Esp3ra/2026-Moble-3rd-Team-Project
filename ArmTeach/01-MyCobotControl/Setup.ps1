$ErrorActionPreference = 'Stop'
$projectRoot = $PSScriptRoot
$pythonExe = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonExe)) {
    & py -3 -m venv (Join-Path $projectRoot '.venv')
    if ($LASTEXITCODE -ne 0) { throw 'Python environment creation failed' }
}
& $pythonExe -m pip install -r (Join-Path $projectRoot 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Python dependencies could not be installed' }
& dotnet publish (Join-Path $projectRoot 'src\MyCobotControl.csproj') -c Release -o (Join-Path $projectRoot 'app') --nologo
if ($LASTEXITCODE -ne 0) { throw 'Application build failed' }
Write-Host (Join-Path $projectRoot 'app\MyCobotControl.exe')
