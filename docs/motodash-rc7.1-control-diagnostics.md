# NIU-Monitor RC15.1 / MotoDash RC7.1 候选：控车安全前置诊断

基准：`0936773809bef7d3eecb47604420609c2406a2fa`（RC7）。不改变原小牛/Telegram 授权、不增加控车动作、不绕过车主核验，不改变 RC7 **全部动作必须有 ≤30 秒、明确在线、静止、未充电及符合动作的 ACC/锁状态**，不变更 Telegram 原既有现场试验规则。不访问真实车辆、不部署、不宣称实车通过。

## 为什么 RC7 可能在 prepare 被拒绝
真实 VPS 的最近控车记录仍为 2026-12-19 的 Telegram `cloud_observed`，仅新增 prepare 限频时间。说明可能在前置安全阶段或限频阶段被拒绝，**不能从旧版记录确定具体原因**，没有证据显示 RC7 已发出实际命令。旧 Telegram 的开机/座桶现场试验可接受部分 ≤20 分钟的已验证静止场景，但 RC7 不沿用该例外。两者不同不代表 NIU 控车权限异常。

[NIU FY2025 Form 20-F 第68页](https://ir.niu.com/static-files/9392d705-91ba-4a6b-a37a-efeb46ac9a34#page=68) 披露车载云 ECU 依据启动状态每 3–15 秒上报；这不是 FX 停车状态的上报时效承诺，也未提供本项目可安全调用的独立只读唤醒接口。已观察过分钟级上报年龄。**HTTP 查询时间不等于车辆上报时间**；本次不伪造 freshness，不增加未验证 wake 命令，也不把旧数据视为新数据。

## 有界只读复核
prepare 和 execute 均复用已验证车主列表与现有 `index_info` GET。若唯一问题为已经存在但过期（>30 秒）的上报、其余证据完全符合条件，可在本阶段原有截止时间内分别等待 3 秒和 5 秒，最多额外两次读取；任一新状态未知、车辆移动、充电、权限/接口失败、确认过期或时间不足则停止。每个前置 GET 的 socket 超时不超过 8 秒并受剩余预算约束，最终仍重新核对当前时效及原确认期限。执行真正命令前仍以原有原子未决记录、一次性挑战和 dispatch 限频为门禁；**不重发、不后台排队、不额外发控制**。如果停车车辆不刷新，必须继续拒绝，等待现场有效上报。

## 诊断接口兼容
原 RC7 路径、独立逐车辆 bearer、请求字段和状态保持兼容。正常 prepare 增加 `stage:"prepare", ageSeconds:` 实际服务端观察的有效年龄（秒）。execute / result 返回原状态及 `stage`。错误响应增加：
```json
{"ok":false,"error":"control_precondition_failed","stage":"prepare","reasons":["telemetry_stale"],"ageSeconds":241.4,"retryAfter":17,"sent":false}
```
- `ageSeconds` 是基于车辆 infoTimestamp 的实际年龄；缺失为 null、未来时间可为负数；不使用 query time。
- `retryAfter` 秒为已知限频/退避剩余，未知为 null；HTTP 429 同时保留 Retry-After。
- 稳定原因码包括 telemetry_stale、telemetry_time_unknown、telemetry_time_future、vehicle_offline、vehicle_online_unknown、speed_unknown、vehicle_moving、charging、charging_unknown、acc_unknown、acc_state_mismatch、model_unverified、lock_unconfirmed；另有 auth_not_ready、owner_unverified、previous_unresolved、preflight_deadline、rate_limited、control_not_allowed、upstream_unavailable 等固定码。
- prepare 本身绝不发控车。execute 只有匹配目标与请求 UUID 的持久化 failed 记录确证未发出时，才返回 `request_id` 和 `sent:false`。HTTP/网络/队列/鉴权异常不等于未发出，缺少该证明必须保留未知请求保护。已发出 ACK 或中断仍按旧规则为 unknown，座桶需本人现场核对；不得重试 execute。
- 本机 SQLite 保存最近 32 条已认证的 prepare 拒绝摘要；普通迁移备份不带此本机诊断环，不带控制凭据/授权；既有未决记录与防重放回执保留。原服务普通用户可以直接读取最近 10 条脱敏记录（无需停容器、无网络）：
```sh
python3 niu.py dash-control-diagnostics
```
报告不含车辆序号、凭据、挑战、坐标、原始响应或内部关联哈希。

## 从精确 RC7 升级（保留已有控车授权）
原服务用户和目录：
```sh
git fetch origin verify/motodash-rc7.1-control-bridge
script=$(mktemp)
git show FETCH_HEAD:scripts/upgrade-motodash-rc7.1.sh > "$script" && bash "$script" --upgrade "$(git rev-parse FETCH_HEAD)"
rm -f -- "$script"
```
请核对 FETCH_HEAD 与交付的候选 SHA。脚本接受精确 RC7 源码、原只读覆盖或原只读+控车覆盖；已有控制覆盖继续使用、只读部署仍只读。异常覆盖方式或源码冲突停止，不改配置；自动续期设置保留，不触发控制/登录，不改 HTTPS。先在隔离 Git archive 中运行测试，再停原容器、建立同机私有备份（目录0700、归档0600），切换精确候选、构建并启动。Dockerfile 明确源文件权限为0644、非 root 用户编译验证，不受 Git checkout 下 umask 077 影响。仅验证本地未授权 401 及容器非 root 可读源码，不访问真实云端。
失败自动尝试恢复旧代码/镜像及原覆盖状态，保留当前数据库与未决回执。成功后脚本输出回滚命令；主动回滚保留**当前**明确控车覆盖选择，不会自动恢复用户后来撤销的覆盖。不要用旧快照覆盖当前数据库；本机私有备份含授权，禁止外发。

真实 Android、VPS、官方接口新鲜度与实车控车仍需本人现场验收。安全前置不满足不得发送操作。
