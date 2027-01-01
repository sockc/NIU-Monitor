# NIU-Monitor RC15.2 / MotoDash RC7.2 候选：只读接口性能与调度

基准精确 RC7.1：`d40c3c3acacafc5a3a0029bb343075679e74ba1f`。保留 RC7.1 所有控车新鲜度、安全、车主确认、逐车独立凭据、一次性挑战、持久化未决和禁止重发规则。此版不开放任何新车辆指令。

## 延迟原因与架构修复
用户 VPS 实测同一接口在本地 HTTP 和 HTTPS 都约 26–32 秒。旧版把 Dash HTTP 请求放进同一个 Bot 队列，仅在 Telegram getUpdates 前后消费，导致未访问 NIU 的能力检查和已有缓存也等待长轮询。本次将 Telegram 30 秒长轮询独立为传输线程（没有简单缩短轮询、没有额外账号），每次只交付一个未确认更新，只有主 dispatcher 持久化处理 offset 后才继续确认/拉取；控车消息不因送达不明而重放。唯一 dispatcher 仍持有 Niu 授权/API/SQLite/真实控车操作，按有界独立通道轮转处理 Dash 控车、Telegram 更新与 Dash 只读刷新。网络阻塞不持有展示缓存的读锁。真正控车仍需等 dispatcher，绝不因为 UI 缓存快而免除最终安全核验。

## 只读展示缓存
- 已预热的 vehicles、status 请求直接读取独立的不可变最小展示投影，不等待 Telegram 或 NIU；每车刷新合并，未命中仅请求有限队列，最多等待约0.8秒，之后 HTTP503 `refresh_pending` 与重试秒数。UI 访问触发需要的刷新，不新增按车连续轮询。
- 缓存中的 `reportedAt`、`vehicleReportedAt`、`batteryReportedAt`、`queriedAt` 永远保持实际查询/上报时间。新增 `cachedAt`（实际投影写入 epoch 毫秒、读取不修改）、`cacheHit`、`refreshing`，必要时 `refreshError` 固定类别。状态缓存默认60秒后尝试刷新；未知网络或结构错误保留上一次已验证展示数据及时间。活动刷新 Retry-After 约2秒；排队/退避使用已知实际限制。过期数据必须标明历史，不等同车辆安全状态。
- 仅持久化经过明确车主列表核验的最小 UI 投影（不透明车辆 ID、名称/车型、可展示电池/SOC、连接及 ACC 等现有允许字段、原始时间），绑定当前配置、账号、NIU access token 和 Dash read token 的不透明 HMAC generation。无原始车辆序号、GPS 定位、凭据、raw body。重启后匹配同一 generation 和 prior owner set 才可展示；配置/令牌变化或确认鉴权失效清除旧 generation；完整有效车主列表中的归属丢失立即清除相关车辆缓存，查询返回403而非历史200。未知错误不当作归属变化。普通迁移备份不复制 UI 缓存或控制凭据。
- Telegram 同一车的真实查询可以更新 Dashboard 最小投影；Dash dispatcher 的真实查询仅在内存中供同一 Telegram 配置默认车辆复用 raw snapshot，不把 GPS/raw body 写入持久缓存。
- capability GET 只核对本机策略、逐车 bearer/账号配置绑定及共享未决状态；返回 `localAuthorization:true, ownerVerified:false, authReady`，不发 NIU 请求。此结果不是实际车主/实时安全证明；prepare/execute 每次均重新查验实际车主与新鲜状态（全部动作≤30秒）。
- 现有 RC7.1 锁、挑战、真实请求唯一编号、防重放及共享 Telegram 未决记录保持。prepare/execute 不读取 UI 缓存；未知发送结果不能因界面刷新而解除。

## 从精确 RC7.1 安全升级
原 NIU-Monitor 服务用户、原 Git 目录执行（先核对 FETCH_HEAD 是交付中的精确候选 SHA）：
```sh
git fetch origin verify/motodash-rc7.2-control-bridge
script=$(mktemp)
git show FETCH_HEAD:scripts/upgrade-motodash-rc7.2.sh > "$script" && bash "$script" --upgrade "$(git rev-parse FETCH_HEAD)"
rm -f -- "$script"
```
显示七阶段进度及有界超时。先保留原只读/控车覆盖与自动续期设置、隔离测试，使用真实容器 ID 执行 TERM/20秒、外部45秒截止，并检查 Docker inspect 确认停止后才建立 0700 私有目录与 0600 同机状态档案。若停止或身份无法核实，不归档运行中的数据库，不切换源码、不启动替代容器。构建300秒、启动90秒、本地未授权 smoke 和非 root 文件读取有界；失败只在确认当前容器停止后恢复旧源码/镜像，保留当前 SQLite、配置、授权、未决记录。不恢复旧数据库快照、不改 HTTPS。升级不会实际调用控车。保留 RC7.1 Dockerfile 文件权限修复。

## VPS 真实只读延迟验收（本人自行执行）
候选服务已升级、现有凭据正常后：
```sh
python3 scripts/check-motodash-read-latency.py
# 可选同一个本人 HTTPS 服务：
python3 scripts/check-motodash-read-latency.py --https https://你的现有域名
# 多车辆需加 --vehicle 已绑定的不透明ID，不使用 VIN/原车序号
```
每个 origin 先有限预热列表和所选车状态；之后 list/status/capabilities 各 20 次缓存或本机授权 GET，计算 P95。仅从本机私有文件读取现有 read/control bearer，不打印 token、序号、响应正文；无任何 control POST、无无限刷新。目标 loopback ≤100ms，HTTPS ≤1s，输出失败数、真实样本量。未配置控车凭据则跳过 capability。不同网络/服务器配置不能用模拟测试保证真实 HTTPS 达标。

本版仅通过隔离测试及候选 CI；真实 VPS P95、Android 联调及实车控车仍需分别验收。
