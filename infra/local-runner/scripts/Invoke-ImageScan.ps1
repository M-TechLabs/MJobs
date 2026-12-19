#requires -Version 5.1
<#
.SYNOPSIS
Scans the built local runner image and fails on HIGH or CRITICAL findings.

.DESCRIPTION
Uses Trivy when available, otherwise Grype. Read-only with respect to host
configuration; does not pull new scanner databases unless the scanner itself
does so. Owner: MWorker/agents. Run after every image rebuild and at least
monthly (<=30 days).
#>
param(
    [string]$Image = 'mjobs-ci-runner:local'
)

$ErrorActionPreference = 'Stop'

if (Get-Command trivy -ErrorAction SilentlyContinue) {
    & trivy image --severity HIGH,CRITICAL --exit-code 1 $Image
    if ($LASTEXITCODE -ne 0) {
        throw "Trivy found HIGH/CRITICAL findings or failed (exit $LASTEXITCODE)"
    }
    Write-Output "Trivy scan PASS: no HIGH/CRITICAL findings for $Image"
    exit 0
}

if (Get-Command grype -ErrorAction SilentlyContinue) {
    & grype $Image --fail-on high
    if ($LASTEXITCODE -ne 0) {
        throw "Grype found HIGH/CRITICAL findings or failed (exit $LASTEXITCODE)"
    }
    Write-Output "Grype scan PASS: no HIGH/CRITICAL findings for $Image"
    exit 0
}

throw 'Neither trivy nor grype is installed; record scan as NOT_RUN and install a reviewed scanner.'
