$ErrorActionPreference = 'Stop'
python "$PSScriptRoot\infra\dev_all.py" @args
exit $LASTEXITCODE
