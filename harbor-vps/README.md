# Harbor VPS 版：自有服务器常驻家宽

把家宽常驻版部署到自己的 VPS 上，最终形态：四个 systemd 服务
（Mihomo 核心 + sing-box 前置 + Caddy 入口 + 定时拉新），一条合并订阅，
按国家路径选出口，DNS 解析按国家走各自家宽出口。低配机器可跑
（1 核 / 1G 内存验证过，另加 1G swap）。

## 架构

```text
客户端 ──TLS──> Caddy (80/443 自动 HTTPS)
                  ├─ /feed-<token>   合并订阅
                  └─ /ch/<cc> ──> sing-box 前置 (18200-18212)
                                     │  按入站选 DNS：Cloudflare DoH
                                     │  经对应国家隧道解析
                                     └─> Mihomo (18100-18112)
                                            └─> HOME-<CC> fallback 组
                                                   └─> 志愿者家宽网关 (OpenVPN)
```

- 国家：默认 13 国 JP、KR、US、CA、VN、TH、MX、AR、AE、EC、HU、UA、RU，
  节点名「代码+中文+家宽」，例如 KR韩国家宽。
- DNS 按国出口：前置进程按国家入口决定解析走哪国隧道，查 DNS 泄露时
  解析地与出口国家一致（个别国家解析器可能与邻近地区混合，属 anycast 正常现象）。
  代价是每次新连接多约 0.3–0.6 秒。
- 保活：同国 fallback 每 30 秒测活切备；refresh 每 45 分钟拉新出口热重载，
  上游失败不清空现有列表。
- 验真：维护定时器每天三次逐国端到端验真，通过标准为
  「204 通过 + 出口国家一致 + 住宅出口」三条全满足。节点本身会波动，
  移除带滞回：超时/无网关连续 3 次检查不通才移除，出口非住宅或
  国家不一致连续 2 次才移除，恢复一次通过立即加回；未达阈值保留
  在订阅里。无可用网关的国家不用别国顶替；全部不通过时保留上一份订阅。

## 前提

- 服务器：root 权限、systemd、amd64 或 arm64；Debian/Ubuntu 或 RHEL 系
  （CentOS/Fedora/Rocky/AlmaLinux）。没有 systemd 的机器装不了，请换系统。
- 域名：一个已解析到本机的域名，例如 `sub.example.com`，
  A 记录指向服务器公网 IP，只解析、不开 CDN 代理。
- 端口：80 与 443 已放行（云厂商安全组 + 本机防火墙都要放行；
  安装脚本不改防火墙，只检查占用）。
- 内存：1G 可跑；脚本默认加 1G swap 并设 `vm.swappiness=100`
  （优先把冷页换出到虚拟内存），可用 `--swap 0` 关掉。
- 脚本不会动机器上其它服务；80/443 被其它服务占用时会报错停下。

## 一键部署

```bash
git clone -b harbor-vps https://github.com/nbbk/cf-sstp-home-broadband-skill.git
cd cf-sstp-home-broadband-skill
sudo ./harbor-vps/install.sh --domain sub.example.com
```

参数说明：

- `--domain`：必填，填已解析到本机的域名，例如 `sub.example.com`。
- `--countries`：可选，逗号分隔国家代码，默认 13 国全开，
  例如 `--countries JP,KR,US` 只开三国。
- `--swap`：可选，`1` 加 1G swap 并设 swappiness=100（默认），`0` 不动 swap。
- `--no-start`：可选，只安装不启动，之后手动 `systemctl enable --now harbor.target`。
- `--dry-run`：可选，只生成配置到 `--prefix` 目录看效果，不装系统。
- `--prefix`：可选，安装目录，默认 `/opt/harbor`。

