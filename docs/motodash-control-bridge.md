# MotoDash RC7 控车与只读桥接候选（NIU-Monitor 0.3.0 RC15）
## 边界
- 基准 RC6 只读桥接提交 `e6cf2a63410160686a808360c2bdd70494aed1db`。RC7 保持原容器、数据、账号授权、Telegram、读取缓存/退避、续期设置和原只读地址。控制默认关闭。
- **只允许本人现场使用**。安全数据不超过 30 秒（所有动作），确认在线、实际车速为零、未充电、ACC 状态明确且符合目标动作；开机/座桶还要求锁定、未通电及已验证 FX 风速车型；拒绝过期、未来/未知或冲突数据。用户需在车旁确认停车稳固、周围安全、无人骑乘、未充电，开机前座桶关闭且不得触碰油门。云端状态和确认按钮本身不证明人在车旁，不能代替现场安全确认。即使旧 Telegram 现场试验曾接受较旧上报，RC7 不使用该例外。
- 没有自动控车、没有新命令或唤醒，只有原已验证 `acc_on`、`acc_off`、`seat`；不自动登录、重发、排队延迟控车或扩大车型范围。新界面仅由明确请求发起。
- 云端 ACK 不代表物理操作成功。ACC 仅在更新、在线、静止、有效回读已达到目标状态时为 success。座桶 ACK 一律 unknown，直到本人现场核对并恢复安全状态；不会根据 ACK 声称打开成功。
- 当前测试全为模拟及本地 HTTP 请求（无真实车辆指令）。严禁用模拟器替代真实验收。

## 从已部署 RC6 一键升级
在**原服务普通用户**、原 NIU-Monitor Git 目录中运行：
```sh
git fetch origin verify/motodash-rc7-control-bridge
script=$(mktemp)
git show FETCH_HEAD:scripts/upgrade-motodash-rc7.sh > "$script" && bash "$script" --upgrade "$(git rev-parse FETCH_HEAD)"
rm -f -- "$script"
```
应先确认 FETCH_HEAD 就是交付报告中的 RC7 SHA。脚本只接受精确 RC6 源码与 RC6 两个 Compose 文件；存在其他覆盖文件、未提交源码、身份差异时停止，不擅自改动。先在隔离源码副本运行测试，然后停止原容器、建立同机私有备份，构建候选，启动原只读端口并检查未授权 HTTP 401。**不测试真实云端，不启用控车**。备份目录 0700，归档 0600，包含原配置、SQLite、当前小牛授权缓存及 .env；不要上传、发聊天或用于跨机授权恢复。原反向代理文件与 TLS 证书完全不改。

失败后脚本自动尝试切回 RC6 原镜像/源码。成功后给出备份目录与回滚命令。回滚仅切回源码/容器，沿用当前数据库、授权、控制未决记录；不要直接恢复升级前的数据覆盖当前数据，否则会丢失后续审计或未决操作。一般性加密迁移备份仍不导出控车凭据和授权策略。

## 本机显式开启车辆控车授权
默认只读服务继续运行。只有本人决定进行现场验收时才操作，下列步骤不发送控车指令：
```sh
docker compose -f compose.yaml -f compose.dash-read.yaml stop niu
python3 niu.py dash-control-vehicles
# 上一命令只读核验并列出本人已验证 FX 风速车型的不透明 ID（不打印 VIN/序号）
python3 niu.py dash-control-enable <上一步不透明车辆ID> acc_on acc_off seat
# 按提示人工输入 ENABLE。可只授权一个动作。
docker compose -f compose.yaml -f compose.dash-read.yaml -f compose.dash-control.yaml up -d --build
```
控制凭据按车辆独立保存在 `config/dash-control-tokens/<该车辆ID>.token`（文件0600、目录0700），不得复用只读凭据、小牛 token 或 Telegram token。只在可信终端读取并粘贴到对应车辆的 MotoDash 控车设置，不发到聊天、日志、命令参数或 URL。每次请求按此车辆的控制凭据、当前配置绑定及允许动作核验，A 车 token 不能控制 B 车。支持最多 32 辆；当前车型限制 FX 风速。服务器权限是独立上限，手机上的开关不是服务器授权。撤销手机授权不会影响只读。撤销服务器授权：
```sh
docker compose -f compose.yaml -f compose.dash-read.yaml -f compose.dash-control.yaml stop niu
python3 niu.py dash-control-disable --vehicle <不透明车辆ID>
# 不传 --vehicle 则撤销全部控车授权。只读授权保持；下次重新授权生成新凭据。
docker compose -f compose.yaml -f compose.dash-read.yaml -f compose.dash-control.yaml up -d
```
要全部关闭 HTTP 控车，重启时不带 `compose.dash-control.yaml`。关闭 API 不会删除历史或未决记录。token 文件仍是私有闲置文件；撤销的 policy 不再授权，重新授权会轮换凭据。
 
