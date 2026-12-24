# Changelog

## harbor-vps 1.0.1

- 前置 sing-box 改用自家 fork 构建（随节点后端 Release v0.1.22 分发，
  amd64/arm64 裸二进制），安装脚本固定版本下载并 SHA256 校验，
  不再使用上游原版资产。

## harbor-vps 1.0.0

- 新增自有 VPS systemd 部署：Mihomo 核心、sing-box 前置、Caddy 入口、
  定时拉新四个服务，`harbor.target` 开机自启，专用系统用户与内存上限。
- 新增按国家入口的 DNS 解析：Cloudflare DoH 经对应国家隧道出口，
  解析地与节点出口国家一致。
- 一键安装脚本：固定版本二进制下载与 SHA256 校验（amd64/arm64）、
  随机 UUID 与订阅 token、变量化域名与国家列表、幂等重跑复用身份、
  配置备份、端口与 systemd 检查。
- 可选 1G swap 与 `vm.swappiness=100`，低配机器可运行。
- 维护定时器每日三次逐国验真（204、出口国家、住宅属性），
  只保留通过国家重生成合并订阅，全部不通过时保留上一份；
  支持可选 webhook 通知。
- 节点命名统一为「国家代码+中文+家宽」。
