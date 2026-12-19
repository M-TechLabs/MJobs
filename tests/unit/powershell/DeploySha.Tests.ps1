$scriptPath = Join-Path $PSScriptRoot '..\..\..\infra\deploy\windows\deploy_sha.ps1'

. (Resolve-Path $scriptPath).Path -Sha ('a' * 40) -Project 'mjobs-test' -Port 18801 `
    -ReleaseRoot (Join-Path $env:TEMP 'deploysha-test-releases') -BaseDir (Join-Path $env:TEMP 'deploysha-test-base') `
    -ArchiveRoot (Join-Path $env:TEMP 'deploysha-test-archives') -EnvSource (Join-Path $env:TEMP 'source.env')

Describe 'deploy_sha parsing and guarded command decisions' {
    It 'parses icacls account lines instead of counting filename and success lines' {
        $lines = @(
            'C:\Users\Dylan\AppData\Local\MJobsMicro\releases\a.env',
            'MULATTOTECHBOX\Dylan:(F)',
            'Successfully processed 1 files; Failed processing 0 files'
        )
        Parse-IcaclsAcl -Lines $lines | Should Be $true
    }

    It 'does not treat Users in the path header as a Users permission' {
        $lines = @(
            'C:\Users\Dylan\releases\secret.env',
            'MULATTOTECHBOX\Dylan:(F)',
            'Successfully processed 1 files; Failed processing 0 files'
        )
        Parse-IcaclsAcl -Lines $lines | Should Be $true
        Parse-IcaclsAcl -Lines ($lines + 'BUILTIN\Users:(R)') | Should Be $false
    }

    It 'handles psql tuple output and ignores row-count tags without accepting command tags' {
        $rows = Parse-PsqlRows -Lines @('20261219mh01','(1 row)') -Columns 1
        $rows.Count | Should Be 1
        $rows[0][0] | Should Be '20261219mh01'
        $commandTagRejected = $false
        try { Parse-PsqlRows -Lines @('UPDATE 1') -Columns 1 | Out-Null } catch { $commandTagRejected = $true }
        $shapeRejected = $false
        try { Parse-PsqlRows -Lines @('one|two') -Columns 1 | Out-Null } catch { $shapeRejected = $true }
        $commandTagRejected | Should Be $true
        $shapeRejected | Should Be $true
    }

    It 'requires both exact-SHA candidate checks to succeed and rejects stale or pending runs' {
        Mock Invoke-Native {
            return @(
                "10`tCI / required`tbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb`tcompleted`tsuccess`tgithub-actions",
                "11`tDeployment / candidate`tbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb`tcompleted`tsuccess`tgithub-actions",
                "12`tCI / required`tbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb`tcompleted`tfailure`tgithub-actions",
                "20`tCI / required`tcccccccccccccccccccccccccccccccccccccccc`tcompleted`tsuccess`tgithub-actions"
            )
        }
        $rejected = $false
        try { Get-CheckStatus 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb' | Out-Null } catch { $rejected = $true }
        $rejected | Should Be $true
    }

    It 'accepts both green check-runs on the requested SHA' {
        Mock Invoke-Native {
            return @(
                "10`tCI / required`tbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb`tcompleted`tsuccess`tgithub-actions",
                "11`tDeployment / candidate`tbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb`tcompleted`tsuccess`tgithub-actions"
            )
        }
        (Get-CheckStatus 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb').deployment_candidate | Should Be 'success'
    }

    It 'requires protected env image, deployment, port, mode, mock and notification settings to match' {
        $sha = 'd' * 40
        $vars = @{
            MJOBS_DEPLOY_SHA=$sha; MJOBS_IMAGE="mjobs-micro:sha-$sha"; MJOBS_PORT='18801'
            MJOBS_OPERATION_MODE='PERSONAL'; MJOBS_COMPOSE_MOCK='0'
            MJOBS_NOTIFICATIONS_ENABLED='0'; MJOBS_PUBLIC_HOST='mjobs.example.com'
        }
        (Assert-TargetEnvironment $vars $sha 18801) | Should Be 'mjobs.example.com'
        $vars.MJOBS_IMAGE = 'mjobs-micro:latest'
        $rejected = $false
        try { Assert-TargetEnvironment $vars $sha 18801 | Out-Null } catch { $rejected = $true }
        $rejected | Should Be $true
    }

    It 'accepts only a 302 to the Cloudflare Access login path' {
        Test-AccessRedirect 302 'https://team.cloudflareaccess.com/cdn-cgi/access/login/mjobs.example.com?kid=x' | Should Be $true
        Test-AccessRedirect 200 'https://team.cloudflareaccess.com/cdn-cgi/access/login/mjobs.example.com' | Should Be $false
        Test-AccessRedirect 302 'https://example.org/login' | Should Be $false
        Test-AccessRedirect 302 'https://evil.example/cdn-cgi/access/login/mjobs.example.com' | Should Be $false
        Test-AccessRedirect 302 'https://team.cloudflareaccess.com:8443/cdn-cgi/access/login/mjobs.example.com' | Should Be $false
        Test-AccessRedirect 302 'https://team.cloudflareaccess.com/cdn-cgi/access/login/mjobs.example.com/extra' | Should Be $false
    }

    It 'creates an absent migrate container stopped with no dependencies' {
        Mock Invoke-Compose { return @('mjobs-test-migrate-1') }
        $created = Ensure-MigrateContainer 'C:\release' 'mjobs-test' 'C:\release\.env' @('compose.yml','compose.micro.yml') @('api','postgres')
        $created | Should Be $true
        Assert-MockCalled Invoke-Compose -Times 1 -ParameterFilter {
            $Arguments -contains 'up' -and $Arguments -contains '--no-start' -and
            $Arguments -contains '--no-deps' -and $Arguments[-1] -eq 'migrate'
        }
    }

    It 'leaves an existing migrate container untouched' {
        Mock Invoke-Compose { throw 'Existing container path must not issue compose up' }
        $created = Ensure-MigrateContainer 'C:\release' 'mjobs-test' 'C:\release\.env' @('compose.yml','compose.micro.yml') @('api','migrate')
        $created | Should Be $false
    }
}
