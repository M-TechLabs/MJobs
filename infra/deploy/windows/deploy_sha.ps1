#Requires -Version 7.3
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][ValidatePattern('^[0-9a-f]{40}$')][string]$Sha,
    [ValidatePattern('^[a-z0-9][a-z0-9_-]{0,62}$')][string]$Project = 'mjobs-micro',
    [ValidateRange(1024,65535)][int]$Port = 18801,
    [Parameter(Mandatory=$true)][string]$ReleaseRoot,
    [Parameter(Mandatory=$true)][string]$BaseDir,
    [Parameter(Mandatory=$true)][string]$ArchiveRoot,
    [Parameter(Mandatory=$true)][string]$EnvSource,
    [Parameter(Mandatory=$true)][string]$PythonExe,
    [switch]$DryRun,
    [switch]$Rehearsal,
    [ValidateSet('none','after_start')][string]$RehearsalFaultInject='none'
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

function ConvertTo-UtcDateTimeOffset {
    param([Parameter(Mandatory=$true)]$Value)
    if ($Value -is [DateTimeOffset]) { return $Value.ToUniversalTime() }
    if ($Value -is [DateTime]) {
        if ($Value.Kind -eq [DateTimeKind]::Utc) { return [DateTimeOffset]::new($Value) }
        if ($Value.Kind -eq [DateTimeKind]::Local) { return ([DateTimeOffset]$Value).ToUniversalTime() }
        throw 'Timestamp has no explicit timezone'
    }
    $parsed = [DateTimeOffset]::MinValue
    if (-not [DateTimeOffset]::TryParse([string]$Value,[Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::RoundtripKind,[ref]$parsed)) { throw 'Timestamp is invalid' }
    return $parsed.ToUniversalTime()
}

function Protect-FailureMessage {
    param([string]$Message)
    if ([string]::IsNullOrWhiteSpace($Message)) { return 'Operation failed without a diagnostic message' }
    $safe = $Message -replace '(?i)(password|passwd|secret|token|api[_-]?key|credential)(\s*[:=]\s*)[^\s;,]+', '$1$2[REDACTED]'
    $safe = $safe -replace '(?i)([?&](?:code|token|key|secret|state)=)[^&\s]+', '$1[REDACTED]'
    if ($safe.Length -gt 500) { $safe = $safe.Substring(0,500) }
    return $safe
}

function Parse-IcaclsAcl {
    param([string[]]$Lines, [string]$Path, [string]$Principal=$script:Owner, [switch]$Directory)
    # icacls puts its first ACE on the path line; strip that exact prefix before parsing.
    $entries = @()
    for ($index = 0; $index -lt @($Lines).Count; $index++) {
        $line = [string]$Lines[$index]
        if ($index -eq 0 -and $Path -and $line.StartsWith($Path, [StringComparison]::OrdinalIgnoreCase)) {
            $line = $line.Substring($Path.Length)
        }
        $match = [regex]::Match($line, '^\s*(?<identity>[^:]+):(?<rights>(?:\([A-Z,]+\))+)\s*$')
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
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw 'Protected path cannot be a link or reparse point' }
    $Path = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $Path).Path)
    $grant = if ($Directory) { "$script:Owner`:(OI)(CI)F" } else { "$script:Owner`:(F)" }
    [void](Invoke-Native 'icacls.exe' @($Path, '/reset'))
    [void](Invoke-Native 'icacls.exe' @($Path, '/inheritance:r', '/grant:r', $grant))
    $acl = Invoke-Native 'icacls.exe' @($Path)
    if (-not (Parse-IcaclsAcl -Lines $acl -Path $Path -Directory:$Directory)) { throw 'Owner-only ACL verification failed' }
}

function Assert-PrivateAcl {
    param([string]$Path, [switch]$Directory)
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { throw 'Protected path cannot be a link or reparse point' }
    $Path = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $Path).Path)
    $acl = Invoke-Native 'icacls.exe' @($Path)
    if (-not (Parse-IcaclsAcl -Lines $acl -Path $Path -Directory:$Directory)) { throw 'Protected path ACL is not Dylan-only' }
}

function Ensure-PrivateDirectory {
    param([Parameter(Mandatory=$true)][string]$Path)
    if (Test-Path -LiteralPath $Path) {
        $item = Get-Item -LiteralPath $Path -Force
        if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Protected directory cannot be a file or link' }
        Assert-PrivateAcl -Path $Path -Directory
        return
    }
    New-Item -ItemType Directory -Path $Path -Force | Out-Null
    Set-PrivateAcl -Path $Path -Directory
}

