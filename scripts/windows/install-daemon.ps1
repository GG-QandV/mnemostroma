# install-daemon.ps1 -- installs Mnemostroma from the terminal (run as Administrator)
#   powershell -ExecutionPolicy Bypass -File .\scripts\windows\install-daemon.ps1 [-Local]
# The steps are those of the main installer; -Local installs this source tree.

param (
    [switch]$Local
)

& "$PSScriptRoot\..\install-windows.ps1" -Local:$Local
exit $LASTEXITCODE
