[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][ValidatePattern('^[0-9a-f]{40}$')][string]$Sha,
    [string]$Project = 'mjobs-micro',
    [ValidateRange(1024,65535)][int]$Port = 18801,
    [Parameter(Mandatory=$true)][string]$ReleaseRoot,
    [Parameter(Mandatory=$true)][string]$BaseDir,
    [Parameter(Mandatory=$true)][string]$ArchiveRoot,
    [Parameter(Mandatory=$true)][string]$EnvSource,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$script:Owner = 'MULATTOTECHBOX\Dylan'
$script:Repo = 'MulattoTech/MJobs'
$script:Services = @('api','worker','scheduler','source-worker','company-discovery-worker','ai-worker','document-worker','migrate')
$script:Writers = @('api','worker','scheduler','source-worker','company-discovery-worker','ai-worker','document-worker','migrate')
$script:Queues = @('mjobs-ai','mjobs-application','mjobs-company-discovery','mjobs-discovery','mjobs-document')
$script:Evidence = [ordered]@{sha=$Sha; project=$Project; started_utc=[DateTime]::UtcNow.ToString('o'); steps=[ordered]@{}; result='NOT_RUN'}

function Invoke-Native {
    param([Parameter(Mandatory=$true)][string]$File, [string[]]$Arguments=@(), [string]$InputText=$null,
          [string]$WorkingDirectory=$null, [hashtable]$Environment=@{})
    $previous = @{}
    foreach ($name in $Environment.Keys) { $previous[$name] = [Environment]::GetEnvironmentVariable($name,'Process'); [Environment]::SetEnvironmentVariable($name,[string]$Environment[$name],'Process') }
    if ($WorkingDirectory) { Push-Location -LiteralPath $WorkingDirectory }
    try {
        if ($null -eq $InputText) { $output = & $File @Arguments 2>&1 }
        else { $output = $InputText | & $File @Arguments 2>&1 }
        $code = $LASTEXITCODE
        if ($code -ne 0) { throw "Command failed: $([IO.Path]::GetFileName($File)) exit=$code" }
        return ,@($output | ForEach-Object { [string]$_ })
    } finally {
        if ($WorkingDirectory) { Pop-Location }
        foreach ($name in $Environment.Keys) { [Environment]::SetEnvironmentVariable($name,$previous[$name],'Process') }
    }
}

function ConvertTo-HashtableValue {
    param($Value)
    if ($null -eq $Value) { return $null }
    if ($Value -is [System.Management.Automation.PSCustomObject]) {
        $result = @{}
        foreach ($property in $Value.PSObject.Properties) { $result[$property.Name] = ConvertTo-HashtableValue $property.Value }
        return $result
    }
    if ($Value -is [System.Collections.IDictionary]) {
        $result = @{}
        foreach ($key in $Value.Keys) { $result[$key] = ConvertTo-HashtableValue $Value[$key] }
        return $result
    }
    if ($Value -is [System.Array]) {
        $result = @($Value | ForEach-Object { ConvertTo-HashtableValue $_ })
        return ,$result
    }
    return $Value
}

function ConvertFrom-JsonMap {
    param([Parameter(Mandatory=$true)][string]$Json)
    return ConvertTo-HashtableValue (ConvertFrom-Json -InputObject $Json)
}

function Parse-IcaclsAcl {
    param([string[]]$Lines, [string]$Principal=$script:Owner, [switch]$Directory)
    # icacls also emits a filename header and a success summary. Parse only ACL-shaped lines,
    # so C:\Users\Dylan in the path can never be mistaken for a Users ACL entry.
    $entries = @()
    foreach ($line in @($Lines)) {
        $match = [regex]::Match($line, '^\s*(?<identity>.+?):(?<rights>(?:\([A-Z,]+\))+?)\s*$')
        if ($match.Success) {
            $entries += [pscustomobject]@{ Identity=$match.Groups['identity'].Value.Trim(); Rights=$match.Groups['rights'].Value }
        }
    }
    if ($entries.Count -ne 1) { return $false }
    if (-not [string]::Equals($entries[0].Identity, $Principal, [StringComparison]::OrdinalIgnoreCase)) { return $false }
    $expected = if ($Directory) { '(OI)(CI)(F)' } else { '(F)' }
    return [string]::Equals($entries[0].Rights, $expected, [StringComparison]::OrdinalIgnoreCase)
}

function Set-PrivateAcl {
    param([string]$Path, [switch]$Directory)
    $grant = if ($Directory) { "$script:Owner`:(OI)(CI)F" } else { "$script:Owner`:(F)" }
    [void](Invoke-Native 'icacls.exe' @($Path, '/reset'))
    [void](Invoke-Native 'icacls.exe' @($Path, '/inheritance:r', '/grant:r', $grant))
    $acl = Invoke-Native 'icacls.exe' @($Path)
    if (-not (Parse-IcaclsAcl -Lines $acl -Directory:$Directory)) { throw 'Owner-only ACL verification failed' }
}

function Assert-PrivateAcl {
    param([string]$Path, [switch]$Directory)
    $acl = Invoke-Native 'icacls.exe' @($Path)
    if (-not (Parse-IcaclsAcl -Lines $acl -Directory:$Directory)) { throw 'Protected path ACL is not Dylan-only' }
}

function Parse-PsqlRows {
    param([string[]]$Lines, [int]$Columns=1)
    $rows = @()
    foreach ($raw in @($Lines)) {
        $line = ([string]$raw).Trim()
        if (-not $line) { continue }
        if ($line -match '^\(\d+ rows?\)$') { continue }
        if ($line -match '^(INSERT|UPDATE|DELETE|COPY|CREATE|ALTER|DROP|SET|BEGIN|COMMIT)(\s+.*)?$') {
            throw 'psql returned a command tag instead of tuples'
        }
        $parts = @($line.Split('|'))
        if ($parts.Count -ne $Columns) { throw 'Unexpected psql tuple shape' }
        $rows += ,$parts
    }
    if ($rows.Count -eq 0) { throw 'psql returned no tuples' }
    return ,$rows
}

