# 发布脚本：把当前目录的集成文件提交到 GitHub 并创建 release（不需要本机安装 git）
# 用法：
#   .\publish_release.ps1 -Token ghp_xxxxxxxx
# 令牌要求：classic PAT 勾 repo；或 fine-grained PAT 给该仓库 Contents: Read and write、Metadata: Read
# 只做三件事：提交文件到 main、打 v1.1.0 标签、创建同名 release。

param(
    [Parameter(Mandatory = $true)][string]$Token,
    [string]$Owner = 'hunl1986',
    [string]$Repo = 'vanward',
    [string]$Branch = 'main',
    [string]$Version = '1.1.0'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not (Test-Path -LiteralPath (Join-Path $root 'custom_components'))) {
    throw "找不到 custom_components，请在项目根目录运行"
}

$api = "https://api.github.com/repos/$Owner/$Repo"
$headers = @{
    Authorization          = "Bearer $Token"
    Accept                 = 'application/vnd.github+json'
    'X-GitHub-Api-Version' = '2022-11-28'
    'User-Agent'           = 'vanward-release-script'
}

function Invoke-GH {
    param(
        [string]$Method = 'GET',
        [string]$Uri,
        $Body
    )
    $params = @{
        Method      = $Method
        Uri         = $Uri
        Headers     = $headers
        TimeoutSec  = 60
        ErrorAction = 'Stop'
    }
    if ($null -ne $Body) {
        $json = $Body | ConvertTo-Json -Depth 10 -Compress
        $params['Body'] = [Text.Encoding]::UTF8.GetBytes($json)
        $params['ContentType'] = 'application/json; charset=utf-8'
    }
    Invoke-RestMethod @params
}

# ---------------------------------------------------------------- 0) 版本自检
$manifestPath = Join-Path $root 'custom_components\vanward\manifest.json'
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
if ($manifest.version -ne $Version) {
    throw "manifest.json 版本是 $($manifest.version)，与要发布的 $Version 不一致"
}
Write-Output "[0/6] 版本自检通过：$($manifest.domain) $Version"

# ---------------------------------------------------------------- 1) 当前提交
$ref = Invoke-GH -Uri "$api/git/ref/heads/$Branch"
$baseCommit = $ref.object.sha
$commit = Invoke-GH -Uri "$api/git/commits/$baseCommit"
$baseTree = $commit.tree.sha
Write-Output "[1/6] $Branch 当前提交 $($baseCommit.Substring(0,7))"

# ---------------------------------------------------------------- 2) 逐文件上传 blob
$files = @()
$files += Get-Item -LiteralPath (Join-Path $root 'README.md')
$files += Get-Item -LiteralPath (Join-Path $root 'hacs.json')
$files += Get-ChildItem -LiteralPath (Join-Path $root 'custom_components') -Recurse -File |
    Where-Object { $_.FullName -notmatch '__pycache__|\.pyc$|\.DS_Store$' }

$treeEntries = @()
$i = 0
foreach ($file in $files) {
    $relative = $file.FullName.Substring($root.Length).TrimStart('\', '/').Replace('\', '/')
    $base64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($file.FullName))
    $blob = Invoke-GH -Method POST -Uri "$api/git/blobs" -Body @{
        content  = $base64
        encoding = 'base64'
    }
    $treeEntries += @{
        path = $relative
        mode = '100644'
        type = 'blob'
        sha  = $blob.sha
    }
    $i++
    Write-Output ("    [{0}] {1}" -f $i, $relative)
}
Write-Output "[2/6] 已上传 $($treeEntries.Count) 个文件"

# ---------------------------------------------------------------- 3) 建树
$newTree = Invoke-GH -Method POST -Uri "$api/git/trees" -Body @{
    base_tree = $baseTree
    tree      = $treeEntries
}
Write-Output "[3/6] 新树 $($newTree.sha.Substring(0,7))"

# ---------------------------------------------------------------- 4) 建提交
$message = @"
release: v$Version 手机号密码登录 + 三屏向导

- 第 1 屏：万和账号手机号 + 密码登录，文案全中文
- 第 2 屏：只列出账号下的热水器，显示别名/类型/型号/在线状态，手动选择
- 第 3 屏：MQTT 服务器设置（可留空跳过），恢复 MQTT 状态发布与自动发现
- 控制改走云端 websocket，无需 messageId/timestamp/signature
"@
$newCommit = Invoke-GH -Method POST -Uri "$api/git/commits" -Body @{
    message = $message
    tree    = $newTree.sha
    parents = @($baseCommit)
}
Write-Output "[4/6] 新提交 $($newCommit.sha.Substring(0,7))"

# ---------------------------------------------------------------- 5) 更新分支
Invoke-GH -Method PATCH -Uri "$api/git/refs/heads/$Branch" -Body @{
    sha   = $newCommit.sha
    force = $false
} | Out-Null
Write-Output "[5/6] $Branch 已更新到 $($newCommit.sha.Substring(0,7))"

# ---------------------------------------------------------------- 6) 建 release
$tag = "v$Version"
$existing = $null
try { $existing = Invoke-GH -Uri "$api/releases/tags/$tag" } catch { $existing = $null }
if ($existing) {
    throw "$tag 已经存在（$($existing.html_url)），请换个版本号或先在网页上删掉旧 release"
}

$body = @"
## 这次更新

**只填手机号和密码就能用了**：添加集成变成三屏向导，不再需要抓包填 57 个参数。

1. **万和账号登录**：填万和智能 App 的手机号 + 密码，文案全中文。
2. **选择设备**：登录后列出账号下的**热水器**（显示别名、设备类型、型号、在线状态），手动选一台，不会自动选。
3. **MQTT 服务器设置**：填了就连接校验并恢复 MQTT 状态发布与自动发现，留空则跳过。

选中设备后 ``uuid`` / ``token`` / ws 域名 / ``DeviceId`` / 型号 / 系列 / 固件版本全部自动带入。

## 为什么换了实现方式

旧版走 ``/api/v1/public-device-service/voiceControl``，``signature`` 由客户端硬编码密钥计算、服务端强校验（缺参 4005、appId 错 4001、签名错 4006），登录结果推不出来，所以做不到"只填账号密码"。v1.1.0 改走万和云端 websocket（``wss://{Domain}:2301/ws``），全程不需要签名。

## 升级提醒

- 旧配置条目升级后没有手机号密码，**请删除旧集成后重新添加**（三屏，一分钟）。
- 实体 ``unique_id`` 改为 ``DeviceId`` 尾号前缀，旧实体请在「设置 → 设备与服务 → 实体」里手动删掉不可用的。
- 翻译文案更新后需要重启 Home Assistant 才生效。

## 已知限制

- 只支持热水器（油烟机等其它设备不会列出）
- 局域网实时水温/进水温度依赖 UDP 7799 广播，跨网段时收不到，云端通道不受影响
"@

$release = Invoke-GH -Method POST -Uri "$api/releases" -Body @{
    tag_name         = $tag
    target_commitish = $Branch
    name             = "v$Version 手机号密码登录 + 三屏向导"
    body             = $body
    draft            = $false
    prerelease       = $false
}
Write-Output "[6/6] release 已创建：$($release.html_url)"
Write-Output ''
Write-Output '完成。HACS 里「更新」即可看到新版本（HACS 有缓存，可在 HACS → 集成 → 万和热水器 → 右上角 ⋮ → 重新下载 强制刷新）。'