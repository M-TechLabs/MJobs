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

    It 'accepts a safely created or successfully exited migrate container during rollback health checks' {
        $script:migrateHealth = 'created|0|0|none'
        Mock Invoke-Native {
            if ($Arguments[-1] -like '*-migrate-1') { return ,@($script:migrateHealth) }
            return ,@('running|0|0|healthy')
        }
        Assert-AppContainerHealth 'mjobs-test'
        $script:migrateHealth = 'exited|0|0|none'
        Assert-AppContainerHealth 'mjobs-test'
        $script:migrateHealth = 'exited|1|0|none'
        $rejected=$false
        try { Assert-AppContainerHealth 'mjobs-test' } catch { $rejected=$true }
        $rejected | Should Be $true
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

    It 'passes clean preflight and rejects each readiness, updater, queue, and safety fault specifically' {
        $script:preflightFault = ''
        $script:Project = 'mjobs-micro'
        $script:AccessProbeCount = 0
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
        Mock Invoke-HttpJson { return $script:preflightData[([uri]$Url).AbsolutePath] }
        Mock Test-UpdaterDisabled { if ($script:preflightFault -eq 'updater') { throw 'not disabled' }; return 'Disabled' }
        Mock Get-DatabaseInventory { return @{head='20261219mh01';table_count=2;row_counts=@{alembic_version=1;workspace_identity=1}} }
        Mock Get-QueueLengths {
            $result=@{}; foreach ($queue in $script:Queues) { $result[$queue]=0 }
            if ($script:preflightFault -eq 'queue') { $result[$script:Queues[0]]=1 }
            return $result
        }
        Mock Get-AccessStatus { $script:AccessProbeCount++; return @{status=302;destination='cloudflare-access-login'} }

        $positive = Get-Preflight ('a' * 40) 'http://127.0.0.1:18801' 'mjobs.example.com'
        $positive.database_mode | Should Be 'baseline'
        $positive.updater | Should Be 'Disabled'
        $positive.public.status | Should Be 302
        $script:AccessProbeCount | Should Be 1

        $faults = @(
            @{name='ready';message='Live /ready did not report ready with the expected schema'},
            @{name='ready_missing_queue';message='Live worker readiness checks are incomplete'},
            @{name='updater';message='not disabled'},
            @{name='queue';message='Live queues are not quiescent'},
            @{name='worker_busy';message='Live worker-health queue coverage or quiescence is incomplete'},
            @{name='external';message='External submission must remain disabled'}
        )
        foreach ($faultItem in $faults) {
            $fault = $faultItem.name
            $script:preflightFault = $fault
            if ($fault -eq 'ready') { $script:preflightData['/ready'].body.status='not-ready' }
            if ($fault -eq 'ready_missing_queue') { $script:preflightData['/ready'].body.checks.workers.Remove($script:Queues[0]) }
            if ($fault -eq 'external') { $script:preflightData['/health'].body.external_submission_enabled=$true }
            if ($fault -eq 'worker_busy') { $script:preflightData['/worker-health'].body.queues[0].queue_depth=1 }
            $message=''
            try { Get-Preflight ('a' * 40) 'http://127.0.0.1:18801' 'mjobs.example.com' | Out-Null } catch { $message=$_.Exception.Message }
            $message | Should Be $faultItem.message
            if ($fault -eq 'ready') { $script:preflightData['/ready'].body.status='ready' }
            if ($fault -eq 'ready_missing_queue') { $script:preflightData['/ready'].body.checks.workers[$script:Queues[0]]=$true }
            if ($fault -eq 'external') { $script:preflightData['/health'].body.external_submission_enabled=$false }
            if ($fault -eq 'worker_busy') { $script:preflightData['/worker-health'].body.queues[0].queue_depth=0 }
        }
        $script:preflightFault='worker_busy'
        $script:preflightData['/worker-health'].body.queues[0].running_tasks=1
        $message=''
        try { Get-Preflight ('a' * 40) 'http://127.0.0.1:18801' 'mjobs.example.com' | Out-Null } catch { $message=$_.Exception.Message }
        $message | Should Be 'Live worker-health queue coverage or quiescence is incomplete'
        $script:preflightData['/worker-health'].body.queues[0].running_tasks=0

        $script:preflightFault=''
        $script:Project='mjobs-deploy-rehearsal'
        $script:AccessProbeCount=0
        $isolated = Get-Preflight ('a' * 40) 'http://127.0.0.1:18901' 'mjobs.example.com'
        $isolated.public.status | Should Be 'NOT_PROBED'
        $script:AccessProbeCount | Should Be 0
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

Describe 'deploy_sha R2 rollback execution' {
    It 'restores through project-scoped copy rollback and refuses absent archive or changed DB' {
        $root = Join-Path $env:TEMP ('deploysha-r2-' + [guid]::NewGuid().ToString('N'))
        $archive = Join-Path $root 'guarded-archive'
        $oldRelease = Join-Path $root 'old-release'
        $restoreRelease = Join-Path $root 'new-release'
        New-Item -ItemType Directory -Path $archive,$oldRelease,$restoreRelease -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $archive 'manifest.json') -Value '{}'
        Set-Content -LiteralPath (Join-Path $root 'override.rollback-prod.yml') -Value 'synthetic override'
        Set-Content -LiteralPath (Join-Path $oldRelease '.env') -Value 'synthetic=not-secret'
        $script:ArchiveRoot = $root
        $script:NativeCalls = @()
        $script:ComposeCalls = @()
        $script:R2Current = @{head='new-head';table_count=1;row_counts=@{items=2};data_sha256=('b' * 64)}
        $oldSnapshot = @{head='old-head';table_count=1;row_counts=@{items=2};data_sha256=('a' * 64)}
        $postMigration = @{head='new-head';table_count=1;row_counts=@{items=2};data_sha256=('b' * 64)}
        Mock Get-PythonExecutable { return 'C:\Windows\System32\where.exe' }
        Mock Get-DatabaseSnapshot { return $script:R2Current }
        Mock Invoke-Native {
            $script:NativeCalls += ,([pscustomobject]@{File=$File;Arguments=@($Arguments);Environment=$Environment})
            return ,@('verified')
        }
        Mock Invoke-Compose {
            $script:ComposeCalls += ,([pscustomobject]@{ProjectName=$ProjectName;Arguments=@($Arguments)})
            return ,@('started')
        }
        Mock Assert-PrivateAcl {}
        Mock Assert-RunningImageId {}
        Mock Assert-AppContainerHealth {}
        Mock Assert-RollbackHealth {}
        Mock Get-HttpStatus { return 200 }
        Mock Get-FileHash { return [pscustomobject]@{Hash='4dea643dc4bad090201fad2903a0ca4cc3d0c58234d13e9ddc65a02c69547203'} }

        try {
            foreach ($case in @(
                @{project='mjobs-micro';port=18801;expected=18801},
                @{project='mjobs-deploy-rehearsal';port=18901;expected=18902}
            )) {
                $script:Project=$case.project
                $script:Port=$case.port
                $script:Evidence.rollback=$null
                $script:NativeCalls=@()
                $script:ComposeCalls=@()
                Invoke-AutomaticRollback -Decision R2 -ProjectName $case.project -OldSha ('c' * 40) `
                    -OldRelease $oldRelease -Archive $archive -OldSnapshot $oldSnapshot -PostMigrationBaseline $postMigration `
                    -OldHead 'old-head' -OldWriterIds @() -OldImageId ('sha256:' + ('d' * 64)) `
                    -RestoreRelease $restoreRelease -RestoreImage 'mjobs-micro:sha-new'
                $script:Evidence.rollback | Should Be 'R2_PASS'
                $restore = @($script:NativeCalls | Where-Object { $_.Arguments -contains 'restore' })[0]
                ($restore.Arguments -contains '--leave-stopped') | Should Be $true
                ($restore.Arguments -contains '--image') | Should Be $true
                ($restore.Arguments -contains 'mjobs-micro:sha-new') | Should Be $true
                ($restore.Arguments -contains '--target-project') | Should Be $true
                ($restore.Arguments -contains ($case.project + '-rb')) | Should Be $true
                ($restore.Arguments -contains '--port') | Should Be $true
                ($restore.Arguments -contains ([string]$case.expected)) | Should Be $true
                $script:ComposeCalls[0].ProjectName | Should Be ($case.project + '-rb')
                Assert-MockCalled Assert-RollbackHealth -Times 1 -ParameterFilter { $ProjectName -eq ($case.project + '-rb') }
            }

            $script:NativeCalls=@()
            $missingRejected=$false
            try {
                Invoke-AutomaticRollback -Decision R2 -ProjectName 'mjobs-deploy-rehearsal' -OldSha ('c' * 40) `
                    -OldRelease $oldRelease -Archive (Join-Path $root 'missing-archive') -OldSnapshot $oldSnapshot `
                    -PostMigrationBaseline $postMigration -OldHead 'old-head' -OldWriterIds @() `
                    -OldImageId ('sha256:' + ('d' * 64)) -RestoreRelease $restoreRelease -RestoreImage 'mjobs-micro:sha-new'
            } catch { $missingRejected=$_.Exception.Message -like '*guarded migration archive is missing*' }
            $missingRejected | Should Be $true
            $script:NativeCalls.Count | Should Be 0

            $script:NativeCalls=@()
            $script:R2Current=@{head='new-head';table_count=1;row_counts=@{items=3};data_sha256=('e' * 64)}
            $changedRejected=$false
            try {
                Invoke-AutomaticRollback -Decision R2 -ProjectName 'mjobs-deploy-rehearsal' -OldSha ('c' * 40) `
                    -OldRelease $oldRelease -Archive $archive -OldSnapshot $oldSnapshot -PostMigrationBaseline $postMigration `
                    -OldHead 'old-head' -OldWriterIds @() -OldImageId ('sha256:' + ('d' * 64)) `
                    -RestoreRelease $restoreRelease -RestoreImage 'mjobs-micro:sha-new'
            } catch { $changedRejected=$_.Exception.Message -like '*database changed after the rollback decision*' }
            $changedRejected | Should Be $true
            @($script:NativeCalls | Where-Object { $_.Arguments -contains 'restore' }).Count | Should Be 0
        } finally {
            $resolvedRoot=[IO.Path]::GetFullPath((Resolve-Path -LiteralPath $root).Path)
            $tempRoot=[IO.Path]::GetFullPath($env:TEMP).TrimEnd('\')+'\'
            if (-not $resolvedRoot.StartsWith($tempRoot,[StringComparison]::OrdinalIgnoreCase)) { throw 'Refusing to remove R2 fixture outside TEMP' }
            Remove-Item -LiteralPath $resolvedRoot -Recurse -Force
        }
    }
}

Describe 'deploy_sha rehearsal controls' {
    It 'restricts rehearsal switch and fault injection and bypasses only rehearsal rate limits' {
        $script:Project='mjobs-micro'; $script:Port=18801; $script:Rehearsal=$true; $script:RehearsalFaultInject='none'
        $liveRehearsalRejected=$false
        try { Assert-RehearsalControls | Out-Null } catch { $liveRehearsalRejected=$true }
        $liveRehearsalRejected | Should Be $true

        $script:Rehearsal=$false; $script:RehearsalFaultInject='after_start'
        $liveFaultRejected=$false
        try { Assert-RehearsalControls | Out-Null } catch { $liveFaultRejected=$true }
        $liveFaultRejected | Should Be $true

        $script:Project='mjobs-deploy-rehearsal'; $script:Port=18901; $script:Rehearsal=$true; $script:RehearsalFaultInject='none'
        (Assert-RehearsalControls) | Should Be 'rehearsal'
        $script:BaseDir=Join-Path $env:TEMP ('deploysha-rehearsal-rate-'+[guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $script:BaseDir | Out-Null
        Mock Assert-PrivateAcl {}
        try {
            $liveState=Join-Path $script:BaseDir 'deploy-state-mjobs-micro.json'
            Set-Content -LiteralPath $liveState -Value (@{last_attempt_utc=[DateTime]::UtcNow.ToString('o')} | ConvertTo-Json)
            $script:Project='mjobs-micro'; $script:Rehearsal=$false
            $liveRateRejected=$false
            try { Test-DeploymentRateLimit | Out-Null } catch { $liveRateRejected=$_.Exception.Message -like '*six-hour window*' }
            $liveRateRejected | Should Be $true

            $rehearsalState=Join-Path $script:BaseDir 'deploy-state-mjobs-deploy-rehearsal.json'
            Set-Content -LiteralPath $rehearsalState -Value (@{last_attempt_utc=[DateTime]::UtcNow.ToString('o')} | ConvertTo-Json)
            $script:Project='mjobs-deploy-rehearsal'; $script:Rehearsal=$true
            (Test-DeploymentRateLimit) | Should Be 'bypassed_explicit_rehearsal'
            (Test-DeploymentRateLimit) | Should Be 'bypassed_explicit_rehearsal'
        } finally { Remove-Item -LiteralPath $script:BaseDir -Recurse -Force }
    }

    It 'records an injected post-start failure and routes it through the existing R1 rollback decision' {
        $root=Join-Path $env:TEMP ('deploysha-fault-'+[guid]::NewGuid().ToString('N'))
        $release=Join-Path $root 'new-release'
        $archiveRoot=Join-Path $root 'archives'
        New-Item -ItemType Directory -Path $release,$archiveRoot -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $release '.env') -Value @(
            "MJOBS_DEPLOY_SHA=$('a'*40)","MJOBS_IMAGE=mjobs-micro:sha-$('a'*40)",
            'MJOBS_PORT=18901','MJOBS_OPERATION_MODE=PERSONAL','MJOBS_COMPOSE_MOCK=0',
            'MJOBS_NOTIFICATIONS_ENABLED=0','MJOBS_PUBLIC_HOST=mjobs.example.com'
        )
        $script:Project='mjobs-deploy-rehearsal'; $script:Port=18901; $script:Rehearsal=$true
        $script:RehearsalFaultInject='after_start'; $script:ReleaseRoot=$root
        $script:BaseDir=Join-Path $root 'base'; $script:ArchiveRoot=$archiveRoot; $script:EnvSource=Join-Path $root 'unused.env'
        $script:Sha='a'*40; $script:Evidence=[ordered]@{sha=$script:Sha;project=$script:Project;steps=[ordered]@{};result='NOT_RUN'}
        $snapshot=@{head='same-head';table_count=1;row_counts=@{items=2};data_sha256=('a'*64)}
        $script:CapturedCompose=@()
        $script:RollbackDecisionCaptured=''
        Mock Ensure-PrivateDirectory {}
        Mock Stage-Release { return @{path=$release;sha=$script:Sha;compose_blob='blob';overlay_sha256='overlay';env_sha256='env'} }
        Mock Assert-TargetEnvironment { return 'mjobs.example.com' }
        Mock Get-ImageForSha { return @{tag="mjobs-micro:sha-$script:Sha";image_id=('sha256:'+('a'*64))} }
        Mock Get-Preflight { return @{live_sha=('b'*40);database_mode='baseline';database=@{head='same-head'}} }
        Mock Find-BackupArchive { return (Join-Path $archiveRoot 'backup') }
        Mock Verify-BackupAndRestoreProof { return @{restore_proof='PASS';manifest_sha256=('c'*64)} }
        Mock Assert-DataBearingProof { return 'baseline_restore_proof_only' }
        Mock Get-DatabaseSnapshot { return $snapshot }
        Mock Get-TargetMigrationHead { return 'same-head' }
        Mock Get-WriterContainerIds { return @('aabbccddeeff') }
        Mock Get-StatefulContainerIds { return @{postgres=@{id='postgres-id';restart_count=0};redis=@{id='redis-id';restart_count=0}} }
        Mock Assert-ExistingRelease { return @{} }
        Mock Invoke-Native { return ,@('sha256:'+('b'*64)) }
        Mock Invoke-Compose { $script:CapturedCompose += ,@($Arguments); return ,@('ok') }
        Mock Write-DeploymentState {}
        Mock Get-PostDeployVerification { throw 'Fault injection should precede verification' }
        Mock Invoke-AutomaticRollback {
            $script:RollbackDecisionCaptured=$Decision
            $script:Evidence.rollback='R1_PASS'
        }
        try {
            $failure=''
            try { Invoke-DeploySha } catch { $failure=$_.Exception.Message }
            $failure | Should Be 'Controlled rehearsal fault injection: after_start'
            $script:Evidence.fault_injected.name | Should Be 'after_start'
            $script:Evidence.rollback_decision | Should Be 'R1'
            $script:RollbackDecisionCaptured | Should Be 'R1'
            Assert-MockCalled Invoke-AutomaticRollback -Times 1 -ParameterFilter { $Decision -eq 'R1' }
            Assert-MockCalled Get-PostDeployVerification -Times 0
        } finally { Remove-Item -LiteralPath $root -Recurse -Force }
    }
}