function Assert-DeploymentTarget {
    param([string]$ProjectName, [int]$TargetPort)
    if ($ProjectName -notmatch '^[a-z0-9][a-z0-9_-]{0,62}$') { throw 'Compose project name is invalid' }
    if ($ProjectName -eq 'mjobs-micro') {
        if ($TargetPort -ne 18801) { throw 'The live project is fixed to port 18801' }
        return 'live'
    }
    if ($ProjectName.StartsWith('mjobs-micro', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'A rehearsal project must never use an mjobs-micro project name'
    }
    if ($ProjectName -eq 'mjobs-deploy-rehearsal' -and $TargetPort -eq 18901) { return 'rehearsal' }
    throw 'Only the protected live target or the isolated mjobs-deploy-rehearsal target is accepted'
}

function Assert-RehearsalControls {
    $targetMode = Assert-DeploymentTarget $Project $Port
    if ($Rehearsal -and $targetMode -ne 'rehearsal') {
        throw '-Rehearsal is accepted only for mjobs-deploy-rehearsal on port 18901'
    }
    if ($RehearsalFaultInject -ne 'none' -and (-not $Rehearsal -or $targetMode -ne 'rehearsal')) {
        throw 'Fault injection is accepted only with -Rehearsal on the isolated rehearsal target'
    }
    return $targetMode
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
    param([int]$StatusCode, [string]$Location, [string]$PublicHost)
    if ($StatusCode -ne 302 -or [string]::IsNullOrWhiteSpace($Location)) { return $false }
    if (-not (Test-PublicDnsName $PublicHost)) { return $false }
    try { $uri = [Uri]$Location } catch { return $false }
    return ($uri.Scheme -eq 'https' -and [string]::IsNullOrEmpty($uri.UserInfo) -and $uri.Port -eq 443 -and
        $uri.DnsSafeHost -match '(^|\.)[a-z0-9-]+\.cloudflareaccess\.com$' -and
        [string]::Equals($uri.AbsolutePath, "/cdn-cgi/access/login/$PublicHost", [StringComparison]::OrdinalIgnoreCase))
}

function Test-PublicDnsName {
    param([string]$Name)
    if ([string]::IsNullOrWhiteSpace($Name) -or $Name.Length -gt 253) { return $false }
    return $Name -match '^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$'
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
        $expectedHost = ([Uri]$Url).DnsSafeHost
        if (-not (Test-AccessRedirect $status $location $expectedHost)) { throw 'Public URL is not a matching Cloudflare Access 302' }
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

function Get-DatabaseSnapshot {
    param([string]$ProjectName,[string]$WorkingDirectory)
    $inventory = Get-DatabaseInventory $ProjectName
    $python = Get-PythonExecutable
    $lines = Invoke-Native $python @('-m','cli.database_fingerprint','--project',$ProjectName) -WorkingDirectory $WorkingDirectory
    if ($lines.Count -ne 1 -or $lines[0] -notmatch '^[0-9a-f]{64}$') { throw 'Database data fingerprint is invalid' }
    $inventory.data_sha256 = $lines[0]
    return $inventory
}

function Test-DatabaseSnapshotEqual {
    param([hashtable]$Left,[hashtable]$Right)
    if ($null -eq $Left -or $null -eq $Right -or $Left.head -ne $Right.head -or
        $Left.table_count -ne $Right.table_count -or $Left.data_sha256 -ne $Right.data_sha256) { return $false }
    if ($Left.row_counts.Count -ne $Right.row_counts.Count) { return $false }
    foreach ($table in $Left.row_counts.Keys) {
        if (-not $Right.row_counts.Contains($table) -or $Left.row_counts[$table] -ne $Right.row_counts[$table]) { return $false }
    }
    return $true
}

function Get-TargetMigrationHead {
    param([string]$Commit,[string]$SourcePath=$null)
    $python = Get-PythonExecutable
    if ($SourcePath) {
        $lines = Invoke-Native $python @('-m','cli.target_migration_head','--source',$SourcePath) -WorkingDirectory $SourcePath
    } else {
        $repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))
        $lines = Invoke-Native $python @('-m','cli.target_migration_head','--repo',$repoRoot,'--sha',$Commit) -WorkingDirectory $repoRoot
    }
    if ($lines.Count -ne 1 -or $lines[0] -notmatch '^[A-Za-z0-9_-]{1,64}$') { throw 'Target Alembic head is invalid or ambiguous' }
    return $lines[0]
}

function Get-MigrationPlan {
    param([string]$LiveHead,[string]$TargetHead)
    if (-not $LiveHead -or -not $TargetHead) { throw 'Live and target migration heads are required' }
    if ($LiveHead -eq $TargetHead) { return 'no_migration' }
    return 'guarded_migration'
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
    if (-not (Test-PublicDnsName ([string]$Variables.MJOBS_PUBLIC_HOST))) { throw 'MJOBS_PUBLIC_HOST is not a valid DNS name' }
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
    param([string]$ProjectName=$Project)
    $facts = @{}
    foreach ($name in @("$ProjectName-postgres-1","$ProjectName-redis-1")) {
        $inspect = Invoke-Native 'docker.exe' @('inspect','--format','{{.Id}}|{{.State.Status}}|{{.RestartCount}}',$name)
        if ($inspect.Count -ne 1) { throw "Stateful container inspection failed: $name" }
        $parts = $inspect[0] -split '\|',3
        if ($parts.Count -ne 3 -or $parts[1] -ne 'running') { throw "Stateful service is not running: $name" }
        $facts[$name] = @{id=$parts[0]; restart_count=[int]$parts[2]}
    }
    $tunnelName = "$ProjectName-cloudflared"
    if (Test-ContainerPresent $tunnelName) {
        $inspect = Invoke-Native 'docker.exe' @('inspect','--format','{{.Id}}|{{.State.Status}}|{{.RestartCount}}',$tunnelName)
        if ($inspect.Count -ne 1) { throw "Optional tunnel inspection failed: $tunnelName" }
        $parts = $inspect[0] -split '\|',3
        if ($parts.Count -ne 3 -or $parts[1] -ne 'running') { throw "Optional tunnel is not running: $tunnelName" }
        $facts[$tunnelName] = @{id=$parts[0]; restart_count=[int]$parts[2]}
    }
    return $facts
}

function Test-ContainerPresent {
    param([string]$Name)
    $null = & docker.exe inspect $Name 2>$null
    return ($LASTEXITCODE -eq 0)
}

