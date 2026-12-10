# 费用报销中台

把零散发来的**发票和支付截图**，整理成财务可直接受理的台账。
通过飞书等 IM 收材料、对话确认、产出表格；另有数据后台可查看与编辑。

- **零散存储** — 随时发，收到即识别入库，回执当场告诉你认成了什么
- **按需整理** — 一句「整理 7-8 月报销」，自动组批、配对发票、算账
- **查漏补缺** — 缺发票、缺截图、缺必填信息，主动追问
- **专用模版** — 通用数据处理 + 专用模版转化，两层分离，可支持多份模版

## 代码与镜像分两处托管

| | 代码 | 镜像 | 适合 |
|---|---|---|---|
| GitHub | `github.com/PMJ520/ai-baoxiao-reimburse-bot` | `ghcr.io/pmj520/…` | 海外网络 |
| CNB | `cnb.cool/hy-team/mj-public/ai-baoxiao-reimburse-bot` | `docker.cnb.cool/hy-team/…` | 国内网络 |

两边代码一致。**镜像源不用你选**——安装脚本会实测两个地址的连通性和延迟，
自动用更快的那个；拉取失败还会自动换另一个源重试。想手动指定用
`--registry ghcr|cnb`。

镜像架构有差别，脚本会自动处理：

| 源 | 架构 |
|---|---|
| ghcr.io | amd64 + arm64 |
| docker.cnb.cool | 仅 amd64 |

CNB 的构建容器不允许 buildx 所需的特权操作（挂载 sysfs 被拒），跨架构在那边
构建不出来。所以 **ARM 机器（Apple Silicon、ARM 服务器）会被自动引到 ghcr**，
不会拉到一半报 "no matching manifest"——那个错误看不出是架构问题。

## 一键安装

**国内网络**

```bash
curl -fsSL https://cnb.cool/hy-team/mj-public/ai-baoxiao-reimburse-bot/-/git/raw/main/install.sh | bash
```

**海外网络**

```bash
curl -fsSL https://raw.githubusercontent.com/PMJ520/ai-baoxiao-reimburse-bot/main/install.sh | bash
```

**Windows（PowerShell）**

```powershell
# 国内
irm https://cnb.cool/hy-team/mj-public/ai-baoxiao-reimburse-bot/-/git/raw/main/install.ps1 | iex
# 海外
irm https://raw.githubusercontent.com/PMJ520/ai-baoxiao-reimburse-bot/main/install.ps1 | iex
```

脚本自己会按顺序尝试 CNB、GitHub、jsDelivr 三个源取模板，哪个通用哪个，
所以两条命令其实都能用，上面只是按常见情况给了首选。

实在拉不到脚本时（公司网络限制等），克隆下来跑也一样：

```bash
git clone https://cnb.cool/hy-team/mj-public/ai-baoxiao-reimburse-bot.git
cd ai-baoxiao-reimburse-bot && ./install.sh --host <你的IP或域名>
```
> 克隆一次把源码都带下来，后续全走本地文件。

带参数安装：

```bash
# 内网 IP 访问（纯 HTTP，不签证书）
curl -fsSL ... | bash -s -- --host 192.168.1.100 --port 8000

# 公网域名（Caddy 自动签 HTTPS）
curl -fsSL ... | bash -s -- --host hub.example.com \
     --llm claude --llm-key sk-xxx \
     --feishu-app-id cli_xxx --feishu-app-secret xxx
```

安装脚本会：检测并按需安装 Docker → 判断访问方式 → 生成配置 →
拉取镜像 → 启动 → **输出后台地址与账号密码**。

可重复运行，已完成的步骤会跳过，**重跑不会冲掉已有密码**。

## 访问方式与证书

传入的地址是 IP 还是域名，脚本会自动判断：

| 传入 | 证书 | 说明 |
|---|---|---|
| `192.168.1.100`、`localhost` | 纯 HTTP | 内网自用，不折腾证书 |
| 公网域名且解析指向本机 | Let's Encrypt 自动签 | Caddy 全自动续期 |
| 域名在公网、服务在内网 | `--tls dns` | DNS-01 挑战，仍拿真证书 |

域名模式会**预先校验解析是否指向本机**——不做这步，证书签发失败时
只会看到一堆 ACME 报错，根本看不出是 DNS 没配。

## 日常管理

```bash
./expense-hub start|stop|restart|status|logs|info|update|backup|uninstall
```

`start` 与 `restart` 会在健康检查通过后打印后台地址与账密。
凭据只打印在终端、不写入容器日志，避免被日志收集系统采走。
不想每次打印可设 `PRINT_CREDENTIALS_ON_START=false`，改用 `./expense-hub info` 查看。

`backup` 打包数据目录——SQLite 是单文件，连同原件一起压缩即可完整还原。

