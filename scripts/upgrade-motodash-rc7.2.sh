#!/usr/bin/env bash
# Run as the original NIU-Monitor service user in the existing Git checkout.
# Candidate only: no NIU login, real vehicle command, proxy edit or control enable.
set -Eeuo pipefail
umask 077
BASE=d40c3c3acacafc5a3a0029bb343075679e74ba1f
BRANCH=verify/motodash-rc7.2-control-bridge
die(){ echo "停止：$*" >&2; exit 1; }
[[ $(id -u) != 0 ]] || die "请使用原 NIU-Monitor 普通用户"
for cmd in git docker python3 tar sha256sum realpath timeout; do command -v "$cmd" >/dev/null || die "缺少 $cmd"; done
echo "[1/7] 核对现有目录、容器及覆盖方式"
root=$(git rev-parse --show-toplevel) || die "请在现用 NIU-Monitor Git 目录运行"
cd "$root"
[[ -O config/config.json && -d data && ! -L config && ! -L data ]] || die "原配置或数据目录身份不明"
git diff --quiet && git diff --cached --quiet || die "存在已跟踪源码修改，请先核对"
head=$(git rev-parse HEAD)
compose=(docker compose -f compose.yaml -f compose.dash-read.yaml)
cid=$(timeout --foreground 15s "${compose[@]}" ps -a -q niu)
[[ $cid =~ ^[a-f0-9]{12,64}$ ]] || die "未找到唯一现有 NIU 容器"
project=$(timeout --foreground 10s docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$cid")
[[ $project =~ ^[a-z0-9][a-z0-9_-]*$ ]] || die "Compose 项目身份不明"
files=$(timeout --foreground 10s docker inspect --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$cid")
basefiles="$root/compose.yaml,$root/compose.dash-read.yaml"
case "$files" in
    "$basefiles") control_overlay=0;;
    "$basefiles,$root/compose.dash-control.yaml") control_overlay=1;;
    *) die "当前使用了其他 Compose 覆盖文件；不要自动改动，请保留现有部署形式并人工核对" ;;