function Test-AccessRedirect {
    param([int]$StatusCode, [string]$Location)
    if ($StatusCode -ne 302 -or [string]::IsNullOrWhiteSpace($Location)) { return $false }
    try { $uri = [Uri]$Location } catch { return $false }
    return ($uri.Scheme -eq 'https' -and [string]::IsNullOrEmpty($uri.UserInfo) -and $uri.Port -eq 443 -and
        $uri.DnsSafeHost -match '(^|\.)[a-z0-9-]+\.cloudflareaccess\.com$' -and
        $uri.AbsolutePath -match '^/cdn-cgi/access/login/[^/?#]+$')
}

function Get-AccessStatus {
    param([string]$Url)
    $request = [Net.HttpWebRequest]::Create($Url)
    $request.Method = 'GET'
    $request.AllowAutoRedirect = $false
    $request.Timeout = 15000
    try { $response = $request.GetResponse() }
    catch [Net.WebException] { $response = $_.Exception.Response }
    if ($null -eq $response) { throw 'Public URL did not return an HTTP response' }
    try {
        $status = [int]$response.StatusCode
        $location = [string]$response.Headers['Location']
        if (-not (Test-AccessRedirect $status $location)) { throw 'Public URL is not a Cloudflare Access 302' }
        return @{status=$status; destination='cloudflare-access-login'}
    } finally { $response.Close() }
}

function Get-PsqlValue {
    param([string]$Container, [string]$Query, [int]$Columns=1)
    $lines = Invoke-Native 'docker.exe' @('exec', $Container, 'psql', '-X', '-A', '-t', '-F', '|', '-U', 'mjobs', '-d', 'mjobs', '-c', $Query)
    return ,(Parse-PsqlRows -Lines $lines -Columns $Columns)
}

function Get-DatabaseInventory {
    param([string]$ProjectName)
    $container = "$ProjectName-postgres-1"
    $head = Get-PsqlValue $container 'SELECT version_num FROM alembic_version' 1
    if ($head.Count -ne 1 -or $head[0].Count -ne 1) { throw 'Database head is ambiguous' }
    $tables = Get-PsqlValue $container "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename" 1
    $counts = [ordered]@{}
    foreach ($row in $tables) {
        $table = [string]$row[0]
        if ($table -notmatch '^[A-Za-z_][A-Za-z0-9_]*$') { throw 'Database table name is invalid' }
        $countRows = Get-PsqlValue $container "SELECT count(*)::bigint FROM public.`"$table`"" 1
        if ($countRows.Count -ne 1 -or $countRows[0][0] -notmatch '^(0|[1-9][0-9]*)$') { throw 'Database row count is invalid' }
        $counts[$table] = [long]$countRows[0][0]
    }
    return @{head=[string]$head[0][0]; table_count=$tables.Count; row_counts=$counts}
}

function Get-QueueLengths {
    param([string]$ProjectName)
    $lengths = [ordered]@{}
    foreach ($queue in $script:Queues) {
        $lines = Invoke-Native 'docker.exe' @('exec', "$ProjectName-redis-1", 'redis-cli', '--raw', 'LLEN', "rq:queue:$queue")
        if ($lines.Count -ne 1 -or $lines[0] -notmatch '^(0|[1-9][0-9]*)$') { throw 'Redis queue response is invalid' }
        $lengths[$queue] = [long]$lines[0]
    }
    return $lengths
}

function Get-CheckStatus {
    param([string]$Commit)
    $lines = Invoke-Native 'gh.exe' @('api', '--paginate', "repos/$script:Repo/commits/$Commit/check-runs?per_page=100", '--jq', '.check_runs[] | [.id,.name,.head_sha,.status,.conclusion,.app.slug] | @tsv')
    $selected = @{}
    foreach ($line in $lines) {
        $parts = $line -split "`t"
        if ($parts.Count -ne 6 -or $parts[2] -ne $Commit -or $parts[5] -ne 'github-actions') { continue }
        if ($parts[1] -notin @('CI / required','Deployment / candidate')) { continue }
        $id = 0L
        if (-not [long]::TryParse($parts[0], [ref]$id)) { throw 'GitHub check identity is invalid' }
        if (-not $selected.ContainsKey($parts[1]) -or $id -gt $selected[$parts[1]].id) {
            $conclusion = if ($parts[3] -eq 'completed') { $parts[4] } else { 'pending' }
            $selected[$parts[1]] = @{id=$id; status=$conclusion}
        }
    }
    foreach ($name in @('CI / required','Deployment / candidate')) {
        if (-not $selected.ContainsKey($name) -or $selected[$name].status -ne 'success') {
            throw "Exact-SHA check is not green: $name"
        }
    }
    return @{ci_required='success'; deployment_candidate='success'}
}

function Invoke-HttpJson {
    param([string]$Url)
    $request = [Net.HttpWebRequest]::Create($Url)
    $request.Method = 'GET'; $request.AllowAutoRedirect = $false; $request.Timeout = 10000
    $response = $request.GetResponse()
    try {
        $reader = [IO.StreamReader]::new($response.GetResponseStream())
        try { return @{status=[int]$response.StatusCode; body=(ConvertFrom-JsonMap -Json $reader.ReadToEnd())} }
        finally { $reader.Dispose() }
    } finally { $response.Close() }
}

function Test-DeploymentSha {
    param([string]$ImageSha, [string]$SourceSha)
    return ([string]::Equals($ImageSha, $SourceSha, [StringComparison]::OrdinalIgnoreCase))
}

function Assert-TargetEnvironment {
    param([hashtable]$Variables, [string]$Commit, [int]$TargetPort)
    $required = @{
        MJOBS_DEPLOY_SHA=$Commit
        MJOBS_IMAGE="mjobs-micro:sha-$Commit"
        MJOBS_PORT=[string]$TargetPort
        MJOBS_OPERATION_MODE='PERSONAL'
        MJOBS_COMPOSE_MOCK='0'
        MJOBS_NOTIFICATIONS_ENABLED='0'
    }
    foreach ($name in $required.Keys) {
        if (-not $Variables.ContainsKey($name) -or $Variables[$name] -ne $required[$name]) {
            throw "Protected deployment environment does not match required setting: $name"
        }
    }
    if (-not $Variables.MJOBS_PUBLIC_HOST) { throw 'MJOBS_PUBLIC_HOST is missing from protected environment' }
    return [string]$Variables.MJOBS_PUBLIC_HOST
}

