# NIU Monitor V0.3.0-RC11C（只读常规服务 + 现场控车候选版）

在个人 VPS 上通过 Telegram 查询本人小牛车辆。无需公网入站端口，无需手机安装额外客户端。官方微信负责实时报警；Bot 不处理报警，常规服务保持只读。RC11C 增加默认关闭、由本人 VPS 终端临时授权的单次 Telegram 现场控车试验；不提供无人现场确认的远程控制。

## 安装

需要 Linux、Python 3.10+、Docker 和 Compose v2；加密备份需要 GnuPG。使用普通用户配置，不要以 root 创建配置后再用普通用户运行。通过 BotFather 创建独立 Bot，准备本人数字 Telegram User ID（不是用户名）。不要向机器人或其他人发送小牛密码、Bot Token。

```bash
git clone https://github.com/sockc/NIU-Monitor.git
cd NIU-Monitor
python3 niu.py configure
# 确认官方小牛 App 登录正常后，才可进行单次手动授权
python3 niu.py authorize
python3 niu.py check
python3 niu.py prepare-compose
unset NIU_UID NIU_GID
docker compose up -d --build
docker compose logs -f
```

在私人聊天发送 `/start` 打开带行内按钮的车况面板，或使用 `/status`、`/location`、`/battery`、`/service`、`/details`、`/health`。定位只发送本人车辆的最后已知位置到授权私聊，并附 GPS 上报时间，国内坐标按 GCJ-02 近似转换，必须与官方 App 对照确认。群聊与非白名单请求静默忽略。小牛凭据仅保存在本机 `config/config.json`（0600，目录 0700）；不加密的运行配置必须由操作系统权限和磁盘安全保护。RC2 的短期 access token 和登录冷却记录保存在本机 data/auth-cache.json（0600），仅供同一服务器的 Bot 与本地检查复用；不纳入备份，不上传 GitHub。运行时凭据仍属于敏感数据，需保护磁盘和系统账号。机器人使用 HTTPS 长轮询，不自动删除现有 webhook；应使用独立 Bot，无其他实例或 webhook。

车辆读接口依据已验证的国内服登录与 V5 接口，属非公开正式 API，可随厂家更新而失效。所有读请求受路径白名单限制。FX 风速适配：支持字符串状态、联网电池仓 batteryCharging 百分比、中控电池、北京时间及数据年龄。设防字段暂按原始 0/1 显示待实车核对；胎压 0 显示暂无数据，正数仅显示原始值，单位待核实。动力电池 SOC 仅在电池仓在线且值合理时显示，需与官方 App 对照。不能将查询时间当作实时定位。暂不提供报警转发或历史轨迹；控车仅见 RC11C 现场试验。按钮查询与定位仍需在实车上验收。

## 备份与换服务器

必须先停旧实例，避免同一个 Bot 同时长轮询。以下流程为手动迁移原型，先在测试服务器验收后再用于日常。

旧机：
```bash
docker compose stop
mkdir -m 700 backups
python3 niu.py backup backups/niu.gpg
```
GPG 会要求输入独立备份口令。安全传输 `niu.gpg` 到新机（例如 SCP）；不要把文件或口令发到 Telegram/GitHub。备份包含配置及 SQLite。保留旧机停止状态和备份，直到新机验收。

新机在干净的仓库目录下：
```bash
python3 niu.py restore /path/to/niu.gpg
# 迁移不包含 Token；官方 App 正常时才手动授权
python3 niu.py authorize
python3 niu.py check
python3 niu.py prepare-compose
unset NIU_UID NIU_GID
docker compose up -d --build
```
恢复拒绝覆盖非空配置/数据库或既有授权缓存。旧服务器本机的授权状态、上一次云端成功时间和通知去重状态不会随恢复生效，未决控制试验记录仍保留。迁移不能用来绕开账号风控或限流；请在账号限制解除之后再迁移授权。Bot Token 与白名单可沿用；小牛可能限制异地 IP 登录。若迁移失败，先停新机再启动旧机。单机文件锁防止在同一数据目录运行多个实例，不能检测跨机器实例。