esac
actual_user=$(timeout --foreground 10s docker inspect --format '{{.Config.User}}' "$cid")
[[ $actual_user == "$(id -u):$(id -g)" ]] || die "容器 UID/GID 与当前用户不匹配"
actual_refresh=$(timeout --foreground 10s docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$cid" | awk -F= '$1=="NIU_AUTO_REFRESH"{print $2}')
[[ $actual_refresh == 0 || $actual_refresh == 1 ]] || die "当前自动续期设置不明"
export NIU_UID=$(id -u) NIU_GID=$(id -g) NIU_AUTO_REFRESH="$actual_refresh"
compose=(docker compose -p "$project" -f compose.yaml -f compose.dash-read.yaml)
if [[ $control_overlay == 1 ]]; then
    compose+=(-f compose.dash-control.yaml)
fi
actual_control=$(timeout --foreground 10s docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$cid" | awk -F= '$1=="NIU_DASH_CONTROL"{print $2}')
if [[ $control_overlay == 1 ]]; then
    [[ $actual_control == 1 ]] || die "当前控车覆盖文件与容器环境不一致"
else
    [[ -z $actual_control || $actual_control == 0 ]] || die "当前控车启用方式未知"
fi
smoke(){
    echo "[7/7] 检查本地未授权只读端口及非 root 源码权限（最长约45秒）"
    timeout --foreground 45s python3 - <<'PY'
import time,urllib.request,urllib.error
for _ in range(20):
    try:
        urllib.request.urlopen('http://127.0.0.1:8787/motodash/v1/vehicles',timeout=1)
    except urllib.error.HTTPError as ex:
        if ex.code==401:
            print('PASS 只读桥接未授权 HTTP 401（不访问云端）')
            break
    except (OSError,urllib.error.URLError):
        pass
    time.sleep(1)
else: raise SystemExit('本地只读端口未通过未授权检查')
PY
    local probe_status=$?
    [[ $probe_status == 0 ]] || return "$probe_status"
    timeout --foreground 20s "${compose[@]}" exec -T niu sh -c 'test -r /app/niu.py' || return
}
stop_verified(){
    echo "[3/7] 停止已核验 NIU 容器（TERM/20秒，外部截止45秒）"
    local running
    running=$(timeout --foreground 10s docker inspect --format '{{.State.Running}}' "$cid") || return 1
    if [[ $running == false ]]; then echo "PASS 原容器已停止"; return 0; fi
    [[ $running == true ]] || return 1
    if ! timeout --foreground 45s docker stop --time 20 "$cid"; then
        echo "未核实停止；不建立状态备份、不切换源码、不自动启动替代容器。请先核对 Docker 守护进程。" >&2
        return 1
    fi
    running=$(timeout --foreground 10s docker inspect --format '{{.State.Running}}' "$cid") || return 1
    [[ $running == false ]] || { echo "容器仍运行，禁止备份/升级。" >&2; return 1; }
    echo "PASS 原容器已停止"
}
restore_image(){
    local image=$1 tag=$2
    echo "恢复原镜像或限定旧源码重建（最长300秒）"
    # Try the exact prior local image, falling back to rebuilding the exact
    # pinned RC7.1 checkout if that image has been pruned.
    if timeout --foreground 15s docker image inspect "$image" >/dev/null 2>&1; then
        timeout --foreground 15s docker image tag "$image" "$tag" || return
    else
        # RC7 older Dockerfile did not set source mode; Git checkout under
        # umask 077 may give mode 0600. Apply only non-secret source mode.
        chmod a+r niu.py || return
        timeout --foreground 300s "${compose[@]}" build niu || return
    fi
    timeout --foreground 90s "${compose[@]}" up -d --no-build --force-recreate niu || return
    smoke || return
}
case "${1-}" in
--upgrade)
    candidate="${2-}"
    [[ $candidate =~ ^[a-f0-9]{40}$ ]] || die "需提供已核验 RC7.2 提交 SHA"
    [[ $head == "$BASE" ]] || die "当前不是精确 RC7.1 部署"
    [[ $(timeout --foreground 10s docker inspect --format '{{.State.Running}}' "$cid") == true ]] || die "原 NIU 服务未运行"
    echo "[2/7] 获取限定候选及隔离测试（网络90秒，测试120秒）"
    timeout --foreground 90s git fetch origin "refs/heads/$BRANCH"
    [[ $(git rev-parse FETCH_HEAD) == "$candidate" ]] || die "候选提交已变化，请重新核验"
    git merge-base --is-ancestor "$BASE" "$candidate" || die "候选不基于 RC7.1"
    stage=$(mktemp -d)
    trap 'rm -rf -- "$stage"' EXIT
    git archive "$candidate" | tar -x -C "$stage"
    (cd "$stage"; NIU_ROOT="$stage" PYTHONDONTWRITEBYTECODE=1 timeout --foreground 120s python3 -m unittest discover -s tests -q)
    mkdir -p -m 700 backups
    [[ ! -L backups && -O backups && $(stat -c '%a' backups) == 700 ]] || die "backups 目录必须为本人私有 0700"
    backup=$(mktemp -d "$root/backups/motodash-rc7.2.XXXXXXXX")
    image=$(timeout --foreground 10s docker inspect --format '{{.Image}}' "$cid")
    tag=$(timeout --foreground 10s docker inspect --format '{{.Config.Image}}' "$cid")
    [[ $image =~ ^sha256:[a-f0-9]{64}$ && $tag =~ ^[a-zA-Z0-9][a-zA-Z0-9._/:-]*$ ]] || die "原镜像身份不明"
    printf '%s\n' "$BASE" > "$backup/base"
    printf '%s\n' "$candidate" > "$backup/candidate"
    printf '%s\n' "$image" > "$backup/image-id"
    printf '%s\n' "$tag" > "$backup/image-tag"
    printf '%s\n' "$project" > "$backup/project"
    printf '%s\n' "$control_overlay" > "$backup/control-overlay"
    cp "$stage/scripts/upgrade-motodash-rc7.2.sh" "$backup/rollback.sh"
    chmod 700 "$backup/rollback.sh"

    # If any step fails after service interruption, restore RC7 code/image
    # only; never rewrite databases/auth or discard unresolved requests.
    recover(){
        local status=$? current
        trap - ERR
        set +e
        echo "候选升级未完成，尝试恢复原 RC7.1（不恢复旧数据库）" >&2
        # The candidate may have started before a smoke/timeout failure.
        # Verify the actual current service container is stopped before any
        # recreate; no duplicate instance on an uncertain Docker operation.
        if ! current=$(timeout --foreground 15s "${compose[@]}" ps -a -q niu); then
            echo "无法核实当前容器，禁止自动回滚；私有备份：$backup" >&2; exit "$status"
        fi
        if [[ -n $current ]]; then
            if [[ ! $current =~ ^[a-f0-9]{12,64}$ ]]; then
                echo "当前容器身份不唯一，禁止自动回滚；私有备份：$backup" >&2; exit "$status"
            fi
            cid=$current
            stop_verified || { echo "当前容器停止未核实，禁止自动回滚；私有备份：$backup" >&2; exit "$status"; }
        fi
        if git switch --detach "$BASE" && restore_image "$image" "$tag"; then
            echo "已重新启动 RC7.1；本机备份：$backup" >&2
        else
            echo "自动回滚未核实。保留原数据，请检查服务并手动回滚：$backup" >&2
        fi
        exit "$status"
    }
    # Do not install recovery until the exact named container is confirmed
    # stopped. On unverified stop we must not recreate another instance.
    stop_verified || die "停止未核实；请先检查原容器"
    trap recover ERR
    echo "[4/7] 建立经停止核验的同机私有备份（最长120秒）"
    # Same-host private snapshot: carries existing secrets, not for sharing,
    # not a portable backup. Stop first to keep DB files consistent.
    entries=(config data)
    [[ ! -e .env ]] || entries+=(.env)
    timeout --foreground 120s tar --format=posix -cpf "$backup/state-private.tar" "${entries[@]}"
    (cd "$backup"; sha256sum state-private.tar > SHA256SUMS; sha256sum -c SHA256SUMS >/dev/null)
    chmod 600 "$backup/state-private.tar"
    echo "[5/7] 切换精确候选并构建镜像（最长300秒）"
    git switch --detach "$candidate"
    timeout --foreground 300s "${compose[@]}" build niu
    echo "[6/7] 启动原覆盖方式容器（最长90秒）"
    timeout --foreground 90s "${compose[@]}" up -d --no-build --force-recreate niu
    smoke
    trap - ERR
    echo "RC7.2 候选升级完成（保留原控车覆盖状态：$control_overlay；未触发控车）。"
    echo "私有备份（不要分享）：$backup"
    echo "需回滚时在原目录执行：bash '$backup/rollback.sh' --rollback '$backup'"
    ;;
--rollback)
    b=$(realpath "${2-}") || die "备份路径无效"
    [[ $b == "$root/backups/motodash-rc7.2."* && -d $b && -O $b && $(stat -c '%a' "$b") == 700 ]] || die "备份目录身份无效"
    oldbase=$(cat "$b/base");candidate=$(cat "$b/candidate")
    [[ $oldbase == "$BASE" && $head == "$candidate" && $(cat "$b/project") == "$project" ]] || die "部署版本或项目已变化，不覆盖其他工作"
    [[ $(git cat-file -t "$BASE") == commit ]] || die "旧源码缺失"
    (cd "$b"; sha256sum -c SHA256SUMS >/dev/null) || die "备份完整性核验失败"
    image=$(cat "$b/image-id");tag=$(cat "$b/image-tag")
    [[ $image =~ ^sha256:[a-f0-9]{64}$ && $tag =~ ^[a-zA-Z0-9][a-zA-Z0-9._/:-]*$ ]] || die "旧镜像身份无效"
    stop_verified || die "停止未核实；不执行回滚"
    echo "开始代码/镜像回滚，保留当前数据库与未决记录"
    git switch --detach "$BASE"
    restore_image "$image" "$tag"
    echo "已恢复 RC7.1，保留当前控车覆盖状态及数据、授权、未决记录；未打开旧快照、未重发任何控车命令。"
    ;;
*) die "用法：$0 --upgrade <RC7.2 SHA> 或 --rollback <私有备份目录>" ;;
esac