## HTTPS 协议（供 MotoDash RC7 使用）
原反向代理继续转发 HTTPS `/motodash/v1/` 至 127.0.0.1:8787，Authorization 头必须正确转发，关闭该路径访问日志；禁止公网 HTTP、代理自动重试 POST。如果现有代理只允许 GET，需要本人检查后仅放行固定 control/prepare、control/execute POST 路径，不能开放任意写入口。客户端连接测试使用对应车辆控制 bearer；不得将凭据放在 URL。原 RC6 GET status/list 只接受 read bearer，不接受 control bearer。
- GET `/motodash/v1/control/<vehicle>/capabilities` → `{ok:true,enabled,actions:[...],blocked?}`。缺失策略 disabled；已配置车辆必须重新核验车主（能力缓存最多15秒，仅展示）。
- POST `.../prepare`，JSON 严格 `{request_id:<lowercase UUIDv4>,action:"acc_on"|"acc_off"|"seat"}` → `{ok:true,request_id,action,challenge,expires_in:60}`。仅现有归属与安全证据满足后创建一次性挑战，请求编号不得重复；准备失败仍计入限频。
- POST `.../execute`，JSON 严格 `{request_id,challenge,confirmed:true}`。true 意味着用户已经在现场确认上述全部条件；最终发送前重新查询归属、安全状态，确认期限且最多30秒内完成核验；不能延期排队或重放。过期则不发送。
- GET `.../result/<request_id>` → `{ok:true,request_id,state:"pending"|"accepted"|"success"|"failed"|"unknown",resolved?:true}`。execute 也返回相同结果结构。已受理后崩溃或超时一律 unknown，未使用的挑战过期/重启后变 failed。重复 execute 仅返已有结果，不执行；只允许 GET result 查看，不重发 execute。非 2xx 返回脱敏 `{ok:false,error:<固定类别>}`；网络/HTTP execute 失败不能当作没有发送。
- 相同请求编号以前已准备不再创建新挑战；请求回执与共享未决标记写入同一事务后仅发送一次。实际发送与准备均按每车辆30秒、全局15秒限频，同一车辆最多一个未完成挑战，避免跨资产操作冲突或接口限频。备份和回滚不清除回执；原 Telegram 控车使用同一未决状态门禁，不改变原授权/车型逻辑。
- HTTP 由同一 Bot 主线程处理，继承原 Telegram 长轮询及 NIU 限流；响应可能需30秒或更久，等待不够不得降低安全门槛。HTTP 队列55秒截止，客户端 execute 超时后只观察 result。
- read schema1 兼容原 `reportedAt`；增加 `vehicleReportedAt`（同一已知车辆上报）、`batteryReportedAt` 和每仓 `reportedAt`（当前没有独立电池上报时间验证，均为 null）；`queriedAt` 为接口读取时间，绝不能作为电池上报时间。云端 SOC 不进入任何本地统计。

## 座桶或结果未知的现场解锁
现场亲眼核对实际动作并恢复车辆安全状态后，停止服务并运行：
```sh
python3 niu.py trial-resolve
```
输入 RESOLVE，只解除共享未决保护，不标记动作成功。RC7 result 返回 `state:"unknown",resolved:true`，手机收到方可解除同请求阻塞。旧 RC6 回滚后已完成现场核对但另一动作已覆盖未决记录时，重新升级 RC7 后可使用 `python3 niu.py dash-control-resolve <请求编号>`，仍需本人现场人工确认；不会执行任何车辆写指令。如果另一请求尚未现场核对，不解除它。恢复时使用原 Compose 文件组合。

## 本版尚待实物验收
真实 HTTPS 代理、原账号/真实车况、车辆身份、现场单次开机/关机/座桶以及 AA/BMS 回归均需用户安全验证。实车验收前不合并主分支、不宣称正式稳定。