## 验证
```bash
python3 -m unittest discover -s tests -v
```
测试使用模拟服务数据，不会访问真实账户或车辆。备份结构往返测试使用模拟 GPG；真实加密需在支持 GPG agent 的 VPS 上执行 `NIU_TEST_GPG=1 python3 -m unittest discover -s tests -v`。容器构建、真实 Telegram 长轮询、小牛账号验证及跨机器迁移仍需 VPS 验收。

## 从旧版升级

```bash
cd ~/NIU-Monitor
docker compose stop
git pull --ff-only
python3 -m unittest discover -s tests -v
python3 niu.py prepare-compose
unset NIU_UID NIU_GID
docker compose up -d --build
docker compose logs --tail=50
```

配置、数据库、本机有效的 Token 缓存和 Bot Token 保留；不需要重复授权。更新后向 Bot 发送 `/start` 获得新菜单。

## V0.3 RC1 控车前置检查（只读）

参考第三方社区项目 [scythk/home-assistant-niu-component](https://github.com/scythk/home-assistant-niu-component) 的 ACC 与座桶锁实现。协议不是官方开放控制 API，FX 风速尚未实测。座桶指令语义待确认。

先在现场确认车辆静止、周围安全，执行只读检查（需要临时停止 Bot，避免共享实例锁）：

```bash
docker compose stop
python3 niu.py control-check
docker compose up -d --build
```

仅在待验证操作全部前置条件满足、本人在车辆旁、车辆静止未充电、无人骑乘且有物理恢复手段时，才考虑单次本地试验。试验入口默认关闭，需要环境开关、交互终端及明确确认；先完成只读前置检查并确认结果，再决定是否执行。Telegram 仍不提供控制指令。

安全规则：30 秒内车辆上报、在线、速度明确为 0、未充电、ACC 状态匹配、车主身份重新确认、车辆身份不变；发送前持久化意图，写入最多一次，不作网络/鉴权重放。响应成功仅表示云端应答，ACC 读取新上报才可标为 cloud_observed；座桶必须人工现场确认。未决状态阻止再次尝试，只有现场确认并恢复安全状态后可通过交互式 trial-resolve 清除。

实际控制和 ECU 安全条件仍需真车验证；云端遥测可能滞后，不替代现场安全检查。

## RC2 登录稳定性

登录响应失败后至少等待 5 分钟再进行认证；冷却跨程序重启保留。RC3 起查询认证过期直接停止，不自动密码登录；控制指令仍不重发。日志仅记录错误类别及数字状态码，不输出账号、密码、Token 或原始服务器响应。若服务器要求验证码或风险验证，请使用官方 App 确认账号状态，不绕过限制。

## RC3 账号保护（重要）

实际测试出现小牛登录错误 20021，并出现官方 App 同时掉线。暂停所有第三方登录，优先使用官方 App 恢复账号，必要时联系官方客服。官方未确认限制时间；不要反复尝试。RC3 禁用所有运行时自动密码登录，仅允许本人在交互终端手动 `authorize`，并确认官方 App 已恢复。不得用于绕过账号限制。`auth-status` 仅检查本机缓存、无网络请求。缓存失效或被服务器拒绝后，Bot 提示需手动授权，不会自动重新获取 Token。控车试验仍然默认关闭。

## RC4 终端确认体验

仍要求本人交互终端操作，不提供跳过确认参数。官方 App 恢复且账号正常后，手动 `authorize` 时按提示输入英文 `AUTHORIZE`；不要复制中文提示。试验与解除未决记录分别使用 `TRIAL` / `RESOLVE`，前置安全要求不变。


## RC5 登录健康监控

- Telegram 新增 `/health` 和“服务状态”按钮：显示本地 Token 剩余有效期、最近一次云端成功时间（北京时间）、暂停时间及本次启动时间。这个页面只读取本地状态。
- Bot 启动后及每次距离最近成功读取约 30 分钟，使用同一个缓存 Token 只读检查车辆列表和车主身份。不额外请求定位/车况，不发送唤醒或控制命令。普通网络或读接口错误退避 5 分钟；Telegram 长轮询仍继续。后台检查与现有查询不是实时报警。
- 本地 Token 到期、明确的认证失败或云端访问被拒绝后，暂停小牛请求；仅在官方 App 正常且限制解除后，才可停服务、手动授权并检查。没有自动密码重试。如果服务没有收到明确认证错误而仅返回未知业务错误，不猜测其含义。
- 明确限流（HTTP 429、识别到的限流提示）暂停读取 30 分钟，重启也保留暂停状态；之后仅用仍有效的 Token 尝试一次只读检查，不自动登录。30 分钟是本项目的保护策略，不表示官方风控已解除。
- 状态变化时仅发送给配置中授权的 Telegram 私聊用户。已成功记录的同类事件不会在重启后反复推送；通知失败会间隔至少 5 分钟再试，网络超时或发送后进程崩溃可能有重复。用户需先与 Bot 私聊启动会话才能收到主动通知。
- 不需要删除缓存或重新授权来升级；如果 Token 确实无效，先确认官方 App 正常，再用 `authorize`，不得反复登录。官方微信实时防盗报警保持原有渠道。
- RC5 未开放 Telegram 控车；本地控制试验前置条件与默认关闭设定保持不变。

## RC6 单次续期协议验证（自动续期仍关闭）

协议线索：第三方 [scythk/home-assistant-niu-component 的 api.py](https://github.com/scythk/home-assistant-niu-component/blob/master/custom_components/niu/api.py) 实现了同一国内账号端点的 refresh_token grant；[evcc 的 Token 类型](https://github.com/evcc-io/evcc/blob/master/vehicle/niu/types.go) 将 token_expires_in 作为 Unix 秒解析（国际服参考）。这些不是小牛官方开放 API 文档，国内 FX 风速账号的真实字段、续期支持和会话共存仍需验收。

- RC5 的缓存兼容，继续使用其原本的本地有效期。旧版未保留 refresh_token，因此不能由旧 access token 推导续期凭据。
- 新的合法授权响应若返回 refresh_token，保存在原 0600 授权缓存内，不打印内容，不加入 Git 或迁移备份。备份新服务器仍需独立授权。
- 有效期优先解析 expires_in（秒）和可识别的 token_expires_in（Unix 秒）；都有则取较早时间，预留 60 秒，本地最多保留 30 天。未识别则维持旧版约 1 小时保守估算，不代表服务端真实期限。refresh_token_expires_in 仅接受可识别的绝对 Unix 秒，否则显示未知。
- 升级后可正常运行原 Token，不要为了获取新字段主动退出或重复登录。先观察 RC5/RC6 的过期通知。
- 本地 Token 到期后，暂停 Bot，在官方 App 正常且没有风控时单次 authorize。只查看 auth-status 输出的字段状态与剩余秒数；切勿打印原始授权响应或缓存文件。
- 若有续期凭据、冷却结束、官方 App 正常且没有账号限制，停止 Bot 后执行 `python3 niu.py refresh-trial`，现场输入英文 `REFRESH`。一次请求，不重发，不提交密码。授权或续期仍可能使官方 App 会话失效。
- 续期发送前清除旧本地凭据并写入未决状态；失败或中断时不自动回退、不自动重放。限流暂停至少 30 分钟，这不是厂商承诺的限制时间。成功后保存新的 access token；如响应省略 refresh_token 则按社区实现保留原凭据，如明确为空则不保留。真实有效性仍需核查。
- 先检查官方 App 是否正常，再执行 `python3 niu.py check` 确认云端读取，二者通过才启动 Bot。RC6 不自动续期，也不开放任何 Telegram 控车。

## RC7 自动续期（真实单次续期通过后的候选版）

FX 风速实机验收：2026-12-19 国内服返回 access token 约 7 天、refresh token 约 30 天；人工单次刷新后有效期重新计算，官方 App 与只读车辆查询均正常。这是单次实测，不代表长期续期一定成功。

- Compose 默认启用 `NIU_AUTO_REFRESH=1`（直接运行 Python 默认关闭）。可在同目录的私有 `.env` 中设 `NIU_AUTO_REFRESH=0` 并重新创建容器关闭自动续期；不改变账号配置或凭据。服务器迁移后应按需重新确认此开关。
- 仅对已经成功续期（retained/rotated）、已知两种凭据的有效期、仍有效且缓存存在的访问凭据安排自动续期。以 access token 和 refresh token 较早的到期时间为基准提前 24 小时，正常情况下约每 6 天一次；两次自动请求间至少 24 小时（包含上次有记录的手动续期）。RC6 已验证的缓存向前兼容，不必重新授权或刷新。
- 续期前先用现有 Token 验证车辆车主身份。若云端认证被拒绝、账号受限或限流，则停止认证，不用 refresh token 绕过限制。仍有效的 Token 低频只读请求遵循既有退避。若服务停机太久导致 Token 已过期，或期限未知、续期凭据缺失，需本人核对后手动处理，不自动猜测或补发。
- 每次只发一次 refresh token 请求，发送前持久化尝试时间并清除旧凭据；失败或中断后不自动重试、不回退密码登录。成功后还需一次只读车主核验；仅验证成功后向白名单私聊发送成功通知。响应成功但读取失败时按普通读错误处理，不再次续期；异常短有效期或后续凭据不可用则停止自动续期，提示人工核对。
- 本地 `auth-status` 和 Telegram `/health` 显示续期候选时间、最近尝试时间；Telegram 显示实际运行开关。所有输出脱敏，不显示任何凭据。迁移备份不包含授权缓存，恢复时也清除旧机的续期通知状态。
- Telegram 仍只读，官方微信负责报警，车辆控制策略不变。自动续期的长期实测及 GPG 实机迁移验收仍待完成。

## RC8 网络读取与容器身份

- 普通只读请求的连接、DNS、超时、JSON 解析或 HTTP 5xx 错误采用连续失败退避 30、60、120、240、300 秒；成功读取后清零。仍处于有效退避期时容器重启会保留倒计时和次数。TLS 错误、未知业务错误仍采用原 300 秒保护。小牛账号风控、认证失败及续期失败策略不变，仍然不重试认证、不回退密码。日志分类脱敏，不输出 URL、响应或凭据。
- `/health` 显示最近失败原因，普通读查询处于退避时显示剩余秒数；最近失败记录在恢复后仍可查询，不代表当前仍然异常。健康检查本身不访问小牛云端。
- 升级或首次安装/服务器迁移后，使用实际运行服务的普通用户，停止 Bot，执行 `python3 niu.py prepare-compose`。本地 .env 持久化 UID/GID，保留其他简单设置（例如 NIU_AUTO_REFRESH），权限 0600。复杂或多行定义拒绝自动编辑，需人工检查；不会改变已有文件属主、权限或授权缓存。
- 接着执行 `unset NIU_UID NIU_GID` 后启动 Compose，避免终端变量覆盖 .env。重新登录 SSH 后不必重复 export；迁移新服务器需按新用户 UID/GID 再生成 .env。若准备阶段发现属主或权限不符，先核对运行用户及文件，不使用 root 容器或 chmod 777 来绕过保护。
- 车辆控制、报警渠道、自动续期的调度和失败保护沿用 RC7。自动续期首次定时执行及真实跨服务器备份仍需验收。

## RC11A 上报时效观察与控制试验记录

2026-12-19，用户的 FX 风速已完成三项单次现场试验：座桶实际打开（云端应答 ack_unverified）、开机及关机均实车确认且云端返回 cloud_observed。这仅证明该车在试验状态下支持这些动作，不代表其他型号或休眠状态同样有效。Telegram 控制保持关闭。

APK 静态字符串存在 vcu_instant_wakeup_wait_time_min、refreshScooterDeviceDetails、v5/scooter/get_scooter_power_status 等线索，但未证实独立唤醒接口的请求方式、参数和副作用；第三方集成的读取代码也未提供可验证的独立唤醒方案。RC11A 不调用这些未验证的接口、不把开机当作唤醒。

在车辆正常静止停放时，可使用以下有界只读实验区分上报时效：

```bash
docker compose stop
python3 niu.py telemetry-watch
docker compose up -d
```

一次车辆列表只读检查、最多五次已知车况读取，间隔十五秒；任何 API 错误立即停止。不自动登录、续期、唤醒或控制车辆。输出查询时间、车辆上报时间、年龄、是否推进、ACC 与在线状态，不输出坐标或凭据。先在不打开官方 App、车辆自然休眠后观察一轮；如需对照，另行运行一轮，第一条样本后仅打开官方 App 并刷新车况，不执行开关机或其他控制。可在手机蓝牙关闭的情况下对照，以减少附近蓝牙连接干扰。单次时间推进并不证明因果，不能据此放宽控制保护或宣称具备唤醒能力。

原 30 秒门槛及全部控制保护保持不变；读取新鲜只证明上报时间较新，并不证明车辆现场绝对安全。

## RC11B 旧上报座桶现场单次试验

RC11A 已记录用户在不操作官方 App、蓝牙和车辆的情况下看到较新上报。仍不能证明中控深度休眠或查询会主动唤醒。RC11B 专门测试 **旧上报是否阻碍已验证的座桶打开指令**，而不是绕过账号或车辆授权。

只允许已配置车主的 FX 风速在本人现场、停稳锁定、未通电、未充电、无人骑乘、座桶正常关闭且周围安全时使用。旧数据（超过30秒且不超过20分钟）不是现场安全证明；必须亲眼核实。上次上报仍要求在线、速度0、未通电、未充电、锁定；任何字段不明则拒绝。复核时若上报变新则取消，避免混淆实验结果。正式 control-trial 的30秒限制完全不变，Telegram 不开放控制。

在车辆自然停车一段时间、不用官方 App 或蓝牙主动刷新后，若本人现场条件已满足：
```bash
docker compose stop
NIU_ENABLE_STALE_SEAT_TRIAL=1 python3 niu.py stale-seat-trial
```
按终端提示输入 `STALESEAT`，确认后30秒内复核身份与旧上报并最多发送一次已验收的座桶指令，绝不发送开机或关机指令。HTTP 超时为15秒；超时、不确定、收到应答均不可重复发送。程序输出发送前上报年龄、HTTP 耗时（不是座桶实际打开耗时）、结果。请现场观察并记录实际是否打开及大致耗时；不能单凭应答断言打开或深度休眠。仅在现场核对并恢复车辆安全状态后，可使用 `trial-resolve` 清除未决记录，再恢复 Bot。

## RC11C Telegram 单次现场控制候选版

本人实车确认了 FX 风速的座桶打开（包括上报年龄约140秒的单次试验）、开机、关机。旧上报试验不证明深度休眠。RC11C 将三种已验收动作接入 Telegram 的现场试验入口，平时没有控制授权，不能触发车辆指令。

在车辆旁确认现场安全后，先升级、构建镜像，再为 **一个指定动作** 创建单次5分钟授权：

```bash
docker compose stop
git pull --ff-only
python3 -m unittest discover -s tests -q
docker compose build
python3 niu.py control-arm seat
# 交互确认 ARM 后启动
docker compose up -d
```

多白名单用户时加 `--owner 数字ID`。授权只对应当前车主、配置、选定车辆与一个动作。在本人 Telegram 私聊发送 `/control` 或点击“控车试验”，选择已授权动作，按提示现场二次确认（最多30秒）。不允许从群聊操作，不支持直接输入任意控制指令。一次性随机按钮失效或被使用后不会重放；未在场时不要授权，程序不能自行证明人在车旁。开关机必须另外在 VPS 授权 `acc-on` 或 `acc-off`，不得用于无人现场确认的远程断电。

座桶试验可使用30秒内的明确锁定上报，或按照 RC11B 的现场条件使用不超过20分钟的旧上报；不等待刷新。开关机必须使用30秒内且最新上报的静止车况；如仅因上报较旧被拒，按15秒间隔最多约60秒只读等待，其他异常直接取消。等待期间该 Bot 同步处理当前试验，响应其他命令可能短暂变慢。最终确认后再次核对车主、车辆、最新状态和期限；绝不在确认后延迟排队执行。任何读取或控制异常都不自动重发。

发送前消费单次许可、持久化未决动作；应答或不明确需要现场检查，未决记录通过原来的 `trial-resolve` 清除。ACC 目标观测依然不代替现场安全确认。许可不进入迁移备份；旧服务器停机后新服务器重新授权。原 RC8 读查询、RC7 自动续期和微信报警逻辑保留。候选版须逐项验证实际 Telegram 按钮，不表示长期无人值守控制已验证。