脚本会：检查 root/systemd/架构/端口 → 下载固定版本二进制并逐个 SHA256 校验
（Mihomo、Caddy、Xray 为上游官方资产；前置 sing-box 为自家 fork 构建，
随节点后端 Release 分发；refresh 从本仓库源码构建，
本机没 Go 时自动下固定版本 Go 工具链构建）→ 随机生成 UUID 与订阅 token →
构建 13 国种子 → 生成全部配置 → 装四个服务与维护定时器 → 加 swap →
启动并自检。最后打印订阅链接与明文清单路径。

重跑脚本是幂等的：已有 `/opt/harbor/harbor.env` 时复用原 UUID/token，
订阅链接不变；改配置前自动备份带时间戳的副本。

## 部署后

- 订阅链接：脚本最后打印，形如 `https://sub.example.com/feed-<token>`，
  导入客户端即可；明文节点清单在 `/opt/harbor/links.txt`。
- 首次订阅含全部配置国家；维护定时器运行后按滞回规则增删（见日常维护），
  未验真通过的国家连续失败达阈值后移除。
  想立刻验真：`systemctl start harbor-maintain.service`，
  看结果：`journalctl -u harbor-maintain -n 50`。
- 服务状态：`systemctl status harbor-core harbor-front harbor-edge harbor-refresh`。
- 日志：`journalctl -u harbor-core -u harbor-front -u harbor-edge -u harbor-refresh -n 100`。

## 日常维护

- refresh 每 45 分钟自动拉新出口，不用管。
- 维护定时器 `harbor-maintain.timer` 每天 09:30 / 14:00 / 21:00
  （服务器本地时区）逐国验真并重生成订阅。移除带防波动滞回：
  超时/无网关连续 3 次检查不通才移除，出口非住宅或国家不一致
  连续 2 次才移除；恢复一次通过立即加回并清零计数，未达阈值
  保留在订阅里、不通知。连续失败计数存
  `/opt/harbor/maintain-state.json`，阈值可用环境变量
  `HARBOR_FAIL_THRESHOLD`（默认 3）与 `HARBOR_QUALITY_THRESHOLD`
  （默认 2）在 `/opt/harbor/maintain.env` 里覆盖。
- 通知（可选）：在 `/opt/harbor/maintain.env` 写一行
  `HARBOR_NOTIFY_WEBHOOK=https://example.com/hook`，
  有国家实际增删时会 POST JSON `{"text": "..."}`（含订阅链接）；
  不配则静默，只记日志。
- 若由外部系统统一管理维护（例如自己的监控/通知系统），
  可禁用内置定时器避免重复：`systemctl disable --now harbor-maintain.timer`。
- 改国家列表：重跑 install.sh 并带新的 `--countries`（UUID/token 不变）。

## 回滚与卸载

- 回滚配置：`/opt/harbor/` 下有带时间戳的 `.bak-*` 备份，
  拷回原文件名后 `systemctl restart harbor.target`。
- 停用：`systemctl disable --now harbor.target harbor-maintain.timer`。
- 卸载：停用后删除 `/opt/harbor`、`/etc/systemd/system/harbor-*`，
  再 `systemctl daemon-reload`；swap 如需移除：
  `swapoff /swapfile` 后删 `/swapfile`、去掉 `/etc/fstab` 里对应行与
  `/etc/sysctl.d/99-harbor-swap.conf`。不影响机器上其它服务。

## 故障排查

- 封面页打不开：先查域名 A 记录是否指向本机、80/443 是否放行，
  再看 `journalctl -u harbor-edge` 的证书签发日志（首次签发需几分钟）。
- 某个国家不通：志愿者出口本身会波动，看维护日志
  `journalctl -u harbor-maintain` 的逐国结果与连续失败计数；一次不通
  不会删，连续失败达阈值才移除，refresh 拉到新出口、验真通过后自动加回。
- 全部不通：先确认四服务 active，再查本机出站是否被云厂商限制；
  维护脚本在全部不通过时保留旧订阅，不会把订阅清空。
- 内存紧张：确认 swap 已启用（`swapon --show`），
  四服务各自有 MemoryMax 上限（core 384M / front 128M / edge 128M / refresh 96M）。