function Invoke-Compose {
    param([string]$WorkingDirectory, [string]$ProjectName, [string]$EnvFile, [string[]]$Files,
          [string[]]$Arguments, [switch]$AllowFailure, [hashtable]$Environment=@{})
    $args = @('compose','-p',$ProjectName,'--env-file',$EnvFile)
    foreach ($file in $Files) { $args += @('-f',$file) }
    $args += $Arguments
    if ($AllowFailure) {
        $previous = @{}
        foreach ($name in $Environment.Keys) { $previous[$name] = [Environment]::GetEnvironmentVariable($name,'Process'); [Environment]::SetEnvironmentVariable($name,[string]$Environment[$name],'Process') }
        try { $output = & docker.exe @args 2>&1; return @{code=$LASTEXITCODE; output=@($output)} }
        finally { foreach ($name in $Environment.Keys) { [Environment]::SetEnvironmentVariable($name,$previous[$name],'Process') } }
    }
    return ,(Invoke-Native 'docker.exe' $args -WorkingDirectory $WorkingDirectory -Environment $Environment)
}

function Get-WriterContainerIds {
    param([string]$ProjectName)
    $ids = @()
    foreach ($service in $script:Writers) {
        $found = Invoke-Native 'docker.exe' @('ps','-aq','--filter',"label=com.docker.compose.project=$ProjectName",'--filter',"label=com.docker.compose.service=$service")
        $ids += @($found | Where-Object { $_ -match '^[0-9a-f]{12,64}$' })
    }
    return ,($ids | Select-Object -Unique)
}

function Get-StatefulContainerIds {
    $facts = @{}
    foreach ($name in @('mjobs-micro-postgres-1','mjobs-micro-redis-1','mjobs-micro-cloudflared')) {
        $inspect = Invoke-Native 'docker.exe' @('inspect','--format','{{.Id}}|{{.State.Status}}|{{.RestartCount}}',$name)
        if ($inspect.Count -ne 1) { throw "Stateful container inspection failed: $name" }
        $parts = $inspect[0] -split '\|',3
        if ($parts.Count -ne 3 -or $parts[1] -ne 'running') { throw "Stateful service is not running: $name" }
        $facts[$name] = @{id=$parts[0]; restart_count=[int]$parts[2]}
    }
    return $facts
}

function Assert-AppContainerHealth {
    param([string]$ProjectName)
    foreach ($service in $script:Services) {
        $name = "$ProjectName-$service-1"
        $lines = Invoke-Native 'docker.exe' @('inspect','--format','{{.State.Status}}|{{.State.ExitCode}}|{{.RestartCount}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}',$name)
        if ($lines.Count -ne 1) { throw "Application container inspection failed: $service" }
        $parts = $lines[0] -split '\|',4
        if ($service -eq 'migrate') {
            if ($parts[0] -ne 'exited' -or $parts[1] -ne '0') { throw 'Migration container did not exit successfully' }
        } elseif ($parts[0] -ne 'running' -or $parts[2] -ne '0' -or $parts[3] -ne 'healthy') {
            throw "Application container is not healthy: $service"
        }
    }
}

function Assert-StatefulContainersUnchanged {
    param([hashtable]$Before)
    $after = Get-StatefulContainerIds
    foreach ($name in $Before.Keys) {
        if ($Before[$name].id -ne $after[$name].id -or $Before[$name].restart_count -ne $after[$name].restart_count) {
            throw "Stateful service identity changed: $name"
        }
    }
}

function Assert-RollbackHealth {
    param([string]$ProjectName, [string]$ExpectedSha, [string]$ExpectedHead, [string]$Url)
    $deployment = Invoke-HttpJson ($Url.TrimEnd('/') + '/__deployment')
    if ($deployment.status -ne 200 -or $deployment.body.commit -ne $ExpectedSha -or
        $deployment.body.operation_mode -ne 'PERSONAL') { throw 'Rollback deployment identity verification failed' }
    $ready = Invoke-HttpJson ($Url.TrimEnd('/') + '/ready')
    if ($ready.status -ne 200 -or $ready.body.status -ne 'ready' -or $ready.body.checks.schema -ne $true) {
        throw 'Rollback readiness verification failed'
    }
    $health = Invoke-HttpJson ($Url.TrimEnd('/') + '/health')
    $settings = Invoke-HttpJson ($Url.TrimEnd('/') + '/settings')
    $workers = Invoke-HttpJson ($Url.TrimEnd('/') + '/worker-health')
    if ($health.status -ne 200 -or $health.body.external_submission_enabled -ne $false -or
        $settings.status -ne 200 -or $settings.body.external_submission_enabled -ne $false -or
        $settings.body.notifications.enabled -ne $false -or $workers.status -ne 200) {
        throw 'Rollback safety endpoint verification failed'
    }
    $database = Get-DatabaseInventory $ProjectName
    if ($database.head -ne $ExpectedHead) { throw 'Rollback database head verification failed' }
}

function Get-HttpStatus {
    param([string]$Url)
    $request = [Net.HttpWebRequest]::Create($Url)
    $request.Method = 'GET'; $request.AllowAutoRedirect = $false; $request.Timeout = 10000
    try { $response = $request.GetResponse() } catch [Net.WebException] { $response = $_.Exception.Response }
    if ($null -eq $response) { throw 'HTTP endpoint returned no response' }
    try { return [int]$response.StatusCode } finally { $response.Close() }
}

