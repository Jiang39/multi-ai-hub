# Multi-AI Hub（WorkBuddy 版）

把 WorkBuddy 的**额度查询、自动签到、管理面板与 OpenAI/Anthropic 兼容反代网关**收拢到一个本地服务里。纯 Python 标准库，无需第三方依赖。

## 功能

- **WorkBuddy 原生接入**：本机客户端登录态解密、账号池轮询、自动签到
- **统一面板**（默认 `127.0.0.1:8798`）：每账号额度卡、近 7/30 天用量、账号×模型限流矩阵、服务端备注名、设备码登录新号、手动签到
- **统一网关**（默认 `127.0.0.1:8899`）：
  - Anthropic `/v1/messages`（原生协议，含流式、工具调用）
  - OpenAI `/v1/chat/completions`
  - 会话 sticky 选号 + 失败/限流自动换号
- **账号池治理**：sticky 哈希选号（跨重启稳定）、账号级 + 模型级双层冷却、429 自动换号、401 登录态失效临时停用
- **网关日志按大小轮转 + 定时清理**（5MB / 3 份 / 14 天）

## 快速开始

全新 clone 后**必须按下面顺序**初始化；直接跑 `selftest` 会因还没有账号池而失败（这是预期行为，不是项目坏了）：

```bash
# 1. 复制配置为真实配置（必需！缺失会导致网关无法选号）
copy config\workbuddy-gateway.example.json config\workbuddy-gateway.json

# 2. 纳管本机已登录账号（自动生成 runtime/pool 与签到快照）
python hub.py sync

# 3. 自检（联网冒烟，确认登录态与协议就绪；失败返回退出码 1）
python hub.py selftest

# 4. 启动面板与网关
python hub.py serve --port 8798
python hub.py gateway --port 8899
```

查看接入状态：`python hub.py status`（加 `--service` 同时看服务 PID/HTTP）
手动跑签到：`python hub.py checkin`

### 账号自动纳管

`python hub.py sync` 会扫描本机 WorkBuddy 当前登录态与历史凭据，把新登录的账号自动加入
网关池与签到快照，并在面板中显示。它按 uid 去重、幂等，重复运行不会重复纳管。
也可以在面板点「＋ 登录新号」，用微信扫码或手机号验证码新增账号，不踢已登录的号。
建议配合 Windows 计划任务定时运行：签到 `python hub.py checkin` 每 4 小时一次
（幂等，已签到账号返回 ALREADY，不会重复领取），纳管 `python hub.py sync` 每 10 分钟一次，
这样新登录的账号最快 10 分钟内自动进入签到、网关与面板。

> 配置 `config/workbuddy-gateway.json` 是**必需项**：它定义模型映射、账号池文件与上游地址。
> `python hub.py sync` 会从本机客户端登录态（含新版 `$wbEncrypted` 加密凭据，自动借 WorkBuddy
> runtime 解密）生成账号池与签到快照。这些运行时数据都在 `runtime/pool/`、`signin/accounts/`，
> 属于隐私数据，不会也不应提交到仓库；缺少 `signin/accounts/` 时账号昵称退化为 uin 前缀，
> 跑一次 `sync` 即自动生成。

> 自检说明：`python hub.py selftest` 默认做联网冒烟（含一次极小 chat 请求，消耗可忽略）；
> 用 `python hub.py selftest --offline` 可跳过联网部分，完全无副作用。各检查项只验证
> 链路可用性，不校验账号数量（不同用户机器上的账号数本来就不同）。

## 可选能力开关（均默认关闭/维持现状）

在 `config/workbuddy-gateway.json` 里按需开启：

- `quotaCapture: true`：把上游原始 usage 帧原样追加到 `runtime/quota-usage-capture.jsonl`
  （5MB×2 轮转），用于观察上游是否返回配额字段；仅采集，不参与选路。
- `contentRescueMemory: true`：对「命中 11128 需丢弃 system」的请求形状记忆 6 小时，
  同形状后续请求直接去掉 system，省一次失败的往返；配合 `contentRescueSkipOnFail: true`
  可在记忆判定失败时跳过重试。

`config/auto-route.json` 的 `sessionSaltPersist`（默认 true）让会话哈希跨网关重启保持稳定；
面板「路由观测」里可输入会话键主动释放 sticky 绑定。签到脚本 21:00 后对当日未签且只尝试
过一次的账号幂等补跑一次；手动签到的真实结果由面板轮询 `/api/checkin/status` 显示。

## 客户端接入

把 Claude Desktop / cc-switch 的 `ANTHROPIC_BASE_URL` 指向：

```
http://127.0.0.1:8899
```

模型名：

- **统一模型名（推荐）**：`deepseek-v4.1-flash`、`glm-5.4`、`kimi-k3.1-pro`、`hy4flash-free`。
  客户端**只显示模型、不显示平台**，后台选号并自动换号。
  Claude 假名 `claude-opus-1`（Kimi）、`claude-sonnet-1`（GLM 5.4）、`claude-fable-1`（DeepSeek）、
  `claude-haiku-2`（混元免费版）也会自动归一到统一模型名，无需改客户端配置。
- **显式 WorkBuddy 模型**：`workbuddy/glm-5.4` —— 硬绑到 WorkBuddy 指定模型。

