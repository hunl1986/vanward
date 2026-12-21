# 万和账号探测脚本：验证手机号密码登录 + websocket 设备列表
# 用法：
#   .\probe_account.ps1                       # 交互输入手机号和密码
#   .\probe_account.ps1 -Mobile 138xxxx -Password xxx
# 只读取信息，不发送任何控制指令。

param(
    [string]$Mobile,
    [string]$Password
)

$ErrorActionPreference = 'Stop'

if (-not $Mobile) { $Mobile = Read-Host '万和账号手机号' }
if (-not $Password) {
    $sec = Read-Host '密码' -AsSecureString
    $Password = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
        [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    )
}

# ---------------------------------------------------------------- 1) 登录
Write-Output "[1/3] 登录 $Mobile ..."
$login = Invoke-WebRequest -Uri 'https://rubyapi.vanward.com/api/user/login' `
    -Method POST -SkipHttpErrorCheck -TimeoutSec 25 `
    -Body @{ code = ''; mobile = $Mobile; password = $Password } `
    -Headers @{ Accept = 'application/json, text/plain, */*' }

if ($login.StatusCode -ne 200) {
    Write-Output "登录失败（HTTP $($login.StatusCode)）：$($login.Content)"
    exit 1
}
$info = $login.Content | ConvertFrom-Json
$uuid = $info.User.Uuid
$token = $info.User.Token
$domain = @($info.Domain)[0]
if (-not $token) { Write-Output '登录失败：没拿到 token'; exit 1 }
Write-Output "    uuid = $uuid"
Write-Output "    token = $($token.Substring(0, [Math]::Min(8, $token.Length)))..."
Write-Output "    ws    = wss://$domain`:2301/ws"

# ---------------------------------------------------------------- 2) 连接 ws
Write-Output '[2/3] 连接 websocket ...'
$ws = [System.Net.WebSockets.ClientWebSocket]::new()
$ct = [System.Threading.CancellationTokenSource]::new([TimeSpan]::FromSeconds(20))
$ws.ConnectAsync([uri]"wss://$domain`:2301/ws", $ct.Token).Wait()
Write-Output "    状态：$($ws.State)"

# 帧：1 字节操作码 + 大端 int32 长度 + JSON
$body = [Text.Encoding]::UTF8.GetBytes("{'Id':'$uuid','Token':'$token'}".Replace("'", '"'))
$frame = New-Object byte[] (5 + $body.Length)
$frame[0] = 0x00
$n = $body.Length
$frame[1] = [byte](($n -shr 24) -band 0xFF)
$frame[2] = [byte](($n -shr 16) -band 0xFF)
$frame[3] = [byte](($n -shr 8) -band 0xFF)
$frame[4] = [byte]($n -band 0xFF)
[Array]::Copy($body, 0, $frame, 5, $n)
$ws.SendAsync([ArraySegment[byte]]::new($frame), `
    [System.Net.WebSockets.WebSocketMessageType]::Binary, $true, $ct.Token).Wait()
Write-Output '    已发送 0x00 登录帧'

# ---------------------------------------------------------------- 3) 收包
Write-Output '[3/3] 收包（10 秒内打印设备列表与状态推送）...'
$buffer = New-Object byte[] 16384
$deadline = (Get-Date).AddSeconds(10)
$gotDevices = $false

while ((Get-Date) -lt $deadline -and $ws.State -eq 'Open') {
    $recvCt = [System.Threading.CancellationTokenSource]::new([TimeSpan]::FromSeconds(3))
    try {
        $res = $ws.ReceiveAsync([ArraySegment[byte]]::new($buffer), $recvCt.Token).Result
    } catch {
        continue
    }
    if ($res.MessageType -eq [System.Net.WebSockets.WebSocketMessageType]::Close) { break }
    if ($res.Count -lt 5) { continue }

    $opcode = $buffer[0]
    $len = ($buffer[1] -shl 24) -bor ($buffer[2] -shl 16) -bor ($buffer[3] -shl 8) -bor $buffer[4]
    $take = [Math]::Min([Math]::Max($len, 0), $res.Count - 5)
    $text = if ($take -gt 0) { [Text.Encoding]::UTF8.GetString($buffer, 5, $take) } else { '' }

    switch ($opcode) {
        0x00 {
            if (-not $text.StartsWith('{')) { Write-Output "    登录被拒绝：$text"; break }
            $msg = $text | ConvertFrom-Json
            if ($msg.Code -ne 0) { Write-Output "    登录被拒绝：$($msg.Msg) / $($msg.Code)"; break }
            Write-Output "    登录成功：$($msg.Devices.Count) 台设备"
            $i = 1
            foreach ($d in $msg.Devices) {
                $online = if ($d.isOnline) { '在线' } else { '离线' }
                $type = if ($d.Product.Type) { $d.Product.Type } else { '未知类型' }
                Write-Output ("      [{0}] {1}（{2}）" -f $i, ($d.Alias ?? '(未命名)'), $type)
                Write-Output ("          型号 {0} / 系列 {1} / {2}" -f $d.Product.Model, $d.Product.Series, $online)
                Write-Output ("          DeviceId {0}" -f $d.DeviceId)
                if ($d.Status -and $d.Status.Count -ge 20) {
                    Write-Output ("          状态[0..20] {0}" -f (($d.Status[0..20]) -join ','))
                }
                $i++
            }
            $gotDevices = $true
        }
        0x22 {
            $msg = $text | ConvertFrom-Json
            Write-Output "    状态推送 0x22（$($msg.Id)）：$(($msg.Status[0..20]) -join ',')"
        }
        0x23 {
            Write-Output "    设备心跳 0x23：$text"
        }
        default {
            Write-Output ("    操作码 0x{0:X2}：{1}" -f $opcode, $text)
        }
    }
    if ($gotDevices) { Start-Sleep -Milliseconds 300 }
}

try { $ws.Dispose() } catch {}
if (-not $gotDevices) { Write-Output '没收到设备列表：检查账号是否已绑定设备，或 token 是否被挤掉' }