function Ensure-MigrateContainer {
    param([string]$WorkingDirectory,[string]$ProjectName,[string]$EnvFile,[string[]]$Files,[string[]]$Services)
    if (@($Services) -contains 'migrate') { return $false }
    [void](Invoke-Compose $WorkingDirectory $ProjectName $EnvFile $Files @('up','--no-start','--no-deps','migrate'))
    return $true
}

function Get-PythonExecutable {
    $known = 'C:\Tools\Dev\MJobs\.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $known) { return $known }
    $command = Get-Command python.exe -ErrorAction SilentlyContinue
    if (-not $command) { throw 'Python executable is unavailable' }
    return $command.Source
}

function Set-ComposeContext {
    param([string]$ReleasePath,[string]$EnvFile)
    $files = @((Join-Path $ReleasePath 'compose.yml'),(Join-Path $ReleasePath 'compose.micro.yml'))
    [Environment]::SetEnvironmentVariable('COMPOSE_FILE',($files -join ';'),'Process')
    [Environment]::SetEnvironmentVariable('COMPOSE_ENV_FILES',$EnvFile,'Process')
}

function Find-BackupArchive {
    param([string]$Root)
    $manifest = Get-ChildItem -LiteralPath $Root -Filter manifest.json -File -Recurse -ErrorAction SilentlyContinue |
        Where-Object { Test-Path -LiteralPath (Join-Path $_.DirectoryName 'database.dump') } |
        Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1
    if (-not $manifest) { throw 'No database archive found under ArchiveRoot' }
    return $manifest.DirectoryName
}