function Assert-AppContainerHealth {
    param([string]$ProjectName)
    foreach ($service in $script:Services) {
        $name = "$ProjectName-$service-1"
        $lines = Invoke-Native 'docker.exe' @('inspect','--format','{{.State.Status}}|{{.State.ExitCode}}|{{.RestartCount}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}',$name)
        if ($lines.Count -ne 1) { throw "Application container inspection failed: $service" }
        $parts = $lines[0] -split '\|',4
        if ($service -eq 'migrate') {
            if ($parts[0] -notin @('created','exited') -or ($parts[0] -eq 'exited' -and $parts[1] -ne '0')) {
                throw 'Migration container is neither safely created nor successfully exited'
            }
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
    param([string]$ProjectName, [string]$ExpectedSha, [string]$ExpectedHead, [string]$Url,
          [string]$FingerprintSourcePath,[hashtable]$ExpectedSnapshot)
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
    $database = Get-DatabaseSnapshot $ProjectName $FingerprintSourcePath
    if ($database.head -ne $ExpectedHead -or
        ($ExpectedSnapshot -and -not (Test-DatabaseSnapshotEqual $database $ExpectedSnapshot))) {
        throw 'Rollback database snapshot verification failed'
    }
}

function Get-PostDeployVerification {
    param([string]$TargetSha,[string]$TargetHead,[string]$Url,
          [hashtable]$PostMigrationBaseline,[hashtable]$StatefulBefore,[string]$WorkingDirectory)
    $endpoints = [ordered]@{}
    foreach ($path in @('/__deployment','/ready','/health','/settings','/worker-health')) {
        $response = Invoke-HttpJson ($Url.TrimEnd('/') + $path)
        if ($response.status -ne 200) { throw "Post-deploy local endpoint failed: $path" }
        $endpoints[$path] = $response.body
    }
    if ($endpoints['/__deployment'].commit -ne $TargetSha -or
        $endpoints['/__deployment'].operation_mode -ne 'PERSONAL') { throw 'Post-deploy source SHA or operation mode is wrong' }
    if ($endpoints['/ready'].status -ne 'ready' -or $endpoints['/ready'].checks.schema -ne $true) { throw 'Post-deploy readiness or schema is not ready' }
    foreach ($path in @('/health','/settings')) {
        if ($endpoints[$path].external_submission_enabled -ne $false) { throw 'External submission must remain disabled after deployment' }
    }
    if ($endpoints['/settings'].notifications.enabled -ne $false) { throw 'Notifications must remain disabled after deployment' }
    $workerQueues = @($endpoints['/worker-health'].queues)
    $expectedQueues = @($script:Queues | Sort-Object)
    $reportedQueues = @($workerQueues | ForEach-Object { [string]$_.name } | Sort-Object)
    if ($workerQueues.Count -ne $expectedQueues.Count -or (@(Compare-Object $reportedQueues $expectedQueues).Count -gt 0) -or
        @($workerQueues | Where-Object { $_.active_workers -lt 1 -or $_.stale_workers -gt 0 }).Count -gt 0) {
        throw 'Post-deploy worker health is incomplete'
    }
    $database = Get-DatabaseSnapshot $Project $WorkingDirectory
    if ($database.head -ne $TargetHead) { throw 'Post-deploy database head differs from the candidate migration head' }
    if (-not (Test-DatabaseSnapshotEqual $database $PostMigrationBaseline)) { throw 'Post-deploy database data changed during verification' }
    Assert-AppContainerHealth $Project
    Assert-StatefulContainersUnchanged $StatefulBefore
    if ((Get-HttpStatus ($Url.TrimEnd('/') + '/')) -ne 200) { throw 'SPA root did not return HTTP 200' }
    return @{live_sha=$endpoints['/__deployment'].commit; target_head=$TargetHead; local_endpoints=@($endpoints.Keys);
             worker_queues=$workerQueues; database=$database; stateful_after=(Get-StatefulContainerIds $Project)}
}

function Get-RollbackDecision {
    param([hashtable]$Current,[hashtable]$Before,[hashtable]$PostMigrationBaseline,
          [string]$TargetHead,[bool]$GuardedArchiveValid)
    if (Test-DatabaseSnapshotEqual $Current $Before) { return 'R1' }
    if ($Current.head -eq $TargetHead -and $GuardedArchiveValid -and $null -ne $PostMigrationBaseline -and
        (Test-DatabaseSnapshotEqual $Current $PostMigrationBaseline)) { return 'R2' }
    return 'MANUAL_REQUIRED_DATA_CHANGE'
}

function Get-ExistingContainerIds {
    param([string[]]$Ids)
    return ,@($Ids | Where-Object { Test-ContainerPresent $_ })
}

function Assert-RunningImageId {
    param([string]$ContainerName,[string]$ExpectedImageId)
    $image = Invoke-Native 'docker.exe' @('inspect','--format','{{.Image}}',$ContainerName)
    if ($image.Count -ne 1 -or $image[0] -ne $ExpectedImageId) { throw 'Rollback app container is not using the saved old image ID' }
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
    if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) { throw 'Explicit Python executable is unavailable' }
    return [IO.Path]::GetFullPath($PythonExe)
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
    $created = ConvertTo-UtcDateTimeOffset $manifest.created_at
    if (([DateTimeOffset]::UtcNow - $created).TotalHours -gt 24 -or $created -gt [DateTimeOffset]::UtcNow) {
        throw 'Database backup must be within 24 hours'
    }
    $python = Get-PythonExecutable
    $workingDirectory = $ReleasePath
    if (-not (Test-Path -LiteralPath $workingDirectory -PathType Container)) {
        $workingDirectory = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))
    }
    [void](Invoke-Native $python @('-m','cli.local_backup','verify','--archive',$Archive) -WorkingDirectory $workingDirectory)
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

function Assert-ExistingRelease {
    param([string]$Commit,[string]$ReleasePath,[string]$RepoRoot)
    if (-not (Test-Path -LiteralPath $ReleasePath -PathType Container)) { throw 'Verified prior release directory is missing' }
    Assert-PrivateAcl -Path $ReleasePath -Directory
    [void](Assert-ReleaseSourceTree $Commit $ReleasePath $RepoRoot)
    $envPath = Join-Path $ReleasePath '.env'
    Assert-PrivateAcl -Path $envPath
    $expectedOverlay = (Invoke-Native 'git.exe' @('-C',$RepoRoot,'rev-parse',"$Commit`:infra/deploy/windows/compose.micro.yml"))[0].Trim()
    if ((Get-GitBlobHash (Join-Path $ReleasePath 'compose.micro.yml')) -ne $expectedOverlay) {
        throw 'Prior release overlay does not match its deployment SHA'
    }
    $vars = @{}
    foreach ($line in Get-Content -LiteralPath $envPath) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$') { $vars[$Matches[1]] = $Matches[2].Trim('"').Trim("'") }
    }
    if ($vars.MJOBS_DEPLOY_SHA -ne $Commit -or $vars.MJOBS_IMAGE -ne "mjobs-micro:sha-$Commit") {
        throw 'Prior protected release environment does not bind to its deployment SHA'
    }
    return $vars
}

function Assert-DataBearingProof {
    param([string]$DatabaseMode,[string]$TargetSha,[string]$ProofPath)
    if ($DatabaseMode -eq 'baseline') { return 'baseline_restore_proof_only' }
    if ($DatabaseMode -ne 'data-bearing') { throw 'Database mode is unknown' }
    if (-not (Test-Path -LiteralPath $ProofPath -PathType Leaf)) { throw 'Data-bearing database rehearsal proof is missing' }
    Assert-PrivateAcl -Path $ProofPath
    $proof = ConvertFrom-JsonMap (Get-Content -LiteralPath $ProofPath -Raw)
    if ($proof.database_mode -ne 'data-bearing' -or $proof.target_sha -ne $TargetSha -or
        $proof.restore_result -ne 'PASS' -or $proof.migration_rehearsal -ne 'PASS' -or
        $proof.lossy_migration_rehearsal -ne 'PASS') {
        throw 'Data-bearing database requires matching restore and lossy-migration rehearsal evidence'
    }
    return 'data_bearing_restore_and_migration_proofs'
}

function Test-DeploymentRateLimit {
    if ($Rehearsal) { return 'bypassed_explicit_rehearsal' }
    $statePath = Join-Path $BaseDir ("deploy-state-$Project.json")
    if (-not (Test-Path -LiteralPath $statePath)) { return 'enforced_no_previous_attempt' }
    Assert-PrivateAcl -Path $statePath
    $state = ConvertFrom-JsonMap (Get-Content -LiteralPath $statePath -Raw)
    $timestamp = if ($state.last_attempt_utc) { $state.last_attempt_utc } else { $state.last_success_utc }
    if ($timestamp) {
        $last = ConvertTo-UtcDateTimeOffset $timestamp
        if (([DateTimeOffset]::UtcNow - $last).TotalHours -lt 6) { throw 'One deployment per six-hour window is enforced' }
    }
    return 'enforced'
}

