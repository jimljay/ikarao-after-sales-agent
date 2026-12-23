# 1.8.0 工作台后台运行与恢复

所有说明针对单个 ECS Docker 写入者。不要在运行卷上执行还原。定时任务只读 SQLite 业务数据，工作文件放到专用私有目录，系统日志只记录结果及异常类别。服务端时区决定计划时间，备份文件名和轮换按 UTC。

## 缓存和附件

- 保持 MAIL_ATTACHMENT_CACHE_DIR 指向独立可再下载的 mail-files 目录。未配置不写。MAIL_ATTACHMENT_CACHE_MAX_BYTES 默认 2 GiB，MAIL_ATTACHMENT_CACHE_TTL_HOURS 默认 720。只处理该目录中 SHA-256 命名的数据和元信息、过时的专用临时文件。缓存不可写时直接返回已读内容。
- 70% 警告，80% 或可用空间不超过 MAIL_ARCHIVE_MIN_FREE_BYTES（默认 2 GiB）停止缓存并回收，90% 或不超过 MAIL_CRITICAL_FREE_BYTES（至少 512 MiB）拒绝上传。MAIL_UPLOAD_MAX_BYTES 默认 10 GiB，含该功能库所有邮箱的已登记文件。已保存附件和已激活文件保留，需人工核对后另行扩容。启动 worker 才会每分钟维护。上传时也会清理本邮箱超过 48 小时未绑定、未激活且无有效预览的文件。
- DOCUMENT_WORKERS 默认 2，范围 1 至 4，共享临时目录内的 POSIX 文件锁限制并行解析。DOCUMENT_TIMEOUT_SECONDS 默认每文件 60 秒，最大 180 秒。DOCUMENT_MEMORY_MIB 默认 Linux 子进程地址空间 768 MiB，范围 256 至 2048 MiB。单独的父进程和 OCR 子孙进程各有内存开销，需按总 RAM 调整并发。超时进程组被终止。视频沿用原规则。
- 每轮切换前保证原容器空闲，核实登录、账号、语言、签名、起草状态，记录原镜像 ID、服务配置及数据卷。scripts/upgrade_ecs.py 在主机持有 /run/lock/ikarao-maintenance.lock，写入专用备份目录的 upgrade.json。恢复使用 python3 scripts/upgrade_ecs.py --recover --backup-dir 原升级备份绝对路径。仅恢复原容器并复用数据卷，避免旧数据覆盖新信。若有不明写入者或在途发送，先人工核查。1.7.11 恢复检查 /healthz 和唯一写者，1.8.0 还检查 /ready。升级时的短期离线归档与原容器配置保存在权限 0700 的主机私有目录，含敏感信息，禁止外传或混入源码。它们不参与下方自动轮换。

## 主机安装与启用

先由管理员核实工作台 /app/.data 映射位置、卷内 workbench-users.db 及业务库、业务文件和足够的独立磁盘。备份覆盖该卷，排除独立可再下载的 mail-files。凭据环境、主机配置、容器之外的挂载及应用加密密钥必须在独立的安全位置保留，和备份密钥分别托管。备份密钥用独立随机 32 字节文件，不能使用生产邮箱密钥。若旧备份存在且密钥缺失，先恢复原密钥，绝不能重建替换。以下命令在项目应用根目录以管理员身份运行，要求 Python 3.11+、cryptography、systemd、flock，Python 依赖可从已审核的本地离线包安装。

~~~sh
set -eu
umask 077
install -d -m 700 /etc/ikarao-backup /opt/ikarao-backup /opt/ikarao-snapshots
install -m 700 scripts/secure_backup.py /opt/ikarao-backup/
python3 -m venv /opt/ikarao-backup/venv
/opt/ikarao-backup/venv/bin/python -m pip install --no-index --find-links /opt/ikarao-wheels cryptography
# 仅首次、确认没有历史备份时运行，已存在则失败
python3 -c 'import secrets; open("/etc/ikarao-backup/key","xb").write(secrets.token_bytes(32))'
# 按已核实的部署路径首次写入，拒绝覆盖已有配置
volume=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/app/.data"}}{{.Source}}{{end}}{{end}}' ikarao-agent)
test -f "$volume/workbench-users.db"
(set -C; printf 'VOLUME=%s\nOUTPUT=/opt/ikarao-snapshots\n' "$volume" >/etc/ikarao-backup/paths.conf)
install -m 644 scripts/systemd/ikarao-*.service scripts/systemd/ikarao-*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl start ikarao-backup.service
systemctl start ikarao-verify.service
systemctl enable --now ikarao-backup.timer ikarao-verify.timer
systemctl list-timers 'ikarao-*'
~~~