function Verify-BackupAndRestoreProof {
    param([string]$Archive, [string]$ReleasePath)
    $manifestPath = Join-Path $Archive 'manifest.json'
    $manifest = ConvertFrom-JsonMap (Get-Content -LiteralPath $manifestPath -Raw)
    $created = [DateTimeOffset]::Parse($manifest.created_at)
    if (([DateTimeOffset]::UtcNow - $created).TotalHours -gt 24 -or $created -gt [DateTimeOffset]::UtcNow) {
        throw 'Database backup must be within 24 hours'
    }
    $python = Get-PythonExecutable
    [void](Invoke-Native $python @('-m','cli.local_backup','verify','--archive',$Archive) -WorkingDirectory $ReleasePath)
    $manifestHash = (Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $proofPath = Join-Path $ArchiveRoot 'restore-proof.json'
    if (-not (Test-Path -LiteralPath $proofPath)) { throw 'Restore proof evidence is missing' }
    Assert-PrivateAcl -Path $proofPath
    $proof = ConvertFrom-JsonMap (Get-Content -LiteralPath $proofPath -Raw)
    if ($proof.result -ne 'PASS' -or $proof.archive_manifest_sha256 -ne $manifestHash) {
        throw 'Restore proof does not bind this exact backup manifest'
    }
    return @{created_at=$created.ToString('o'); manifest_sha256=$manifestHash; restore_proof='PASS'; archive=$Archive}
}

function Test-DeploymentRateLimit {
    $statePath = Join-Path $BaseDir 'deploy-state.json'
    if (-not (Test-Path -LiteralPath $statePath)) { return }
    Assert-PrivateAcl -Path $statePath
    $state = ConvertFrom-JsonMap (Get-Content -LiteralPath $statePath -Raw)
    $timestamp = if ($state.last_attempt_utc) { $state.last_attempt_utc } else { $state.last_success_utc }
    if ($timestamp) {
        $last = [DateTimeOffset]::Parse($timestamp)
        if (([DateTimeOffset]::UtcNow - $last).TotalHours -lt 6) { throw 'One deployment per six-hour window is enforced' }
    }
}

function Write-DeploymentState {
    param([string]$Commit, [string]$AttemptUtc=$null, [string]$SuccessUtc=$null)
    New-Item -ItemType Directory -Path $BaseDir -Force | Out-Null
    Set-PrivateAcl -Path $BaseDir -Directory
    $statePath = Join-Path $BaseDir 'deploy-state.json'
    $state = @{sha=$Commit}
    if ($AttemptUtc) { $state.last_attempt_utc = $AttemptUtc }
    if ($SuccessUtc) { $state.last_success_utc = $SuccessUtc }
    $temporary = Join-Path $BaseDir ('.deploy-state-' + [Guid]::NewGuid().ToString('N') + '.tmp')
    $state | ConvertTo-Json | Set-Content -LiteralPath $temporary -Encoding utf8
    Set-PrivateAcl -Path $temporary
    Move-Item -LiteralPath $temporary -Destination $statePath -Force
    Set-PrivateAcl -Path $statePath
}

function Test-UpdaterDisabled {
    $lines = Invoke-Native 'powershell.exe' @('-NoProfile','-NonInteractive','-Command',
        "(Get-ScheduledTask -TaskName 'MJobs Micro - Verified Main Update' -ErrorAction Stop).State")
    if ($lines.Count -ne 1 -or $lines[0].Trim() -ne 'Disabled') { throw 'Verified-main updater task is not Disabled' }
    return 'Disabled'
}

function Get-Preflight {
    param([string]$TargetSha, [string]$LiveBaseUrl, [string]$PublicHost)
    $checks = Get-CheckStatus $TargetSha
    $endpoints = [ordered]@{}
    foreach ($path in @('/__deployment','/ready','/health','/settings','/worker-health')) {
        $response = Invoke-HttpJson ($LiveBaseUrl.TrimEnd('/') + $path)
        if ($response.status -ne 200) { throw "Live endpoint failed: $path" }
        $endpoints[$path] = $response.body
    }
    if ($endpoints['/__deployment'].commit -notmatch '^[0-9a-f]{40}$') { throw 'Current deployment SHA is invalid' }
    if ($endpoints['/__deployment'].operation_mode -ne 'PERSONAL') { throw 'Live operation mode is not PERSONAL' }
    if ($endpoints['/ready'].status -ne 'ready' -or $endpoints['/ready'].checks.schema -ne $true) { throw 'Live /ready did not report ready with the expected schema' }
    $readyQueues = @($endpoints['/ready'].checks.workers.Keys | Sort-Object)
    $expectedQueues = @($script:Queues | Sort-Object)
    if ($readyQueues.Count -ne $expectedQueues.Count -or (@(Compare-Object $readyQueues $expectedQueues).Count -gt 0) -or
        @($endpoints['/ready'].checks.workers.Values | Where-Object { $_ -ne $true }).Count -gt 0) { throw 'Live worker readiness checks are incomplete' }
    foreach ($path in @('/health','/settings')) {
        if ($endpoints[$path].external_submission_enabled -ne $false) { throw 'External submission must remain disabled' }
    }
    if ($endpoints['/settings'].notifications.enabled -ne $false) { throw 'Notifications must remain disabled' }
    $workerQueues = @($endpoints['/worker-health'].queues)
    $reportedQueues = @($workerQueues | ForEach-Object { [string]$_.name } | Sort-Object)
    if ($workerQueues.Count -ne $script:Queues.Count -or (@(Compare-Object $reportedQueues $expectedQueues).Count -gt 0) -or
        @($workerQueues | Where-Object { $_.active_workers -lt 1 -or $_.stale_workers -gt 0 -or $_.queue_depth -ne 0 -or $_.running_tasks -ne 0 }).Count -gt 0) {
        throw 'Live worker-health queue coverage or quiescence is incomplete'
    }
    $updater = Test-UpdaterDisabled
    $database = Get-DatabaseInventory $Project
    if ($database.head -notmatch '^[a-z0-9]{8,20}$' -or $database.table_count -lt 1 -or
        -not $database.row_counts.Contains('alembic_version') -or $database.row_counts['alembic_version'] -ne 1) {
        throw 'Live database head or table inventory is invalid'
    }
    $baseline = $true
    foreach ($table in $database.row_counts.Keys) {
        $expected = if ($table -in @('alembic_version','workspace_identity')) { 1 } else { 0 }
        if ($database.row_counts[$table] -ne $expected) { $baseline = $false }
    }
    $queues = Get-QueueLengths $Project
    if (@($queues.Values | Where-Object { $_ -ne 0 }).Count -gt 0) { throw 'Live queues are not quiescent' }
    $public = Get-AccessStatus "https://$PublicHost/"
    return @{checks=$checks; live_sha=$endpoints['/__deployment'].commit; endpoints=@($endpoints.Keys);
             updater=$updater; database=$database; database_mode=$(if ($baseline) {'baseline'} else {'data-bearing'});
             queues=$queues; public=$public}
}

function Get-ImageForSha {
    param([string]$Commit, [string]$ReleasePath, [switch]$NoBuild)
    $tag = "mjobs-micro:sha-$Commit"
    $inspect = & docker.exe image inspect $tag --format '{{.Id}}|{{index .Config.Labels "org.opencontainers.image.revision"}}' 2>$null
    if ($LASTEXITCODE -eq 0) {
        $parts = [string]$inspect -split '\|',2
        if ($parts.Count -ne 2 -or $parts[1] -ne $Commit) { throw 'Existing SHA-tagged image has no matching revision label; refusing silent rebuild' }
        return @{tag=$tag; image_id=$parts[0]}
    }
    if ($NoBuild) { throw 'Exact-SHA image is absent or lacks its immutable revision label' }
    $imageArchive = Join-Path (Join-Path $BaseDir 'images') "$Commit.tar"
    if (Test-Path -LiteralPath $imageArchive) {
        [void](Invoke-Native 'docker.exe' @('load','-i',$imageArchive))
        $loaded = Invoke-Native 'docker.exe' @('image','inspect',$tag,'--format','{{.Id}}|{{index .Config.Labels "org.opencontainers.image.revision"}}')
        $loadedParts = [string]$loaded[0] -split '\|',2
        if ($loadedParts.Count -ne 2 -or $loadedParts[1] -ne $Commit) { throw 'Loaded image does not bind to exact source SHA' }
        return @{tag=$tag; image_id=$loadedParts[0]; source='archive'}
    }
    $dockerfile = Join-Path $ReleasePath 'infra\docker\Dockerfile'
    [void](Invoke-Native 'docker.exe' @('build','--label',"org.opencontainers.image.revision=$Commit",'-t',$tag,'-f',$dockerfile,$ReleasePath))
    $inspect = Invoke-Native 'docker.exe' @('image','inspect',$tag,'--format','{{.Id}}|{{index .Config.Labels "org.opencontainers.image.revision"}}')
    $parts = [string]$inspect[0] -split '\|',2
    if ($parts.Count -ne 2 -or $parts[1] -ne $Commit) { throw 'Built image does not bind to exact source SHA' }
    return @{tag=$tag; image_id=$parts[0]}
}

function Stage-Release {
    param([string]$Commit)
    if (-not (Test-Path -LiteralPath $EnvSource -PathType Leaf)) { throw 'Protected environment file is missing' }
    Assert-PrivateAcl -Path $EnvSource
    $repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))
    $resolved = (Invoke-Native 'git.exe' @('-C',$repoRoot,'rev-parse',"$Commit^{commit}"))[0].Trim()
    if ($resolved -ne $Commit) { throw 'Git did not resolve the requested full commit' }
    $releasePath = Join-Path $ReleaseRoot $Commit
    if (Test-Path -LiteralPath $releasePath) { throw 'Release directory already exists; refusing overwrite' }
    New-Item -ItemType Directory -Path $ReleaseRoot -Force | Out-Null
    Set-PrivateAcl -Path $ReleaseRoot -Directory
    New-Item -ItemType Directory -Path $releasePath | Out-Null
    Set-PrivateAcl -Path $releasePath -Directory
    $tarPath = Join-Path $releasePath 'source.tar'
    [void](Invoke-Native 'git.exe' @('-C',$repoRoot,'archive','--format=tar','-o',$tarPath,$Commit))
    [void](Invoke-Native 'tar.exe' @('-xf',$tarPath,'-C',$releasePath))
    Remove-Item -LiteralPath $tarPath -Force
    if ((Test-Path -LiteralPath (Join-Path $releasePath '.env')) -or
        (Test-Path -LiteralPath (Join-Path $releasePath 'compose.micro.yml'))) {
        throw 'Release source contains a protected or conflicting root-level deployment file'
    }
    $composeOverlay = Join-Path $releasePath 'infra\deploy\windows\compose.micro.yml'
    $expectedOverlay = (Invoke-Native 'git.exe' @('-C',$repoRoot,'rev-parse',"$Commit`:infra/deploy/windows/compose.micro.yml"))[0].Trim()
    $actualOverlay = (Invoke-Native 'git.exe' @('-C',$repoRoot,'hash-object',$composeOverlay))[0].Trim()
    if ($expectedOverlay -ne $actualOverlay) { throw 'Staged production overlay differs from requested SHA' }
    $overlaySourceHash = (Get-FileHash -LiteralPath $composeOverlay -Algorithm SHA256).Hash.ToLowerInvariant()
    Copy-Item -LiteralPath $composeOverlay -Destination (Join-Path $releasePath 'compose.micro.yml')
    $sourceEnvHash = (Get-FileHash -LiteralPath $EnvSource -Algorithm SHA256).Hash.ToLowerInvariant()
    Copy-Item -LiteralPath $EnvSource -Destination (Join-Path $releasePath '.env')
    Set-PrivateAcl -Path (Join-Path $releasePath '.env')
    $stagedEnvHash = (Get-FileHash -LiteralPath (Join-Path $releasePath '.env') -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($stagedEnvHash -ne $sourceEnvHash) { throw 'Protected environment copy hash mismatch' }
    $expected = (Invoke-Native 'git.exe' @('-C',$repoRoot,'rev-parse',"$Commit`:compose.yml"))[0].Trim()
    $actual = (Invoke-Native 'git.exe' @('-C',$repoRoot,'hash-object',(Join-Path $releasePath 'compose.yml')))[0].Trim()
    if ($expected -ne $actual) { throw 'Staged compose.yml blob differs from requested SHA' }
    $overlayHash = (Get-FileHash -LiteralPath (Join-Path $releasePath 'compose.micro.yml') -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($overlayHash -ne $overlaySourceHash) { throw 'Staged production overlay hash differs from source' }
    return @{path=$releasePath; compose_blob=$actual; overlay_sha256=$overlayHash; env_sha256=$stagedEnvHash; sha=$Commit}
}

function Get-ComposeFiles([string]$ReleasePath) {
    return @((Join-Path $ReleasePath 'compose.yml'),(Join-Path $ReleasePath 'compose.micro.yml'))
}

function Invoke-DeploySha {
    if ($Project -ne 'mjobs-micro') { throw 'Deployment project must be mjobs-micro' }
    Test-DeploymentRateLimit
    if (-not (Test-Path -LiteralPath $ArchiveRoot)) { New-Item -ItemType Directory -Path $ArchiveRoot -Force | Out-Null; Set-PrivateAcl -Path $ArchiveRoot -Directory }
    else { Assert-PrivateAcl -Path $ArchiveRoot -Directory }
    $staged = Stage-Release $Sha
    $script:Evidence.steps.staging = @{sha=$staged.sha; compose_blob=$staged.compose_blob; overlay_sha256=$staged.overlay_sha256}
    $script:Evidence.steps.env_sha256 = $staged.env_sha256
    $releasePath = $staged.path
    $envPath = Join-Path $releasePath '.env'
    $vars = @{}
    foreach ($line in Get-Content -LiteralPath $envPath) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$') { $vars[$Matches[1]] = $Matches[2].Trim('"').Trim("'") }
    }
    $publicHost = Assert-TargetEnvironment $vars $Sha $Port
    $image = Get-ImageForSha $Sha $releasePath
    $preflight = Get-Preflight $Sha "http://127.0.0.1:$Port" $publicHost
    $backup = Find-BackupArchive $ArchiveRoot
    $backupProof = Verify-BackupAndRestoreProof $backup $releasePath
    if ($preflight.database_mode -eq 'data-bearing') {
        $proof = ConvertFrom-JsonMap (Get-Content (Join-Path $ArchiveRoot 'restore-proof.json') -Raw)
        if ($proof.database_mode -ne 'data-bearing' -or $proof.target_sha -ne $Sha -or
            $proof.restore_result -ne 'PASS' -or $proof.migration_rehearsal -ne 'PASS' -or
            $proof.lossy_migration_rehearsal -ne 'PASS') {
            throw 'Data-bearing DB requires matching restore and lossy-migration rehearsal evidence'
        }
    }
    $script:Evidence.steps.preflight = $preflight
    $script:Evidence.steps.image = $image
    $script:Evidence.steps.backup = $backupProof
    $before = Get-DatabaseInventory $Project
    $oldWriterIds = Get-WriterContainerIds $Project
    $statefulBefore = Get-StatefulContainerIds
    $script:Evidence.steps.stateful_before = $statefulBefore
    $oldSha = $preflight.live_sha
    $oldRelease = Join-Path $ReleaseRoot $oldSha
    if (-not (Test-Path -LiteralPath $oldRelease) -or -not (Test-Path -LiteralPath (Join-Path $oldRelease '.env'))) {
        throw 'Verified old release and protected environment are required before stopping writers'
    }
    Assert-PrivateAcl -Path (Join-Path $oldRelease '.env')
    Assert-PrivateAcl -Path $oldRelease -Directory
    $repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))
    foreach ($relative in @('compose.yml','infra/deploy/windows/compose.micro.yml')) {
        $expectedBlob = (Invoke-Native 'git.exe' @('-C',$repoRoot,'rev-parse',"$oldSha`:$relative"))[0].Trim()
        $releaseFile = if ($relative -eq 'compose.yml') { Join-Path $oldRelease 'compose.yml' } else { Join-Path $oldRelease 'compose.micro.yml' }
        $actualBlob = (Invoke-Native 'git.exe' @('-C',$repoRoot,'hash-object',$releaseFile))[0].Trim()
        if ($expectedBlob -ne $actualBlob) { throw 'Old release compose source does not match its deployment SHA' }
    }
    $oldEnvValues = @{}
    foreach ($line in Get-Content -LiteralPath (Join-Path $oldRelease '.env')) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$') { $oldEnvValues[$Matches[1]] = $Matches[2].Trim('"').Trim("'") }
    }
    if ($oldEnvValues.MJOBS_DEPLOY_SHA -ne $oldSha -or $oldEnvValues.MJOBS_IMAGE -ne "mjobs-micro:sha-$oldSha") {
        throw 'Old protected release environment does not bind to the running SHA'
    }
    [void](Invoke-Native 'docker.exe' @('image','inspect',"mjobs-micro:sha-$oldSha"))
    $archive = Join-Path $ArchiveRoot ("deploy-" + [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss') + '-' + $oldSha.Substring(0,8))
    if (Test-Path $archive) { throw 'Guarded migration archive destination exists' }
    $files = Get-ComposeFiles $releasePath
    $composeEnv = @{MJOBS_IMAGE=$image.tag; MJOBS_DEPLOY_SHA=$Sha; MJOBS_PORT=[string]$Port;
                    MJOBS_OPERATION_MODE='PERSONAL'; MJOBS_COMPOSE_MOCK='0';
                    MJOBS_PUBLIC_HOST=$publicHost; MJOBS_NOTIFICATIONS_ENABLED='0';
                    COMPOSE_FILE=((Get-ComposeFiles $releasePath) -join ';'); COMPOSE_ENV_FILES=$envPath}
    $priorEnv = @{}
    foreach ($name in $composeEnv.Keys) { $priorEnv[$name] = [Environment]::GetEnvironmentVariable($name,'Process') }
    foreach ($entry in $composeEnv.GetEnumerator()) { [Environment]::SetEnvironmentVariable($entry.Key,$entry.Value,'Process') }
    try {
        $services = Invoke-Compose $releasePath $Project $envPath $files @('ps','--all','--services')
        if (Ensure-MigrateContainer $releasePath $Project $envPath $files $services) {
            $script:Evidence.steps.migrate_container = 'created_stopped'
        } else { $script:Evidence.steps.migrate_container = 'already_present' }
        Write-DeploymentState $Sha -AttemptUtc ([DateTime]::UtcNow.ToString('o'))
        [void](Invoke-Compose $releasePath $Project $envPath $files (@('stop') + $script:Writers))
        $python = Get-PythonExecutable
        [void](Invoke-Native $python @('-m','cli.guarded_migration','--project',$Project,'--archive',$archive) -WorkingDirectory $releasePath)
        if (-not (Test-Path (Join-Path $archive 'manifest.json'))) { throw 'Guarded migration did not retain its archive' }
        [void](Invoke-Native $python @('-m','cli.local_backup','verify','--archive',$archive) -WorkingDirectory $releasePath)
        [void](Invoke-Compose $releasePath $Project $envPath $files (@('up','-d','--no-build','--no-deps','--wait','--wait-timeout','150') + $script:Services))
        $verified = Get-Preflight $Sha "http://127.0.0.1:$Port" $publicHost
        if ($verified.live_sha -ne $Sha) { throw 'Post-deploy endpoint reports the wrong SHA' }
        if ((Get-HttpStatus "http://127.0.0.1:$Port/") -ne 200) { throw 'SPA root did not return HTTP 200' }
        Assert-AppContainerHealth $Project
        Assert-StatefulContainersUnchanged $statefulBefore
        $script:Evidence.steps.stateful_after = Get-StatefulContainerIds
        $script:Evidence.steps.post_deploy = $verified
        $script:Evidence.result = 'PASS'
        Write-DeploymentState $Sha -AttemptUtc ([DateTime]::UtcNow.ToString('o')) -SuccessUtc ([DateTime]::UtcNow.ToString('o'))
        return
    } catch {
        $script:Evidence.failure = $_.Exception.Message
        $rollbackArchive = if (Test-Path (Join-Path $archive 'manifest.json')) { $archive } else { $backup }
        try { Invoke-AutomaticRollback -ProjectName $Project -OldSha $oldSha -OldRelease $oldRelease -EnvFile $envPath -ComposeFiles $files -Archive $rollbackArchive -OldHead $before.head -PublicHost $publicHost -OldWriterIds $oldWriterIds -RestoreRelease $releasePath -RestoreImage $image.tag }
        catch { $script:Evidence.rollback = 'FAILED'; $script:Evidence.rollback_error = $_.Exception.Message; throw 'Deployment failed and automatic rollback failed; inspect protected evidence' }
        throw
    } finally {
        foreach ($name in $composeEnv.Keys) { [Environment]::SetEnvironmentVariable($name,$priorEnv[$name],'Process') }
    }
}

function Invoke-AutomaticRollback {
    param([string]$ProjectName,[string]$OldSha,[string]$OldRelease,[string]$EnvFile,[string[]]$ComposeFiles,
          [string]$Archive,[string]$OldHead,[string]$PublicHost,[string[]]$OldWriterIds,
          [string]$RestoreRelease,[string]$RestoreImage)
    $current = Get-DatabaseInventory $ProjectName
    if ($current.head -eq $OldHead) {
        $existing = @()
        foreach ($id in $OldWriterIds) {
            $probe = & docker.exe inspect --format '{{.State.Status}}' $id 2>$null
            if ($LASTEXITCODE -eq 0) { $existing += $id }
        }
        if ($existing.Count -eq $OldWriterIds.Count -and $existing.Count -gt 0) {
            [void](Invoke-Native 'docker.exe' (@('start') + $existing))
        } elseif (Test-Path -LiteralPath $OldRelease) {
            $oldEnv = Join-Path $OldRelease '.env'
            $oldFiles = @((Join-Path $OldRelease 'compose.yml'),(Join-Path $OldRelease 'compose.micro.yml'))
            $oldSettings = @{MJOBS_IMAGE="mjobs-micro:sha-$OldSha";MJOBS_DEPLOY_SHA=$OldSha;
                             MJOBS_PORT=[string]$Port;MJOBS_OPERATION_MODE='PERSONAL';
                             MJOBS_COMPOSE_MOCK='0';MJOBS_NOTIFICATIONS_ENABLED='0'}
            [void](Invoke-Compose $OldRelease $ProjectName $oldEnv $oldFiles (@('up','-d','--no-build','--no-deps','--wait','--wait-timeout','150') + $script:Services) -Environment $oldSettings)
        } else { throw 'R1 could not restart old containers and old release is unavailable' }
        Assert-RollbackHealth $ProjectName $OldSha $OldHead "http://127.0.0.1:$Port"
        $script:Evidence.rollback = 'R1_PASS'
        return
    }
    $rollbackEnv = Join-Path $OldRelease '.env'
    $rollbackOverlay = Join-Path $ArchiveRoot 'override.rollback-prod.yml'
    if (-not (Test-Path $rollbackEnv) -or -not (Test-Path $rollbackOverlay)) { throw 'R2 rollback release or validated override is missing' }
    Assert-PrivateAcl -Path $rollbackEnv
    Assert-PrivateAcl -Path $rollbackOverlay
    $expectedOverlayHash = '4dea643dc4bad090201fad2903a0ca4cc3d0c58234d13e9ddc65a02c69547203'
    if ((Get-FileHash $rollbackOverlay -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expectedOverlayHash) { throw 'R2 rollback override hash mismatch' }
    if ($Port -ne 18801) { throw 'Validated R2 override only supports the production port 18801' }
    [void](Invoke-Compose $RestoreRelease $ProjectName (Join-Path $RestoreRelease '.env') (Get-ComposeFiles $RestoreRelease) (@('stop') + $script:Writers))
    $rbProject = 'mjobs-micro-rb'
    $rbPort = $Port
    $python = Get-PythonExecutable
    $restoreFiles = @((Join-Path $RestoreRelease 'compose.yml'),(Join-Path $RestoreRelease 'compose.micro.yml'),$rollbackOverlay)
    $restoreEnv = @{COMPOSE_FILE=($restoreFiles -join ';');COMPOSE_ENV_FILES=(Join-Path $RestoreRelease '.env');
                    MJOBS_IMAGE=$RestoreImage;MJOBS_DEPLOY_SHA=$OldSha;MJOBS_PORT=[string]$rbPort;
                    MJOBS_OPERATION_MODE='PERSONAL';MJOBS_COMPOSE_MOCK='0';MJOBS_NOTIFICATIONS_ENABLED='0'}
    [void](Invoke-Native $python @('-m','cli.local_backup','restore','--archive',$Archive,'--target-project',$rbProject,
        '--port',[string]$rbPort,'--image',$RestoreImage,'--leave-stopped') -WorkingDirectory $RestoreRelease -Environment $restoreEnv)
    $oldFiles = @((Join-Path $OldRelease 'compose.yml'),(Join-Path $OldRelease 'compose.micro.yml'),$rollbackOverlay)
    $oldSettings = @{MJOBS_IMAGE="mjobs-micro:sha-$OldSha";MJOBS_DEPLOY_SHA=$OldSha;MJOBS_PORT=[string]$rbPort;
                     MJOBS_OPERATION_MODE='PERSONAL';MJOBS_COMPOSE_MOCK='0';MJOBS_NOTIFICATIONS_ENABLED='0'}
    [void](Invoke-Compose $OldRelease $rbProject $rollbackEnv $oldFiles (@('up','-d','--no-build','--no-deps','--wait','--wait-timeout','150') + $script:Services) -Environment $oldSettings)
    Assert-RollbackHealth $rbProject $OldSha $OldHead "http://127.0.0.1:$rbPort"
    $script:Evidence.rollback = 'R2_PASS'
}

function Invoke-DryRun {
    $repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))
    $check = (Invoke-Native 'git.exe' @('-C',$repoRoot,'rev-parse',"$Sha^{commit}"))[0].Trim()
    if ($check -ne $Sha) { throw 'Git did not resolve requested SHA' }
    Test-DeploymentRateLimit
    Assert-PrivateAcl -Path $EnvSource
    $vars = @{}
    foreach ($line in Get-Content -LiteralPath $EnvSource) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$') { $vars[$Matches[1]] = $Matches[2].Trim('"').Trim("'") }
    }
    $publicHost = Assert-TargetEnvironment $vars $Sha $Port
    $preflight = Get-Preflight $Sha "http://127.0.0.1:$Port" $publicHost
    $image = Get-ImageForSha $Sha '' -NoBuild
    $script:Evidence.result = 'PLAN_ONLY'
    $script:Evidence.steps.preflight = $preflight
    $script:Evidence.steps.image = $image
    $script:Evidence.steps.plan = @('private release staging','exact-SHA image build/load',
        'stopped migration identity','guarded migration','explicit no-deps app start',
        'health checks and automatic R1/R2 rollback')
}

function Write-Evidence {
    $script:Evidence.finished_utc = [DateTime]::UtcNow.ToString('o')
    $reportDir = Join-Path $BaseDir 'reports'
    New-Item -ItemType Directory -Path $reportDir -Force | Out-Null
    Set-PrivateAcl -Path $reportDir -Directory
    $path = Join-Path $reportDir ("deploy-$Sha-" + [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss') + '.json')
    $script:Evidence | ConvertTo-Json -Depth 16 | Set-Content -LiteralPath $path -Encoding utf8
    Set-PrivateAcl -Path $path
}

if ($MyInvocation.InvocationName -ne '.') {
    try {
        if ($DryRun) {
            Invoke-DryRun
            $script:Evidence.finished_utc = [DateTime]::UtcNow.ToString('o')
            $script:Evidence | ConvertTo-Json -Depth 16
        } else { Invoke-DeploySha }
    } catch {
        $script:Evidence.result = 'FAIL'
        $script:Evidence.failure = $_.Exception.Message
        Write-Error 'Deploy operation refused or failed; inspect the owner-only evidence report.'
        exit 1
    } finally {
        if (-not $DryRun) { Write-Evidence }
    }
}