function Invoke-RehearsalFaultInjection {
    if ($RehearsalFaultInject -eq 'none') { return }
    if (-not $Rehearsal -or (Assert-DeploymentTarget $Project $Port) -ne 'rehearsal') {
        throw 'Refusing fault injection outside the isolated rehearsal target'
    }
    $script:Evidence.fault_injected = @{name=$RehearsalFaultInject; at='after_app_start_before_verification'}
    throw "Controlled rehearsal fault injection: $RehearsalFaultInject"
}

function Write-DeploymentState {
    param([string]$Commit, [string]$AttemptUtc=$null, [string]$SuccessUtc=$null)
    Ensure-PrivateDirectory -Path $BaseDir
    $statePath = Join-Path $BaseDir ("deploy-state-$Project.json")
    $state = @{sha=$Commit}
    if ($AttemptUtc) { $state.last_attempt_utc = $AttemptUtc }
    if ($SuccessUtc) { $state.last_success_utc = $SuccessUtc }
    $temporary = Join-Path $BaseDir ('.deploy-state-' + [Guid]::NewGuid().ToString('N') + '.tmp')
    $state | ConvertTo-Json | Set-Content -LiteralPath $temporary -Encoding utf8
    Set-PrivateAcl -Path $temporary
    Move-Item -LiteralPath $temporary -Destination $statePath -Force
    Set-PrivateAcl -Path $statePath
}

function Enter-DeployLock {
    Ensure-PrivateDirectory -Path $BaseDir
    $path = Join-Path $BaseDir ("deploy-lock-$Project.lck")
    try {
        $create = [IO.File]::Open($path,[IO.FileMode]::CreateNew,[IO.FileAccess]::ReadWrite,[IO.FileShare]::ReadWrite)
        $create.Dispose()
    }
    catch { throw 'Another deploy operation is active or a protected stale lock needs operator review' }
    $stream = $null
    try {
        Set-PrivateAcl -Path $path
        $stream = [IO.File]::Open($path,[IO.FileMode]::Open,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
        $bytes = [Text.Encoding]::UTF8.GetBytes(([ordered]@{project=$Project;sha=$Sha;started_utc=[DateTime]::UtcNow.ToString('o')} | ConvertTo-Json -Compress))
        $stream.Write($bytes,0,$bytes.Length)
        $stream.Flush()
        return @{path=$path;stream=$stream}
    } catch {
        if ($stream) { $stream.Dispose() }
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
        throw
    }
}

function Exit-DeployLock {
    param([hashtable]$Lease)
    if (-not $Lease) { return }
    $root = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $BaseDir).Path).TrimEnd('\')
    $path = [IO.Path]::GetFullPath($Lease.path)
    if ([IO.Path]::GetDirectoryName($path) -ne $root -or [IO.Path]::GetFileName($path) -ne "deploy-lock-$Project.lck") {
        throw 'Refusing to remove an unexpected deploy lock path'
    }
    $Lease.stream.Dispose()
    Remove-Item -LiteralPath $path -Force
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
    $public = if ($Project -eq 'mjobs-micro') { Get-AccessStatus "https://$PublicHost/" } else { @{status='NOT_PROBED'; destination='isolated-rehearsal'} }
    return @{checks=$checks; live_sha=$endpoints['/__deployment'].commit; endpoints=@($endpoints.Keys);
             updater=$updater; database=$database; database_mode=$(if ($baseline) {'baseline'} else {'data-bearing'});
             queues=$queues; public=$public}
}

function Get-DockerImageIdentity {
    param([string]$Tag)
    $lines = & docker.exe image inspect $Tag --format '{{.Id}}|{{index .Config.Labels "org.opencontainers.image.revision"}}' 2>$null
    if ($LASTEXITCODE -ne 0) { return @{found=$false} }
    $lines = @($lines | ForEach-Object { [string]$_ })
    if ($lines.Count -ne 1) { throw 'Docker image identity response is invalid' }
    $parts = $lines[0] -split '\|',2
    if ($parts.Count -ne 2 -or $parts[0] -notmatch '^sha256:[0-9a-f]{64}$') { throw 'Docker image identity response is invalid' }
    return @{found=$true; image_id=$parts[0]; revision=$parts[1]}
}

function Get-ImageForSha {
    param([string]$Commit, [string]$ReleasePath, [switch]$NoBuild)
    $tag = "mjobs-micro:sha-$Commit"
    $identity = Get-DockerImageIdentity $tag
    if ($identity.found) {
        if ($identity.revision -ne $Commit) { throw 'Existing SHA-tagged image has no matching revision label; refusing silent rebuild' }
        return @{tag=$tag; image_id=$identity.image_id}
    }
    if ($NoBuild) { throw 'Exact-SHA image is absent or lacks its immutable revision label' }
    $imageArchive = Join-Path (Join-Path $BaseDir 'images') "$Commit.tar"
    if (Test-Path -LiteralPath $imageArchive) {
        [void](Invoke-Native 'docker.exe' @('load','-i',$imageArchive))
        $loaded = Get-DockerImageIdentity $tag
        if ($loaded.revision -ne $Commit) { throw 'Loaded image does not bind to exact source SHA' }
        return @{tag=$tag; image_id=$loaded.image_id; source='archive'}
    }
    $dockerfile = Join-Path $ReleasePath 'infra\docker\Dockerfile'
    [void](Invoke-Native 'docker.exe' @('build','--label',"org.opencontainers.image.revision=$Commit",'-t',$tag,'-f',$dockerfile,$ReleasePath))
    $inspect = Get-DockerImageIdentity $tag
    if ($inspect.revision -ne $Commit) { throw 'Built image does not bind to exact source SHA' }
    return @{tag=$tag; image_id=$inspect.image_id}
}

function Get-ImagePlan {
    param([string]$Commit)
    $tag = "mjobs-micro:sha-$Commit"
    $identity = Get-DockerImageIdentity $tag
    if ($identity.found) {
        if ($identity.revision -ne $Commit) { throw 'Existing SHA-tagged image has a mismatched revision label' }
        return @{tag=$tag; image_id=$identity.image_id; action='use_existing'}
    }
    $archive = Join-Path (Join-Path $BaseDir 'images') "$Commit.tar"
    if (Test-Path -LiteralPath $archive) {
        Assert-PrivateAcl -Path $archive
        return @{tag=$tag; action='would_load'; archive_name="$Commit.tar"}
    }
    return @{tag=$tag; action='would_build'; source_sha=$Commit}
}