## 文字识别

三级自动降级，无需配置：

| 优先级 | 引擎 | 速度 | 适用 |
|---|---|---|---|
| 1 | macOS Vision | 约 0.4 秒/张 | 仅 macOS（本地开发） |
| 2 | **RapidOCR** | 约 1.1 秒/张 | **容器内主力**，跨平台 |
| 3 | 交给 AI 读图 | 较慢 | 兜底，任何环境可用 |

容器内没有 macOS Vision，RapidOCR 是主力，**已实测 20/20 金额与时间全对**。

识别结果始终与发票金额交叉验证，读错会在核对环节暴露。

## 架构

```
IM 适配层     飞书长连接（出站连接，内网无需公网入口）
对话编排      LLM：意图识别、明细提议、逐项确认
核心管线      通用数据处理（OCR/解析/匹配/核对） + 专用模版转化
存储          SQLite（元数据） + 文件系统（原件）
数据后台      文件 / 条目 / 批次 / 模版 管理
```

**分界线**：模型只判断「这笔钱花在什么事上」；金额、时间、凭证关系
全部由确定性代码计算，不经模型的手。模型也不许编造人数、客户姓名等
它无从得知的信息，只能标成待补占位。

对话模型可配置：`claude` 或 `openai`（通义、DeepSeek、智谱等 OpenAI
兼容端点通用）。

## 汇总开票

一张发票常覆盖多笔支付（如按城市按周期开票）。处理方式：

- **有辅助单据时**（如行程单）用其明细精确分摊，自动完成
- **没有时不猜**，列出候选交用户指定

刻意不做子集和自动匹配——实测它会凑出金额恰好、构成却完全错误的组合，
对财务数据而言这种「看似正确的错误」比匹配不上危险得多。

## 材料交叉核对与去重

整理时会同时检查行程单和支付截图，分别列出已匹配、缺支付截图、缺行程、
匹配有歧义和识别不完整的记录。例如 30 条行程只有 20 张对应截图时，
另外 10 条也会逐条列出，由你决定是否报销，不会静默漏掉。

聊天中可直接操作：

```text
核对 21,22 纳入
核对 23 排除
核对 24 暂缓
核对 全部 纳入
配对 3 25
```

「全部」只处理当前待决定的候选；「配对 3 25」表示确认支付候选 3 与行程候选 25
是同一笔。也可以在后台的批次详情逐笔操作、查看原件，或人工订正未识别完整的行程。
候选序号保持稳定，导出表只为纳入的条目连续编号。
在聊天中补传材料会自动更新当前未完成批次，回复「核对」可查看新结果；
通过其他入口补传后，也可在后台点击「补传后重新核对」。已填写的明细与人工决定会保留。

「排除」会留存决定，后续整理不再自动纳入；「暂缓」保留材料，下次仍可整理。
只有行程的条目须经你确认才纳入，金额来源及缺截图情况会写入数据表和交付清单。
缺金额、缺消费时间或仍有未决定条目时，会阻止出表并指出需要处理的记录。

支付截图先按文件内容去重，再按支付平台、编号类型和订单号核对同一交易。
重新截图或压缩后重发也不会因为文件不同而重复计费，其他原件仍会保留。
订单相同但金额、时间冲突，或旧记录无法确定编号类型时，会要求人工复核；
可在文件详情确认同一交易或不同交易。未识别出订单号时，金额和时间相近只提示疑似重复。

最终出表会检查并占用支付与行程，防止多个草稿重复报销。汇总发票按实际分摊金额
扣减剩余额度，可以在后续批次处理暂缓记录。已完成的批次锁定，重复请求返回原有产出。

升级启动时会自动创建新增表，并根据已有解析结果补建订单关系；旧草稿首次打开时
补齐交叉核对候选，保留已填写的明细。现有原件和原表不需要手动迁移。
会话签名已绑定当前密码，修改密码会立即撤销所有旧会话；本次升级后需重新登录后台。

## 开发

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
DATA_DIR=./data API_TOKEN=dev .venv/bin/uvicorn app.main:app --reload
```

本地回归测试使用临时数据库和材料，不连接 IM、OCR 或模型服务：

```bash
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python scripts/check_deps.py
```

本地构建镜像：`./install.sh --build --host localhost`

## 许可

[PolyForm Noncommercial License 1.0.0](LICENSE)

可以自由查看、修改、分发和**非商业使用**——个人使用、学习研究、
公益组织与政府机构使用都在许可范围内。

**商业使用需要单独授权**，请联系 <1314@520.kim>。

需要注意：这不是 OSI 认可的开源许可证（开源的定义要求不得限制使用领域，
包括商业领域），准确的说法是"源码可得"。如果你需要在公司里用，
先来谈授权，别直接上。
