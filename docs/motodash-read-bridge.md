# MotoDash RC6 只读桥接（候选）
原 RC14 仅 Telegram/CLI；没有 HTTP 接口。本候选复用当前 Bot 主线程、所有原车主核验、token/退避及缓存；不增加登录、续期、控制或后台读取。默认关闭。同一现有账号的所有已验证车主车辆可分别绑定；不依赖 Telegram 选中的 vehicle_index。每次实际遥测读取重新验证车主身份，各车辆读取缓存隔离。车辆返回不透明 HMAC 身份，不返回序号、定位、账号或任何小牛 token。

## 停车后、确认当前服务器正在运行相同源码版本再升级
使用候选分支测试，不自动更换运行容器。生成独立读取凭据（绝不复用小牛/Telegram token）：
```sh
umask 077
python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > config/dash-read-token
chmod 600 config/dash-read-token
python3 -m unittest discover -s tests -q
docker compose -f compose.yaml -f compose.dash-read.yaml up -d --build
```
已有 token 不要覆盖。受信 TLS 反向代理转发 HTTPS /motodash/v1/ 至 127.0.0.1:8787；不开放公网 HTTP，不将凭据放 URL、日志或备份。认证 Bearer 独立 token。仅允许 GET /motodash/v1/vehicles、/motodash/v1/status/<opaque-id> 及默认车况兼容路径，默认没有公开端口。关闭时恢复原 compose（不改授权缓存）。查询等待主 Bot 循环，正常可能等待 30 秒或以上；失败按原退避。服务器读缓存60秒。实机必须验证代理 HTTPS、真实数据与映射；不创建控车接口。
