# 以隧道模式启动 8899 网关：放行 cloudflared 转发的 Host，并启用 API key 白名单。
# WorkBuddy 客户端必须带 Authorization: Bearer <key> 或 x-api-key 头。
$ErrorActionPreference = 'Stop'
$env:HUB_ALLOW_TUNNEL_HOST = '1'
$env:HUB_GATEWAY_KEYS = 'D:\code\AI\multi-ai-hub\config\gateway-keys.json'
Set-Location 'D:\code\AI\multi-ai-hub'
& 'D:\software\python\pythonw.exe' 'D:\code\AI\multi-ai-hub\hub.py' gateway --port 8899