每日 03:15 备份，周日 05:15 再做一次独立恢复演练，时间随机延迟不超过 5 分钟。每次产生新文件前也会在临时目录解密、逐文件校验 SHA-256、核验每库的表和 integrity_check。使用多库重叠读事务和 data_version 检测，中途发现文件变化则失败，检查日志后在低峰重试。保留最近 7 个有备份的日期和 4 个自然周的各一份，重合时共用。新备份未成功校验、密钥不正确、复制失败时不轮换。只轮换工具自己命名且能验证的本地加密文件。

异地为可选项。仅在独立挂载、支持硬链接和同步刷盘的受控目标上，在 paths.conf 单独增加 OFFSITE_ARGS="--offsite /mnt/ikarao-backup"。挂载丢失时失败，绝不退回本地同名目录。仅复制 .ika 密文并回读比对，不复制任何解密密钥。远端保留期由独立存储策略管理。本地没有该挂载时不要开启，不代表已实现异地容灾。

## 隔离恢复

~~~sh
umask 077
/opt/ikarao-backup/venv/bin/python /opt/ikarao-backup/secure_backup.py verify --output /opt/ikarao-snapshots --key /etc/ikarao-backup/key
/opt/ikarao-backup/venv/bin/python /opt/ikarao-backup/secure_backup.py restore --output /opt/ikarao-snapshots --key /etc/ikarao-backup/key --destination /opt/ikarao-snapshots/recovery-new
~~~

默认选择最新一份，可加 --archive 指定绝对路径。恢复目录须为同一文件系统上不存在的新目录，禁止直接指定线上卷。先隔离网络、禁用 worker 和真实邮箱，再核实账号、工作台、队列、附件与未知发送记录，确认恢复点后另行切换。恢复演练不发信，不自动重放待发任务。备份和演练失败通过 systemctl status、journalctl 检查，未接外部通知。

### Zoom Phone 802 自动核对

配套的 `sync_zoom_recordings.py` 通过工作台正在使用的 Zoom 只读凭据读取录音列表。主机的 `ikarao-zoom-802.timer` 每两分钟启动一次，独占服务实例，并在升级或备份持有维护锁时跳过本轮。每次扫描最近 24 小时，每 15 分钟轮查一个不超过三天的历史窗口，检查晚到的录音、转写和逐条访问证据。查询范围早于渠道启用时间时只更新已经导入的记录。生产核对每条记录的账号、所有者、802 分机、呼入方向、自动录音类型和稳定录音 ID。账户列表或下载链接本身不授予客服播放权限。上游省略权限时保留既有访问控制，新发现且无权限证据的 ID 先作私有登记。作业只读取元数据。未获通话日志权限时，无法从录音接口取得未接或未产生录音的来电。

在已部署工作台且授权目标为 802 的 Docker 主机安装：

```sh
install -D -m 0644 scripts/sync_zoom_recordings.py /opt/ikarao-zoom-802/sync_zoom_recordings.py
install -m 0644 scripts/systemd/ikarao-zoom-802.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ikarao-zoom-802.timer
```

运行结果用 `journalctl -u ikarao-zoom-802.service` 查看。日志仅含计数或错误类型。停用本项使用 `systemctl disable --now ikarao-zoom-802.timer`，保留已接收的来电和已授权的访问设置。

802 本人通话历史使用单独的用户级授权，仅需 phone:read:list_call_logs。将发证后已核对 802 所有者的刷新凭据保存在系统专用的 0700 目录中，文件模式 0600，保存于 /opt/ikarao-zoom-802/user-history-private，主机脚本原子轮换，短期读取令牌仅通过标准输入交给工作台。安装 scripts/sync_history_host.py 到 /opt/ikarao-zoom-802/sync_history_host.py。不要挂到业务 .data、镜像、升级压缩包或代码库。原有录音账号授权单独管理。工作台新版已核实且个人授权已就绪后才安装启用 ikarao-zoom-802-history.service/timer。在激活前先运行一次 service 核对本人、返回元素及当日数量。每两分钟重读最多近 28 天的本人呼入，保存最近 1000 个元素并在完整分页后替换；超过十分钟无成功授权查询的历史快照不向客服显示。无录音、录音受限的来电不获得播放器或转写访问权限。停止仅使用 systemctl disable --now ikarao-zoom-802-history.timer。

802 本人媒体可选。继续使用同一单成员授权和同一个历史定时器。保留通话历史 scope，可额外允许 phone:read:call_recording 逐通检查及播放，phone:read:recording_transcript 只读取 Zoom 已生成的文字稿。两项均使用用户令牌。主机端换证和成员校验通过后，只将短期凭据经标准输入传递给容器，短暂保存在私有 tmpfs 文件，过期后拒绝读取；刷新凭据仍留在主机。定时器按历史中的录音和通话分段标识检查，不需要全账号或录音列表权限。打开媒体时重新检查本人通话归属及 Zoom 的实际读取响应。已有权限拒绝、服务异常、无录音分别显示；不把管理员可获取的文件链接用于开放受限录音。上线新代码后，先核对历史-only 模式的两轮成功同步，再更新仅 802 的授权。
