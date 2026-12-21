# 通用提交脚本：把指定文件按一次提交推到 GitHub（不需要本机安装 git）
# 用法（注意参数用空格分隔，不要用逗号）：
#   .\gh_commit.ps1 -Token xxx -Message "chore: add license" -Paths LICENSE .github/workflows/validate.yml

param(
    [Parameter(Mandatory = $true)][string]$Token,
    [Parameter(Mandatory = $true)][string]$Message,
    [Parameter(Mandatory = $true)][string[]]$Paths,
    [string]$Owner = 'hunl1986',
    [string]$Repo = 'vanward',
    [string]$Branch = 'main'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$api = "https://api.github.com/repos/$Owner/$Repo"
$headers = @{
    Authorization = "Bearer $Token"
    Accept        = 'application/vnd.github+json'
    'User-Agent'  = 'vanward-commit-script'
}

function Send-Json {
    param([string]$Method, [string]$Uri, $Payload)
    $json = $Payload | ConvertTo-Json -Depth 10 -Compress
    Invoke-RestMethod -Method $Method -Uri $Uri -Headers $headers `
        -ContentType 'application/json; charset=utf-8' `
        -Body ([Text.Encoding]::UTF8.GetBytes($json)) -TimeoutSec 60
}

$ref = Invoke-RestMethod -Uri "$api/git/ref/heads/$Branch" -Headers $headers -TimeoutSec 60
$baseCommit = $ref.object.sha
$baseTree = (Invoke-RestMethod -Uri "$api/git/commits/$baseCommit" -Headers $headers -TimeoutSec 60).tree.sha
Write-Output "基线提交 $($baseCommit.Substring(0,7))，树 $($baseTree.Substring(0,7))"

$entries = @()
foreach ($rel in $Paths) {
    $full = Join-Path $root ($rel -replace '/', '\')
    if (-not (Test-Path -LiteralPath $full)) { throw "文件不存在：$rel" }
    $blob = Send-Json -Method POST -Uri "$api/git/blobs" -Payload @{
        content  = [Convert]::ToBase64String([IO.File]::ReadAllBytes($full))
        encoding = 'base64'
    }
    $entries += @{ path = $rel; mode = '100644'; type = 'blob'; sha = $blob.sha }
    Write-Output "    blob $rel -> $($blob.sha.Substring(0,7))"
}

$tree = Send-Json -Method POST -Uri "$api/git/trees" -Payload @{
    base_tree = $baseTree
    tree      = $entries
}
Write-Output "新树 $($tree.sha.Substring(0,7))"

$commit = Send-Json -Method POST -Uri "$api/git/commits" -Payload @{
    message = $Message
    tree    = $tree.sha
    parents = @($baseCommit)
}

$null = Send-Json -Method PATCH -Uri "$api/git/refs/heads/$Branch" -Payload @{
    sha   = $commit.sha
    force = $false
}
Write-Output "已提交 $($commit.sha.Substring(0,7))：$Message"