function Get-GitBlobHash {
    param([string]$Path)
    $stream = [IO.File]::OpenRead($Path)
    $sha1 = [Security.Cryptography.SHA1]::Create()
    try {
        $prefix = [Text.Encoding]::ASCII.GetBytes("blob $($stream.Length)")
        $nul = [byte[]]@(0)
        [void]$sha1.TransformBlock($prefix,0,$prefix.Length,$prefix,0)
        [void]$sha1.TransformBlock($nul,0,1,$nul,0)
        $buffer = New-Object byte[] 65536
        while (($read = $stream.Read($buffer,0,$buffer.Length)) -gt 0) {
            [void]$sha1.TransformBlock($buffer,0,$read,$buffer,0)
        }
        [void]$sha1.TransformFinalBlock([byte[]]@(),0,0)
        return ([BitConverter]::ToString($sha1.Hash)).Replace('-','').ToLowerInvariant()
    } finally { $stream.Dispose(); $sha1.Dispose() }
}

function Assert-ReleaseSourceTree {
    param([string]$Commit,[string]$ReleasePath,[string]$RepoRoot)
    $root = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $ReleasePath).Path).TrimEnd('\')
    $rootPrefix = $root + '\'
    $manifestLines = Invoke-Native 'git.exe' @('-C',$RepoRoot,'ls-tree','-r','--full-tree',"--format=%(objectmode)|%(objectname)|%(path)",$Commit)
    $expectedPaths = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
    foreach ($manifestLine in $manifestLines) {
        $parts = ([string]$manifestLine) -split '\|',3
        if ($parts.Count -ne 3 -or $parts[0] -notin @('100644','100755') -or $parts[1] -notmatch '^[0-9a-f]{40}$') {
            throw 'Release source contains an unsupported Git tree entry'
        }
        $relative = $parts[2].Replace('/','\')
        if ([IO.Path]::IsPathRooted($relative) -or $relative.Split('\') -contains '..') { throw 'Release source path escapes its root' }
        $filePath = [IO.Path]::GetFullPath((Join-Path $root $relative))
        if (-not $filePath.StartsWith($rootPrefix,[StringComparison]::OrdinalIgnoreCase)) { throw 'Release source path escapes its root' }
        $item = Get-Item -LiteralPath $filePath -Force -ErrorAction Stop
        if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Release source contains an unsupported link or directory entry' }
        if ((Get-GitBlobHash $filePath) -ne $parts[1]) { throw "Release source hash mismatch: $relative" }
        [void]$expectedPaths.Add($relative)
    }
    if ($expectedPaths.Count -eq 0) { throw 'Release Git tree is empty' }
    foreach ($item in Get-ChildItem -LiteralPath $root -File -Recurse -Force) {
        $relative = $item.FullName.Substring($rootPrefix.Length)
        if ($relative -in @('.env','compose.micro.yml')) { continue }
        if (-not $expectedPaths.Contains($relative)) { throw 'Release contains an untracked file' }
    }
    return $expectedPaths.Count
}

function Remove-StageDirectory {
    param([string]$Path,[string]$Commit)
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $root = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $ReleaseRoot).Path).TrimEnd('\')
    $target = [IO.Path]::GetFullPath((Resolve-Path -LiteralPath $Path).Path).TrimEnd('\')
    if ([IO.Path]::GetDirectoryName($target) -ne $root -or
        [IO.Path]::GetFileName($target) -notmatch ('^\.stage-' + [regex]::Escape($Commit) + '-[0-9a-f]{32}$')) {
        throw 'Refusing to remove a staging directory outside its generated release-root child'
    }
    Remove-Item -LiteralPath $target -Recurse -Force
}

function Stage-Release {
    param([string]$Commit,[string]$EnvFile=$EnvSource)
    if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) { throw 'Protected environment file is missing' }
    Assert-PrivateAcl -Path $EnvFile
    $repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))
    $resolved = (Invoke-Native 'git.exe' @('-C',$repoRoot,'rev-parse',"$Commit^{commit}"))[0].Trim()
    if ($resolved -ne $Commit) { throw 'Git did not resolve the requested full commit' }
    Ensure-PrivateDirectory -Path $ReleaseRoot
    $releasePath = Join-Path $ReleaseRoot $Commit
    $sourceEnvHash = (Get-FileHash -LiteralPath $EnvFile -Algorithm SHA256).Hash.ToLowerInvariant()
    if (Test-Path -LiteralPath $releasePath) {
        Assert-PrivateAcl -Path $releasePath -Directory
        [void](Assert-ReleaseSourceTree $Commit $releasePath $repoRoot)
        $targetEnv = Join-Path $releasePath '.env'
        Assert-PrivateAcl -Path $targetEnv
        $stagedEnvHash = (Get-FileHash -LiteralPath $targetEnv -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($stagedEnvHash -ne $sourceEnvHash) { throw 'Existing release environment hash mismatch' }
        $expectedOverlay = (Invoke-Native 'git.exe' @('-C',$repoRoot,'rev-parse',"$Commit`:infra/deploy/windows/compose.micro.yml"))[0].Trim()
        $overlayPath = Join-Path $releasePath 'compose.micro.yml'
        if ((Get-GitBlobHash $overlayPath) -ne $expectedOverlay) { throw 'Existing release overlay hash mismatch' }
        $composeHash = (Invoke-Native 'git.exe' @('-C',$repoRoot,'rev-parse',"$Commit`:compose.yml"))[0].Trim()
        return @{path=$releasePath; compose_blob=$composeHash; overlay_sha256=(Get-FileHash $overlayPath -Algorithm SHA256).Hash.ToLowerInvariant(); env_sha256=$stagedEnvHash; sha=$Commit; reused=$true}
    }
    $stagePath = Join-Path $ReleaseRoot ('.stage-' + $Commit + '-' + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $stagePath | Out-Null
    Set-PrivateAcl -Path $stagePath -Directory
    try {
        $tarPath = Join-Path $stagePath 'source.tar'
        [void](Invoke-Native 'git.exe' @('-C',$repoRoot,'-c','core.autocrlf=false','archive','--format=tar','-o',$tarPath,$Commit))
        [void](Invoke-Native 'tar.exe' @('-xf',$tarPath,'-C',$stagePath))
        Remove-Item -LiteralPath $tarPath -Force
        if ((Test-Path -LiteralPath (Join-Path $stagePath '.env')) -or
            (Test-Path -LiteralPath (Join-Path $stagePath 'compose.micro.yml'))) {
            throw 'Release source contains a protected or conflicting root-level deployment file'
        }
        [void](Assert-ReleaseSourceTree $Commit $stagePath $repoRoot)
        $composeOverlay = Join-Path $stagePath 'infra\deploy\windows\compose.micro.yml'
        $expectedOverlay = (Invoke-Native 'git.exe' @('-C',$repoRoot,'rev-parse',"$Commit`:infra/deploy/windows/compose.micro.yml"))[0].Trim()
        if ((Get-GitBlobHash $composeOverlay) -ne $expectedOverlay) { throw 'Staged production overlay differs from requested SHA' }
        $overlaySourceHash = (Get-FileHash -LiteralPath $composeOverlay -Algorithm SHA256).Hash.ToLowerInvariant()
        Copy-Item -LiteralPath $composeOverlay -Destination (Join-Path $stagePath 'compose.micro.yml')
        Copy-Item -LiteralPath $EnvFile -Destination (Join-Path $stagePath '.env')
        Set-PrivateAcl -Path (Join-Path $stagePath '.env')
        $stagedEnvHash = (Get-FileHash -LiteralPath (Join-Path $stagePath '.env') -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($stagedEnvHash -ne $sourceEnvHash) { throw 'Protected environment copy hash mismatch' }
        [void](Assert-ReleaseSourceTree $Commit $stagePath $repoRoot)
        $composeHash = (Invoke-Native 'git.exe' @('-C',$repoRoot,'rev-parse',"$Commit`:compose.yml"))[0].Trim()
        $overlayHash = (Get-FileHash -LiteralPath (Join-Path $stagePath 'compose.micro.yml') -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($overlayHash -ne $overlaySourceHash) { throw 'Staged production overlay hash differs from source' }
        [IO.Directory]::Move($stagePath,$releasePath)
        return @{path=$releasePath; compose_blob=$composeHash; overlay_sha256=$overlayHash; env_sha256=$stagedEnvHash; sha=$Commit; reused=$false}
    } finally { Remove-StageDirectory $stagePath $Commit }
}

function Get-ComposeFiles([string]$ReleasePath) {
    return @((Join-Path $ReleasePath 'compose.yml'),(Join-Path $ReleasePath 'compose.micro.yml'))
}

function Invoke-DeploySha {
    $targetMode = Assert-RehearsalControls
    $script:Evidence.steps.target_mode = $targetMode
    Ensure-PrivateDirectory -Path $BaseDir
    $script:Evidence.steps.rate_limit = Test-DeploymentRateLimit
    Ensure-PrivateDirectory -Path $ArchiveRoot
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
    $dataProof = Assert-DataBearingProof $preflight.database_mode $Sha (Join-Path $ArchiveRoot 'restore-proof.json')
    $script:Evidence.steps.preflight = $preflight
    $script:Evidence.steps.image = $image
    $script:Evidence.steps.backup = $backupProof
    $script:Evidence.steps.database_proof = $dataProof
    $before = Get-DatabaseSnapshot $Project $releasePath
    $targetHead = Get-TargetMigrationHead $Sha $releasePath
    $migrationPlan = Get-MigrationPlan $before.head $targetHead
    $script:Evidence.steps.database_plan = @{live_head=$before.head; target_head=$targetHead; action=$migrationPlan}
    $oldWriterIds = Get-WriterContainerIds $Project
    $statefulBefore = Get-StatefulContainerIds $Project
    $script:Evidence.steps.stateful_before = $statefulBefore
    $oldSha = $preflight.live_sha
    $oldRelease = Join-Path $ReleaseRoot $oldSha
    $repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))
    $oldEnvValues = Assert-ExistingRelease $oldSha $oldRelease $repoRoot
    $oldImageInspect = Invoke-Native 'docker.exe' @('image','inspect',"mjobs-micro:sha-$oldSha",'--format','{{.Id}}')
    if ($oldImageInspect.Count -ne 1 -or $oldImageInspect[0] -notmatch '^sha256:[0-9a-f]{64}$') { throw 'Old rollback image identity is invalid' }
    $oldImageId = $oldImageInspect[0]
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
    $mutationStarted = $false
    try {
        if ($migrationPlan -eq 'guarded_migration') {
            $services = Invoke-Compose $releasePath $Project $envPath $files @('ps','--all','--services')
            if (Ensure-MigrateContainer $releasePath $Project $envPath $files $services) {
                $script:Evidence.steps.migrate_container = 'created_stopped'
            } else { $script:Evidence.steps.migrate_container = 'already_present' }
        } else { $script:Evidence.steps.migrate_container = 'not_required_no_schema_change' }
        Write-DeploymentState $Sha -AttemptUtc ([DateTime]::UtcNow.ToString('o'))
        $mutationStarted = $true
        [void](Invoke-Compose $releasePath $Project $envPath $files (@('stop') + $script:Writers))
        $script:Evidence.steps.writers_stopped = $true
        if ($migrationPlan -eq 'guarded_migration') {
            $python = Get-PythonExecutable
            [void](Invoke-Native $python @('-m','cli.guarded_migration','--project',$Project,'--archive',$archive) -WorkingDirectory $releasePath)
            if (-not (Test-Path (Join-Path $archive 'manifest.json'))) { throw 'Guarded migration did not retain its archive' }
            [void](Invoke-Native $python @('-m','cli.local_backup','verify','--archive',$archive) -WorkingDirectory $releasePath)
        } else { $script:Evidence.steps.migration = 'skipped_target_head_already_current' }
        $postMigrationBaseline = Get-DatabaseSnapshot $Project $releasePath
        if ($postMigrationBaseline.head -ne $targetHead) { throw 'Database head after migration does not match candidate head' }
        $script:Evidence.steps.post_migration_database = $postMigrationBaseline
        [void](Invoke-Compose $releasePath $Project $envPath $files (@('up','-d','--no-build','--no-deps','--wait','--wait-timeout','150') + $script:Services))
        Invoke-RehearsalFaultInjection
        $verified = Get-PostDeployVerification $Sha $targetHead "http://127.0.0.1:$Port" $postMigrationBaseline $statefulBefore $releasePath
        $script:Evidence.steps.stateful_after = $verified.stateful_after
        $script:Evidence.steps.post_deploy = $verified
        $script:Evidence.result = 'PASS'
        $deploymentVerified = $true
    } catch {
        $script:Evidence.failure = Protect-FailureMessage $_.Exception.Message
        if (-not $mutationStarted) { throw }
        try {
            [void](Invoke-Compose $releasePath $Project $envPath $files (@('stop') + $script:Writers))
            $script:Evidence.writers_stopped_after_failure = $true
        } catch {
            $script:Evidence.rollback = 'MANUAL_REQUIRED_WRITER_STOP_FAILED'
            $script:Evidence.rollback_error = 'Candidate writers could not be confirmed stopped; preserve database and request operator intervention.'
            throw 'Deployment failed; automatic rollback was refused because writers could not be stopped.'
        }
        try {
            $currentSnapshot = Get-DatabaseSnapshot $Project $releasePath
            $guardedArchiveValid = $false
            if (Test-Path -LiteralPath (Join-Path $archive 'manifest.json')) {
                $python = Get-PythonExecutable
                [void](Invoke-Native $python @('-m','cli.local_backup','verify','--archive',$archive) -WorkingDirectory $releasePath)
                $guardedArchiveValid = $true
            }
            $decision = Get-RollbackDecision $currentSnapshot $before $postMigrationBaseline $targetHead $guardedArchiveValid
            $script:Evidence.rollback_decision = $decision
            if ($decision -eq 'MANUAL_REQUIRED_DATA_CHANGE') {
                $script:Evidence.rollback = $decision
                $script:Evidence.requires_operator = $true
                $script:Evidence.rollback_error = 'Database differs from the pre-deploy and verified post-migration snapshots; automatic restore could discard writes.'
                throw 'Automatic rollback refused because database data changed; writers are stopped and operator intervention is required.'
            }
            Invoke-AutomaticRollback -Decision $decision -ProjectName $Project -OldSha $oldSha -OldRelease $oldRelease `
                -Archive $archive -OldSnapshot $before -PostMigrationBaseline $postMigrationBaseline `
                -OldHead $before.head -OldWriterIds $oldWriterIds `
                -OldImageId $oldImageId -RestoreRelease $releasePath -RestoreImage $image.tag
        } catch {
            if ($script:Evidence.rollback -notmatch '^(R1|R2)_PASS$|MANUAL_REQUIRED') {
                $script:Evidence.rollback = 'FAILED'
                $script:Evidence.rollback_error = $_.Exception.Message
            }
            throw 'Deployment failed; inspect protected evidence and follow its rollback decision.'
        }
        throw
    } finally {
        foreach ($name in $composeEnv.Keys) { [Environment]::SetEnvironmentVariable($name,$priorEnv[$name],'Process') }
    }
    if ($deploymentVerified) {
        Write-DeploymentState $Sha -AttemptUtc ([DateTime]::UtcNow.ToString('o')) -SuccessUtc ([DateTime]::UtcNow.ToString('o'))
    }
}

function Invoke-AutomaticRollback {
    param([string]$Decision,[string]$ProjectName,[string]$OldSha,[string]$OldRelease,
          [string]$Archive,[hashtable]$OldSnapshot,[hashtable]$PostMigrationBaseline,[string]$OldHead,
          [string[]]$OldWriterIds,[string]$OldImageId,[string]$RestoreRelease,[string]$RestoreImage)
    if ($Decision -eq 'R1') {
        $current = Get-DatabaseSnapshot $ProjectName $RestoreRelease
        if (-not (Test-DatabaseSnapshotEqual $current $OldSnapshot)) { throw 'R1 database changed after the rollback decision; preserving the stack stopped' }
        $existing = Get-ExistingContainerIds $OldWriterIds
        if ($existing.Count -eq $OldWriterIds.Count -and $existing.Count -gt 0) {
            [void](Invoke-Native 'docker.exe' (@('start') + $existing))
        } elseif (Test-Path -LiteralPath $OldRelease) {
            $oldEnv = Join-Path $OldRelease '.env'
            $oldFiles = Get-ComposeFiles $OldRelease
            $oldSettings = @{MJOBS_IMAGE="mjobs-micro:sha-$OldSha";MJOBS_DEPLOY_SHA=$OldSha;
                             MJOBS_PORT=[string]$Port;MJOBS_OPERATION_MODE='PERSONAL';
                             MJOBS_COMPOSE_MOCK='0';MJOBS_NOTIFICATIONS_ENABLED='0'}
            [void](Invoke-Compose $OldRelease $ProjectName $oldEnv $oldFiles (@('up','-d','--no-build','--no-deps','--wait','--wait-timeout','150') + $script:Services) -Environment $oldSettings)
        } else { throw 'R1 could not restart old containers and old release is unavailable' }
        Assert-RunningImageId "$ProjectName-api-1" $OldImageId
        Assert-AppContainerHealth $ProjectName
        Assert-RollbackHealth $ProjectName $OldSha $OldHead "http://127.0.0.1:$Port" $RestoreRelease $OldSnapshot
        if ((Get-HttpStatus "http://127.0.0.1:$Port/") -ne 200) { throw 'R1 SPA verification failed' }
        $script:Evidence.rollback = 'R1_PASS'
        return
    }
    if ($Decision -ne 'R2') { throw 'Rollback decision is not an automatic rollback case' }
    if (-not (Test-Path -LiteralPath (Join-Path $Archive 'manifest.json'))) { throw 'R2 guarded migration archive is missing; refusing older-backup fallback' }
    $python = Get-PythonExecutable
    [void](Invoke-Native $python @('-m','cli.local_backup','verify','--archive',$Archive) -WorkingDirectory $RestoreRelease)
    $current = Get-DatabaseSnapshot $ProjectName $RestoreRelease
    if (-not (Test-DatabaseSnapshotEqual $current $PostMigrationBaseline)) { throw 'R2 database changed after the rollback decision; preserving the stack stopped' }
    $rollbackEnv = Join-Path $OldRelease '.env'
    $rollbackOverlay = Join-Path $ArchiveRoot 'override.rollback-prod.yml'
    if (-not (Test-Path $rollbackEnv)) { throw 'R2 rollback release is missing' }
    Assert-PrivateAcl -Path $rollbackEnv
    $rbProject = "$Project-rb"
    if ($rbProject.Length -gt 63) { throw 'Rollback project name exceeds Docker Compose limits' }
    $restoreFiles = @((Join-Path $RestoreRelease 'compose.yml'),(Join-Path $RestoreRelease 'compose.micro.yml'))
    $oldFiles = @((Join-Path $OldRelease 'compose.yml'),(Join-Path $OldRelease 'compose.micro.yml'))
    if ($Project -eq 'mjobs-micro') {
        if (-not (Test-Path $rollbackOverlay)) { throw 'R2 validated production override is missing' }
        Assert-PrivateAcl -Path $rollbackOverlay
        $expectedOverlayHash = '4dea643dc4bad090201fad2903a0ca4cc3d0c58234d13e9ddc65a02c69547203'
        if ((Get-FileHash $rollbackOverlay -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expectedOverlayHash) { throw 'R2 rollback override hash mismatch' }
        $restoreFiles += $rollbackOverlay
        $oldFiles += $rollbackOverlay
        $rbPort = $Port
    } else {
        $rbPort = $Port + 1
        $restoreFiles += @()
        $oldFiles += @()
    }
    $restoreEnv = @{COMPOSE_FILE=($restoreFiles -join ';');COMPOSE_ENV_FILES=(Join-Path $RestoreRelease '.env');
                    MJOBS_IMAGE=$RestoreImage;MJOBS_DEPLOY_SHA=$OldSha;MJOBS_PORT=[string]$rbPort;
                    MJOBS_OPERATION_MODE='PERSONAL';MJOBS_COMPOSE_MOCK='0';MJOBS_NOTIFICATIONS_ENABLED='0'}
    [void](Invoke-Native $python @('-m','cli.local_backup','restore','--archive',$Archive,'--target-project',$rbProject,
        '--port',[string]$rbPort,'--image',$RestoreImage,'--leave-stopped') -WorkingDirectory $RestoreRelease -Environment $restoreEnv)
    $oldSettings = @{MJOBS_IMAGE="mjobs-micro:sha-$OldSha";MJOBS_DEPLOY_SHA=$OldSha;MJOBS_PORT=[string]$rbPort;
                     MJOBS_OPERATION_MODE='PERSONAL';MJOBS_COMPOSE_MOCK='0';MJOBS_NOTIFICATIONS_ENABLED='0'}
    [void](Invoke-Compose $OldRelease $rbProject $rollbackEnv $oldFiles (@('up','-d','--no-build','--no-deps','--wait','--wait-timeout','150') + $script:Services) -Environment $oldSettings)
    Assert-RunningImageId "$rbProject-api-1" $OldImageId
    Assert-AppContainerHealth $rbProject
    Assert-RollbackHealth $rbProject $OldSha $OldHead "http://127.0.0.1:$rbPort" $RestoreRelease $OldSnapshot
    if ((Get-HttpStatus "http://127.0.0.1:$rbPort/") -ne 200) { throw 'R2 SPA verification failed' }
    $script:Evidence.rollback = 'R2_PASS'
}

function Invoke-DryRun {
    $targetMode = Assert-RehearsalControls
    $repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))
    $check = (Invoke-Native 'git.exe' @('-C',$repoRoot,'rev-parse',"$Sha^{commit}"))[0].Trim()
    if ($check -ne $Sha) { throw 'Git did not resolve requested SHA' }
    $rateLimit = Test-DeploymentRateLimit
    Assert-PrivateAcl -Path $EnvSource
    $vars = @{}
    foreach ($line in Get-Content -LiteralPath $EnvSource) {
        if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$') { $vars[$Matches[1]] = $Matches[2].Trim('"').Trim("'") }
    }
    $publicHost = Assert-TargetEnvironment $vars $Sha $Port
    $preflight = Get-Preflight $Sha "http://127.0.0.1:$Port" $publicHost
    $backup = Find-BackupArchive $ArchiveRoot
    $backupProof = Verify-BackupAndRestoreProof $backup ''
    $dataProof = Assert-DataBearingProof $preflight.database_mode $Sha (Join-Path $ArchiveRoot 'restore-proof.json')
    $targetHead = Get-TargetMigrationHead $Sha
    $migrationPlan = Get-MigrationPlan $preflight.database.head $targetHead
    $repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))
    $oldRelease = Join-Path $ReleaseRoot $preflight.live_sha
    [void](Assert-ExistingRelease $preflight.live_sha $oldRelease $repoRoot)
    $image = Get-ImagePlan $Sha
    $script:Evidence.result = 'PLAN_ONLY'
    $script:Evidence.steps.target_mode = $targetMode
    $script:Evidence.steps.preflight = $preflight
    $script:Evidence.steps.backup = $backupProof
    $script:Evidence.steps.database_proof = $dataProof
    $script:Evidence.steps.rate_limit = $rateLimit
    $script:Evidence.steps.database_plan = @{live_head=$preflight.database.head; target_head=$targetHead; action=$migrationPlan}
    $script:Evidence.steps.image = $image
    $script:Evidence.steps.plan = @('stage or verify exact git archive release','load or build exact-SHA image',
        $(if ($migrationPlan -eq 'guarded_migration') {'stop writers and run guarded migration'} else {'skip guarded migration because database already has target head'}),
        'start explicit app service list with --no-deps','verify local endpoints, database snapshot and rollback conditions')
}

function Write-Evidence {
    $script:Evidence.finished_utc = [DateTime]::UtcNow.ToString('o')
    Ensure-PrivateDirectory -Path $BaseDir
    $reportDir = Join-Path $BaseDir 'reports'
    Ensure-PrivateDirectory -Path $reportDir
    $path = Join-Path $reportDir ("deploy-$Sha-" + [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss') + '.json')
    if (Test-Path -LiteralPath $path) { $path = Join-Path $reportDir ("deploy-$Sha-" + [Guid]::NewGuid().ToString('N') + '.json') }
    $script:Evidence | ConvertTo-Json -Depth 16 | Set-Content -LiteralPath $path -Encoding utf8
    Set-PrivateAcl -Path $path
}

if ($MyInvocation.InvocationName -ne '.') {
    $script:DeployLock = $null
    try {
        if ($DryRun) {
            Invoke-DryRun
            $script:Evidence.finished_utc = [DateTime]::UtcNow.ToString('o')
            $script:Evidence | ConvertTo-Json -Depth 16
        } else {
            [void](Assert-RehearsalControls)
            $script:DeployLock = Enter-DeployLock
            Invoke-DeploySha
        }
    } catch {
        $script:Evidence.result = 'FAIL'
        $script:Evidence.failure = Protect-FailureMessage $_.Exception.Message
        if ($DryRun) {
            $script:Evidence.finished_utc = [DateTime]::UtcNow.ToString('o')
            $script:Evidence | ConvertTo-Json -Depth 16
        } else { Write-Error 'Deploy operation refused or failed; inspect the owner-only evidence report.' }
        exit 1
    } finally {
        if ($script:DeployLock) {
            try { Exit-DeployLock $script:DeployLock }
            catch { $script:Evidence.lock_release_error = 'Protected deployment lock could not be released; operator cleanup is required.' }
        }
        if (-not $DryRun) { Write-Evidence }
    }
}