## 支持的模型（以实测为准）

DeepSeek V4.1 Flash、GLM 5.4（上游实测 5.4 可用）、Kimi K3.1 Pro（无则 K3）、混元 4 Flash 免费版。
具体上游内部 key 见 `config/workbuddy-gateway.json` 的 `models.map` / `models.curated`。

## 项目结构

```
hub.py                 CLI / 面板 / 网关入口
core/
  adapter.py           平台适配器接口与 registry（本项目只有 WorkBuddy）
  service.py           账号/额度/签到/限流/备注聚合层
  governance.py        账号池治理（sticky/冷却/健康）
  device_login.py      设备授权登录（扫码/验证码）
  device_pool.py       设备登录态落池
  workbuddy_native.py  WorkBuddy 原生协议层（Anthropic 翻译/工具调用/流）
  workbuddy_data.py    WorkBuddy 数据层（自包含，历史函数迁移）
adapters/workbuddy.py  WorkBuddy 适配器
config/                网关配置（*.example.json 为脱敏模板）
runtime/               【不提交】账号池、日志、签到登录态
data/                  【不提交】面板运行期快照与备注
```

## 隐私与安全

- 令牌只存在于本机登录态与 `runtime/pool/` 的明文池文件，**不会**经由 API 返回给面板或客户端，也不打印到日志。
- `.gitignore` 已排除 `runtime/`、`data/`、真实配置与所有日志。提交前请再次确认没有把账号池文件、token 或个人信息带进版本库。
- 面板备注、积分历史等属于个人数据，同样在 `data/` 下被忽略。
- 面板与网关只接受本机访问：`Host` 必须是 `127.0.0.1` / `localhost`，带 `Origin` 时也须为本机，
  阻止恶意网页用 `no-cors` POST 静默调网关/改备注，以及 DNS rebinding 读取面板；请求体上限 4 MB。

## 后台运行（Windows）

面板与网关是常驻服务，建议注册为开机自启的计划任务，而不是留在终端前台：

```powershell
# 以管理员身份运行，自动按脚本所在目录探测 python / hub.py 路径
powershell -ExecutionPolicy Bypass -File scripts\install-windows-tasks.ps1
```

这会注册 4 个任务：面板（登录时启动，8798）、网关（登录时启动，8899）、
签到（每 4 小时）、账号纳管（每 10 分钟）。卸载执行 `scripts\uninstall-windows-tasks.ps1`。
脚本对已存在的同名任务会跳过，不会覆盖你的现有配置。

随时确认服务状态：

```bash
python hub.py status --service   # 显示面板/网关是否存活、PID、HTTP 状态
```

主动探测协议是否仍可用（登录态、签名、模型 key，消耗极小）：

```bash
python hub.py probe
```

失败时退出码为 1，可用于计划任务告警。

直接执行 `serve`/`gateway` 时若端口已被占用，会给出占用 PID 与换端口提示，而不是抛底层异常。

## 自动路由与会话亲和

网关按会话 sticky 选号：同一会话固定账号以保留上游 prompt 缓存，遇到限流/排队/空内容才换号并记住新账号。

- 会话键优先级：`x-hub-session` 头 > `metadata.conversation_id` > 第一条用户消息 anchor；无稳定 ID 时另有最近 16 条前缀哈希作为亲和候选键，跨轮稳定且话题突变可区分。
- 会话亲和持久化到 `data/sticky.json`，网关重启后保留；大图片（>2MB base64）请求失败不迁移，避免重复传输。
- 冷却状态落盘到 `runtime/ratelimit.json`，网关重启后仍生效。
- 路由日志：`data/route-log.jsonl`（5MB 轮转，保留 3 份），每条只记录时间、端点、会话哈希前缀、模型、原因、结果、错误类型与 token 用量，不记录 prompt 或凭据。
- 面板「路由观测」显示成功率与最近 50 条记录。

## 已知限制

- 网关重启后账号池选号游标（`POOL.cursor`）与内存中的 token 刷新缓存会重置；冷却状态已落盘不受影响。
- WorkBuddy 登录态失效（401 且刷新失败）时，该账号冷却 `authFailureCooldownMs`（默认 300000ms，5 分钟，
  配置项在 `config/workbuddy-gateway.json`），期间自动改用其它可用账号；冷却同样写入 `runtime/ratelimit.json`。
  若全部账号均失效且刷新失败，返回认证错误并提示重新登录。
- **解密依赖**：新版 WorkBuddy 的 `$wbEncrypted` 凭据借客户端自带 runtime（node 子进程）解密，
  因此需要本机安装 WorkBuddy 桌面端且 runtime 路径可发现；客户端升级加密方案后需同步更新解密逻辑。
  解密失败时该账号会被跳过，`status` 会反映账号数减少。

## 免责声明

> ⚠️ 本项目仅限**个人非商业、本人合法拥有账号**的自用场景。登录态解密、账号池轮询与自动签到
> 属于对客户端协议的逆向对接，**可能违反平台服务条款、被识别为异常使用，企业/团队账号风险更高**。
> 作者不对账号封禁、额度损失或任何使用后果负责；请自行评估合规风险后再使用。
