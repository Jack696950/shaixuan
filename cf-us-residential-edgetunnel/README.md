# CF 美国住宅出口优选池 (edgetunnel 版)

基于 [PAzzxb/cf-residential-ips](https://github.com/PAzzxb/cf-residential-ips) 的思路, 把上游聚合的**美国住宅家宽 ProxyIP 池**做自动核验 + 优选, 输出 [cmliu/edgetunnel](https://github.com/cmliu/edgetunnel) 后台可直接粘贴的 `txt` 文件。

- 定时运行: GitHub Actions 每 4 小时自动刷新并提交
- 自动核验: `ip-api.com` 批量确认「国家 = US 且 hosting = false」, 剔除被上游误标的机房 IP
- 自动探测: 逐个连接家宽盒子端口, 经盒子转发完成到 Cloudflare 边缘的 TLS 握手, 不通的直接剔除
- 智能去重: 同一 IP 只保留最优端口, 同一 /24 网段限量, 避免整条街的盒子占满列表

## 产物说明

| 文件 | 格式 | 用途 |
|---|---|---|
| `output/proxyip.txt` | 每行 `IP:PORT` | 粘贴到 edgetunnel 的 **PROXYIP** (住宅出口) |
| `output/add.txt` | 每行 `IP:PORT#备注` | 粘贴到 edgetunnel 设置页面的 **优选IP / ADD.txt** (家宽入口) |
| `output/report.json` | JSON | 全部明细: ISP/ASN/延迟/得分, 便于自己再筛 |

`output/add.txt` 里的备注就是 edgetunnel 节点名, 例如:

```
66.253.43.133:443#US 家宽 61ms 6.65MB/s
201.4.10.111:8443#US 家宽 73ms 5.43MB/s
```

> 提示: 同一批 IP 既是「住宅入口」也是「住宅出口」。
> 用在 **PROXYIP** 时, 走 CF 站点(如 ChatGPT)的出口 IP 是家宽盒子; 用在 **优选IP(ADD)** 时, 改变的只是入口链路(出口仍是 Worker 出口)。想改出口就用 PROXYIP。

## 使用方法

### 1. Fork 本仓库

Fork 后进入仓库 `Actions` 页, 如提示启用 Workflow, 点 `I understand my workflows, go ahead and enable them`。
之后每 4 小时自动跑一次, 也可以在 Actions 里手动 `Run workflow`。

### 2. 拿结果

运行完成后, 结果已经提交到仓库, 直接用 raw 链接:

```
https://raw.githubusercontent.com/<你的用户名>/<仓库名>/main/output/proxyip.txt
https://raw.githubusercontent.com/<你的用户名>/<仓库名>/main/output/add.txt
```

### 3. 填进 edgetunnel

**住宅出口 (推荐)**: Worker 后台 → 设置 → 变量, 添加/编辑 `PROXYIP`, 值为 `output/proxyip.txt` 的内容(支持多行, 每行一个 `IP:PORT`, 每次请求随机选用)。
也可以在节点路径里临时指定: `/proxyip=66.253.43.133:443`。

**家宽入口**: 打开 edgetunnel 后台设置页面 (`https://你的域名/admin`), 在「自定义优选IP / ADD.txt」编辑框里粘贴 `output/add.txt` 的内容保存即可。

## 本地运行

```bash
python scripts/optimize_us_residential.py                 # 全流程
python scripts/optimize_us_residential.py --limit 30      # 只输出前 30 个
python scripts/optimize_us_residential.py --no-probe      # 跳过探测, 纯上游数据排序
python scripts/optimize_us_residential.py --no-ipapi      # 跳过 ip-api 核验
```

仅依赖 Python 标准库 (3.10+)。

## 可调参数

| 参数 | 环境变量 | 默认 | 说明 |
|---|---|---|---|
| `--limit` | `US_RES_LIMIT` | 60 | 最终输出的 IP 数量 |
| `--max-per-subnet` | `MAX_PER_SUBNET` | 2 | 同一 /24 网段最多保留几个 |
| `--workers` | `PROBE_WORKERS` | 96 | 探测并发数 |
| `--timeout` | `PROBE_TIMEOUT` | 3.0 | 探测超时 (秒) |
| `--sni` | `PROBE_SNI` | www.cloudflare.com | 探测用的 TLS SNI |

排序分数 = `探测TLS总耗时 + 0.5 × 上游中国侧延迟`, 上游标记 `RES-fast` 的打 9 折, 存活天数作平局参考。

## 数据来源

- [Xiaobei09/proxyip](https://github.com/Xiaobei09/proxyip) - 主源, 每 2 小时实测更新的住宅 ProxyIP 池
- [PAzzxb/cf-residential-ips](https://github.com/PAzzxb/cf-residential-ips) - 快照备用源与项目思路
- [cmliu/edgetunnel](https://github.com/cmliu/edgetunnel) - 目标平台
- [ip-api.com](https://ip-api.com/) - 住宅属性批量核验 (免费额度内使用)

## 注意事项

- 上游 `RES` 标记约 6-7 成是真住宅, 所以 `ip-api` 的 `hosting=false` 核验是必须的, 不要跳过。
- 家宽盒子是热心网友贡献的公共转发节点, 存活随时会变, 依赖定时任务保持池子新鲜。
- 住宅出口仅对 Cloudflare 托管的目标站点生效 (Worker 经盒子 → CF 边缘 → 目标), 非 CF 站点仍走 Worker 直连。
- 免责声明: 本项目仅供学习研究, 请遵守当地法律法规, 不得用于违法用途。
