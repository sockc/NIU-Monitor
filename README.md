# NIU Monitor V0.2.0（只读候选版）

在个人 VPS 上通过 Telegram 查询本人小牛车辆。无需公网入站端口，无需手机安装额外客户端。官方微信负责实时报警；本版不处理报警、不提供远程控车或任何车辆写入指令。

## 安装

需要 Linux、Python 3.10+、Docker 和 Compose v2；加密备份需要 GnuPG。使用普通用户配置，不要以 root 创建配置后再用普通用户运行。通过 BotFather 创建独立 Bot，准备本人数字 Telegram User ID（不是用户名）。不要向机器人或其他人发送小牛密码、Bot Token。

```bash
git clone https://github.com/sockc/NIU-Monitor.git
cd NIU-Monitor
python3 niu.py configure
python3 niu.py check
export NIU_UID=$(id -u) NIU_GID=$(id -g)
docker compose up -d --build
docker compose logs -f
```

在私人聊天发送 `/start` 打开带行内按钮的车况面板，或使用 `/status`、`/location`、`/battery`、`/service`、`/details`。定位只发送本人车辆的最后已知位置到授权私聊，并附 GPS 上报时间，国内坐标按 GCJ-02 近似转换，必须与官方 App 对照确认。群聊与非白名单请求静默忽略。小牛凭据仅保存在本机 `config/config.json`（0600，目录 0700）；不加密的运行配置必须由操作系统权限和磁盘安全保护。Token 仅存于内存。机器人使用 HTTPS 长轮询，不自动删除现有 webhook；应使用独立 Bot，无其他实例或 webhook。

车辆读接口依据已验证的国内服登录与 V5 接口，属非公开正式 API，可随厂家更新而失效。所有读请求受路径白名单限制。FX 风速适配：支持字符串状态、联网电池仓 batteryCharging 百分比、中控电池、北京时间及数据年龄。设防字段暂按原始 0/1 显示待实车核对；胎压 0 显示暂无数据，正数仅显示原始值，单位待核实。动力电池 SOC 仅在电池仓在线且值合理时显示，需与官方 App 对照。不能将查询时间当作实时定位。暂不提供报警转发、历史轨迹或控制。按钮查询与定位仍需在实车上验收。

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
python3 niu.py check
export NIU_UID=$(id -u) NIU_GID=$(id -g)
docker compose up -d --build
```
恢复拒绝覆盖非空配置/数据库。Bot Token 与白名单可沿用；小牛可能限制异地 IP 登录。若迁移失败，先停新机再启动旧机。单机文件锁防止在同一数据目录运行多个实例，不能检测跨机器实例。

## 验证
```bash
python3 -m unittest discover -s tests -v
```
测试使用模拟服务数据，不会访问真实账户或车辆。备份结构往返测试使用模拟 GPG；真实加密需在支持 GPG agent 的 VPS 上执行 `NIU_TEST_GPG=1 python3 -m unittest discover -s tests -v`。容器构建、真实 Telegram 长轮询、小牛账号验证及跨机器迁移仍需 VPS 验收。

## 从 V0.1.1 升级

```bash
cd ~/NIU-Monitor
git pull --ff-only
python3 -m unittest discover -s tests -v
export NIU_UID=$(id -u) NIU_GID=$(id -g)
docker compose up -d --build
docker compose logs --tail=50
```

配置、数据库和 Bot Token 保留。更新后向 Bot 发送 `/start` 获得新菜单。
