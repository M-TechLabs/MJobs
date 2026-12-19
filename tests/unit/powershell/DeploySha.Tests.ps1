$scriptPath = Join-Path $PSScriptRoot '..\..\..\infra\deploy\windows\deploy_sha.ps1'

. (Resolve-Path $scriptPath).Path -Sha ('a' * 40) -Project 'mjobs-test' -Port 18801 `
    -ReleaseRoot (Join-Path $env:TEMP 'deploysha-test-releases') -BaseDir (Join-Path $env:TEMP 'deploysha-test-base') `
    -ArchiveRoot (Join-Path $env:TEMP 'deploysha-test-archives') -EnvSource (Join-Path $env:TEMP 'source.env') `
    -PythonExe (Join-Path $env:TEMP 'explicit-python.exe')

Describe 'deploy_sha parsing and guarded command decisions' {
    It 'parses icacls account lines instead of counting filename and success lines' {
        $path = 'C:\Users\Dylan\AppData\Local\Temp\deploysha-acl-review-2b0fc375a0934616bbec6137f6720254\private.env'
        $lines = @(
            "$path MULATTOTECHBOX\Dylan:(F)",
            '',
            'Successfully processed 1 files; Failed processing 0 files'
        )
        Parse-IcaclsAcl -Lines $lines -Path $path | Should Be $true
    }

    It 'does not treat Users in the path header as a Users permission' {
        $path = 'C:\Users\Dylan\AppData\Local\Temp\deploysha-acl-review-2b0fc375a0934616bbec6137f6720254\with-users.env'
        $lines = @(
            "$path BUILTIN\Users:(R)",
            '                                                                                                        MULATTOTECHBOX\Dylan:(F)',
            '',
            'Successfully processed 1 files; Failed processing 0 files'
        )
        Parse-IcaclsAcl -Lines $lines -Path $path | Should Be $false
    }

    It 'accepts real directory ACE output and rejects an inherited file ACE' {
        $directory = 'C:\Users\Dylan\AppData\Local\Temp\deploysha-acl-review-2b0fc375a0934616bbec6137f6720254\private-dir'
        $directoryLines = @(
            "$directory MULATTOTECHBOX\Dylan:(OI)(CI)(F)",
            '',
            'Successfully processed 1 files; Failed processing 0 files'
        )
        Parse-IcaclsAcl -Lines $directoryLines -Path $directory -Directory | Should Be $true
        $inheritedPath = "$directory\inherited.env"
        $inheritedLines = @(
            "$inheritedPath MULATTOTECHBOX\Dylan:(I)(F)",
            '',
            'Successfully processed 1 files; Failed processing 0 files'
        )
        Parse-IcaclsAcl -Lines $inheritedLines -Path $inheritedPath | Should Be $false
    }

    It 'verifies owner-only ACLs against real icacls on disposable files and directories' {
        $root = Join-Path $env:TEMP ('deploysha-acl-pester-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $root | Out-Null
        $file = Join-Path $root 'private.env'
        Set-Content -LiteralPath $file -Value 'synthetic' -NoNewline
        $directory = Join-Path $root 'private-dir'
        New-Item -ItemType Directory -Path $directory | Out-Null
        try {
            [void](Invoke-Native 'icacls.exe' @($file, '/inheritance:r', '/grant:r', "$script:Owner`:(F)"))
            [void](Invoke-Native 'icacls.exe' @($directory, '/inheritance:r', '/grant:r', "$script:Owner`:(OI)(CI)F"))
            Assert-PrivateAcl -Path $file
            Assert-PrivateAcl -Path $directory -Directory
        } finally {
            $resolvedRoot = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $root).Path)
            $tempRoot = [IO.Path]::GetFullPath($env:TEMP).TrimEnd('\') + '\'
            if (-not $resolvedRoot.StartsWith($tempRoot, [StringComparison]::OrdinalIgnoreCase)) { throw 'Refusing to remove a temp fixture outside TEMP' }
            Remove-Item -LiteralPath $resolvedRoot -Recurse -Force
        }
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
        Test-AccessRedirect 302 'https://team.cloudflareaccess.com/cdn-cgi/access/login/mjobs.example.com?kid=x' 'mjobs.example.com' | Should Be $true
        Test-AccessRedirect 200 'https://team.cloudflareaccess.com/cdn-cgi/access/login/mjobs.example.com' 'mjobs.example.com' | Should Be $false
        Test-AccessRedirect 302 'https://example.org/login' 'mjobs.example.com' | Should Be $false
        Test-AccessRedirect 302 'https://evil.example/cdn-cgi/access/login/mjobs.example.com' 'mjobs.example.com' | Should Be $false
        Test-AccessRedirect 302 'https://team.cloudflareaccess.com:8443/cdn-cgi/access/login/mjobs.example.com' 'mjobs.example.com' | Should Be $false
        Test-AccessRedirect 302 'https://team.cloudflareaccess.com/cdn-cgi/access/login/mjobs.example.com/extra' 'mjobs.example.com' | Should Be $false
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

    It 'accepts only the fixed live and named rehearsal target contracts' {
        (Assert-DeploymentTarget 'mjobs-deploy-rehearsal' 18901) | Should Be 'rehearsal'
        (Assert-DeploymentTarget 'mjobs-micro' 18801) | Should Be 'live'
        $rejectedProject = $false
        try { Assert-DeploymentTarget 'mjobs-micro-copy-test' 18901 | Out-Null } catch { $rejectedProject = $true }
        $rejectedPort = $false
        try { Assert-DeploymentTarget 'mjobs-deploy-rehearsal' 18801 | Out-Null } catch { $rejectedPort = $true }
        $invalidPattern = $false
        try { Assert-DeploymentTarget 'MJobS-bad' 18901 | Out-Null } catch { $invalidPattern = $true }
        $rejectedProject | Should Be $true
        $rejectedPort | Should Be $true
        $invalidPattern | Should Be $true
    }

    It 'selects a no-migration path when the live DB already has target head' {
        (Get-MigrationPlan 'rev123' 'rev123') | Should Be 'no_migration'
        (Get-MigrationPlan 'rev122' 'rev123') | Should Be 'guarded_migration'
    }

    It 'limits R2 rollback to an unchanged target snapshot and verified guarded archive' {
        $before = @{head='old';table_count=1;row_counts=@{items=2};data_sha256=('a' * 64)}
        $post = @{head='new';table_count=1;row_counts=@{items=2};data_sha256=('b' * 64)}
        (Get-RollbackDecision $before $before $null 'new' $false) | Should Be 'R1'
        (Get-RollbackDecision $post $before $post 'new' $true) | Should Be 'R2'
        $changed = @{head='new';table_count=1;row_counts=@{items=3};data_sha256=('c' * 64)}
        (Get-RollbackDecision $changed $before $post 'new' $true) | Should Be 'MANUAL_REQUIRED_DATA_CHANGE'
        (Get-RollbackDecision $post $before $post 'new' $false) | Should Be 'MANUAL_REQUIRED_DATA_CHANGE'
    }

    It 'recreates old writers from the old release when their stopped containers are gone' {
        $oldRelease = Join-Path $env:TEMP ('deploysha-old-release-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $oldRelease | Out-Null
        New-Item -ItemType File -Path (Join-Path $oldRelease '.env') | Out-Null
        $snapshot = @{head='old';table_count=1;row_counts=@{items=2};data_sha256=('a' * 64)}
        Mock Get-DatabaseSnapshot { return $snapshot }
        Mock Get-ExistingContainerIds { return @() }
        Mock Invoke-Compose { return @('started') }
        Mock Assert-RunningImageId {}
        Mock Assert-AppContainerHealth {}
        Mock Assert-RollbackHealth {}
        Mock Get-HttpStatus { return 200 }
        try {
            Invoke-AutomaticRollback -Decision R1 -ProjectName 'mjobs-test' -OldSha ('b' * 40) `
                -OldRelease $oldRelease -Archive '' -OldSnapshot $snapshot -OldHead 'old' -OldWriterIds @('deadbeefdead') `
                -OldImageId ('sha256:' + ('c' * 64)) -RestoreRelease $oldRelease -RestoreImage 'mjobs-micro:sha-new'
            Assert-MockCalled Invoke-Compose -Times 1 -ParameterFilter { $Arguments -contains 'up' -and $Arguments -contains '--wait' }
            Assert-MockCalled Assert-RunningImageId -Times 1
        } finally { Remove-Item -LiteralPath $oldRelease -Recurse -Force }
    }

    It 'enforces the persisted six-hour deployment rate limit' {
        $script:BaseDir = Join-Path $env:TEMP ('deploysha-rate-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $script:BaseDir | Out-Null
        $statePath = Join-Path $script:BaseDir 'deploy-state-mjobs-test.json'
        Set-Content -LiteralPath $statePath -Value (@{last_attempt_utc=[DateTime]::UtcNow.AddHours(-1).ToString('o')} | ConvertTo-Json)
        Mock Assert-PrivateAcl {}
        $rejected = $false
        try { Test-DeploymentRateLimit } catch { $rejected = $true }
        $rejected | Should Be $true
        Remove-Item -LiteralPath $script:BaseDir -Recurse -Force
    }

    It 'binds restore evidence to a fresh exact backup manifest' {
        $script:BaseDir = Join-Path $env:TEMP ('deploysha-backup-' + [guid]::NewGuid().ToString('N'))
        $script:ArchiveRoot = $script:BaseDir
        $archive = Join-Path $script:ArchiveRoot 'backup'
        New-Item -ItemType Directory -Path $archive -Force | Out-Null
        $manifest = Join-Path $archive 'manifest.json'
        Set-Content -LiteralPath $manifest -Value (@{created_at=[DateTime]::UtcNow.ToString('o')} | ConvertTo-Json)
        $hash = (Get-FileHash -LiteralPath $manifest -Algorithm SHA256).Hash.ToLowerInvariant()
        Set-Content -LiteralPath (Join-Path $script:ArchiveRoot 'restore-proof.json') -Value (@{result='PASS';archive_manifest_sha256=$hash} | ConvertTo-Json)
        Mock Assert-PrivateAcl {}
        Mock Invoke-Native { return @('verified') }
        Mock Get-PythonExecutable { return 'C:\Windows\System32\where.exe' }
        (Verify-BackupAndRestoreProof $archive '')['restore_proof'] | Should Be 'PASS'
        Set-Content -LiteralPath $manifest -Value (@{created_at=[DateTime]::UtcNow.AddHours(-25).ToString('o')} | ConvertTo-Json)
        $staleRejected = $false
        try { Verify-BackupAndRestoreProof $archive '' | Out-Null } catch { $staleRejected = $true }
        $staleRejected | Should Be $true
        Set-Content -LiteralPath $manifest -Value (@{created_at=[DateTime]::UtcNow.ToString('o')} | ConvertTo-Json)
        $hash = (Get-FileHash -LiteralPath $manifest -Algorithm SHA256).Hash.ToLowerInvariant()
        Set-Content -LiteralPath (Join-Path $script:ArchiveRoot 'restore-proof.json') -Value (@{result='PASS';archive_manifest_sha256=('0' * 64)} | ConvertTo-Json)
        $rejected = $false
        try { Verify-BackupAndRestoreProof $archive '' | Out-Null } catch { $rejected = $true }
        $rejected | Should Be $true
        Remove-Item -LiteralPath $script:BaseDir -Recurse -Force
    }

    It 'sets ACLs before verifying the owner ACE and never accepts additional grants' {
        $path = Join-Path $env:TEMP ('deploysha-acl-order-' + [guid]::NewGuid().ToString('N') + '.env')
        Set-Content -LiteralPath $path -Value 'synthetic' -NoNewline
        $script:aclCalls = @()
        Mock Invoke-Native {
            $call = @($File) + @($Arguments)
            $script:aclCalls += ,$call
            return @("$($Arguments[0]) $script:Owner`:(F)")
        }
        try {
            Set-PrivateAcl -Path $path
            $script:aclCalls.Count | Should Be 3
            $script:aclCalls[0][2] | Should Be '/reset'
            $script:aclCalls[1][2] | Should Be '/inheritance:r'
            $script:aclCalls[2].Count | Should Be 2
        } finally { Remove-Item -LiteralPath $path -Force }
    }

    It 'fails preflight on readiness, updater, queue, and external submission gates' {
        $script:preflightFault = ''
        $script:preflightData = @{
            '/__deployment'=@{status=200;body=@{commit=('b' * 40);operation_mode='PERSONAL'}}
            '/ready'=@{status=200;body=@{status='ready';checks=@{schema=$true;workers=@{}}}}
            '/health'=@{status=200;body=@{external_submission_enabled=$false}}
            '/settings'=@{status=200;body=@{external_submission_enabled=$false;notifications=@{enabled=$false}}}
            '/worker-health'=@{status=200;body=@{queues=@()}}
        }
        foreach ($queue in $script:Queues) {
            $script:preflightData['/ready'].body.checks.workers[$queue] = $true
            $script:preflightData['/worker-health'].body.queues += @{name=$queue;active_workers=1;stale_workers=0;queue_depth=0;running_tasks=0}
        }
        Mock Get-CheckStatus { return @{deployment_candidate='success'} }
        Mock Invoke-HttpJson { return $script:preflightData[([uri]$Uri).AbsolutePath] }
        Mock Test-UpdaterDisabled { if ($script:preflightFault -eq 'updater') { throw 'not disabled' }; return 'Disabled' }
        Mock Get-DatabaseInventory { return @{head='20261219mh01';table_count=2;row_counts=@{alembic_version=1;workspace_identity=1}} }
        Mock Get-QueueLengths {
            $result=@{}; foreach ($queue in $script:Queues) { $result[$queue]=0 }
            if ($script:preflightFault -eq 'queue') { $result[$script:Queues[0]]=1 }
            return $result
        }
        Mock Get-AccessStatus { return @{status=302;destination='cloudflare-access-login'} }
        foreach ($fault in @('ready','updater','queue','external')) {
            $script:preflightFault = $fault
            if ($fault -eq 'ready') { $script:preflightData['/ready'].body.status='not-ready' }
            if ($fault -eq 'external') { $script:preflightData['/health'].body.external_submission_enabled=$true }
            $rejected=$false
            try { Get-Preflight ('a' * 40) 'http://127.0.0.1:18801' 'mjobs.example.com' | Out-Null } catch { $rejected=$true }
            $rejected | Should Be $true
            if ($fault -eq 'ready') { $script:preflightData['/ready'].body.status='ready' }
            if ($fault -eq 'external') { $script:preflightData['/health'].body.external_submission_enabled=$false }
        }
    }

    It 'reports absent exact-SHA image build and load actions in a read-only plan' {
        $script:BaseDir = Join-Path $env:TEMP ('deploysha-image-plan-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $script:BaseDir | Out-Null
        Mock Get-DockerImageIdentity { return @{found=$false} }
        (Get-ImagePlan ('a' * 40)).action | Should Be 'would_build'
        $images = Join-Path $script:BaseDir 'images'
        New-Item -ItemType Directory -Path $images | Out-Null
        $archive = Join-Path $images (('a' * 40) + '.tar')
        Set-Content -LiteralPath $archive -Value 'synthetic image bytes'
        Mock Assert-PrivateAcl {}
        (Get-ImagePlan ('a' * 40)).action | Should Be 'would_load'
        Remove-Item -LiteralPath $script:BaseDir -Recurse -Force
    }

    It 'redacts credential-like assignments from failure evidence' {
        $safe = Protect-FailureMessage 'compose error: API_TOKEN=hunter2 and password: secret-value'
        $safe | Should Be 'compose error: API_TOKEN=[REDACTED] and password: [REDACTED]'
        ($safe -match 'hunter2|secret-value') | Should Be $false
    }

    It 'dry run reports backup and target head plan without staging or state mutations' {
        $envPath = Join-Path $env:TEMP ('deploysha-dryrun-' + [guid]::NewGuid().ToString('N') + '.env')
        Set-Content -LiteralPath $envPath -Value @(
            "MJOBS_DEPLOY_SHA=$Sha", "MJOBS_IMAGE=mjobs-micro:sha-$Sha", 'MJOBS_PORT=18801',
            'MJOBS_OPERATION_MODE=PERSONAL','MJOBS_COMPOSE_MOCK=0','MJOBS_NOTIFICATIONS_ENABLED=0',
            'MJOBS_PUBLIC_HOST=mjobs.example.com'
        )
        $script:EnvSource = $envPath
        $script:Evidence.steps = [ordered]@{}
        $script:dryMutationCount = 0
        Mock Assert-DeploymentTarget { return 'rehearsal' }
        Mock Test-DeploymentRateLimit {}
        Mock Assert-PrivateAcl {}
        Mock Assert-TargetEnvironment { return 'mjobs.example.com' }
        Mock Invoke-Native { return ,@($Sha) }
        Mock Get-Preflight { return @{live_sha=('b' * 40);database_mode='baseline';database=@{head='old-head'}} }
        Mock Find-BackupArchive { return 'C:\synthetic-backup' }
        Mock Verify-BackupAndRestoreProof { return @{restore_proof='PASS';manifest_sha256=('c' * 64)} }
        Mock Assert-DataBearingProof { return 'baseline_restore_proof_only' }
        Mock Get-TargetMigrationHead { return 'new-head' }
        Mock Assert-ExistingRelease { return @{} }
        Mock Get-ImagePlan { return @{action='would_build';tag="mjobs-micro:sha-$Sha"} }
        Mock Stage-Release { $script:dryMutationCount++; throw 'Dry run attempted release staging' }
        Mock Set-PrivateAcl { $script:dryMutationCount++; throw 'Dry run attempted ACL mutation' }
        Mock Write-DeploymentState { $script:dryMutationCount++; throw 'Dry run attempted state mutation' }
        Mock Invoke-Compose { $script:dryMutationCount++; throw 'Dry run attempted Compose mutation' }
        try {
            Invoke-DryRun
            $script:Evidence.steps.backup.restore_proof | Should Be 'PASS'
            $script:Evidence.steps.database_plan.live_head | Should Be 'old-head'
            $script:Evidence.steps.database_plan.target_head | Should Be 'new-head'
            $script:Evidence.steps.database_plan.action | Should Be 'guarded_migration'
            $script:Evidence.steps.image.action | Should Be 'would_build'
            $script:dryMutationCount | Should Be 0
        } finally { Remove-Item -LiteralPath $envPath -Force }
    }

}

Describe 'deploy_sha release staging integrity' {
    It 'stages an exact git archive atomically, verifies reuse, and rejects tampering' {
        $root = Join-Path $env:TEMP ('deploysha-stage-' + [guid]::NewGuid().ToString('N'))
        $releases = Join-Path $root 'releases'
        New-Item -ItemType Directory -Path $releases -Force | Out-Null
        Set-PrivateAcl -Path $root -Directory
        Set-PrivateAcl -Path $releases -Directory
        $envSource = Join-Path $root 'source.env'
        Set-Content -LiteralPath $envSource -Value 'synthetic=not-a-secret' -NoNewline
        Set-PrivateAcl -Path $envSource
        $script:ReleaseRoot = $releases
        $script:EnvSource = $envSource
        $repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))
        $sha = (Invoke-Native 'git.exe' @('-C',$repoRoot,'rev-parse','HEAD'))[0].Trim()
        try {
            $first = Stage-Release $sha
            $first.reused | Should Be $false
            $second = Stage-Release $sha
            $second.reused | Should Be $true
            Add-Content -LiteralPath (Join-Path $second.path 'compose.yml') -Value '#tampered'
            $rejected = $false
            try { Stage-Release $sha | Out-Null } catch { $rejected = $true }
            $rejected | Should Be $true
        } finally {
            $resolvedRoot = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $root).Path)
            $tempRoot = [IO.Path]::GetFullPath($env:TEMP).TrimEnd('\') + '\'
            if (-not $resolvedRoot.StartsWith($tempRoot,[StringComparison]::OrdinalIgnoreCase)) { throw 'Refusing to remove stage fixture outside TEMP' }
            Remove-Item -LiteralPath $resolvedRoot -Recurse -Force
        }
    }
}
