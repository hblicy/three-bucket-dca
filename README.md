# three-bucket-dca

页面标题：三仓定投计划  
系统模块名：DCA Tracker

当前保留三个仓位：

- BTC：周期进攻仓
- CRCL：加密金融成长仓
- QQQM + VOO：美股长期底仓

总览顶部显示 Alternative.me 的 BTC 恐惧贪婪指数。后台沿用每 5 分钟更新，
当指数 <20 或 >80 时，通过现有企业微信机器人按指数日期（UTC）每天最多提醒一次。
连续多天处于极端区间时每天提醒，等于 20 或 80 时不提醒。发送失败在当天重试，旧日期读数仅供查看。

恐惧贪婪指数左侧显示 [Cboe VIX 指数](https://www.cboe.com/tradable-products/vix/vix-historical-data/)的最新日收盘值。每次定时更新都会检查最近已收盘的美东交易日，官方数据发布后，VIX ≥ 30 发买入提醒，VIX ≤ 15 发卖出提醒。沿用现有企业微信机器人，同一交易日最多成功发送一次，发送失败会重试。官方数据延迟或获取失败时，页面保留上次读数。

## BTC 行情口径

BTC 决策卡、提醒与当前持仓估值使用币安现货 `BTCUSDT` 最新报价，接口为 `https://data-api.binance.vision/api/v3/ticker/price?symbol=BTCUSDT`，无需 API Key。页面报价标明 USDT；提醒保留币安现货来源和北京时间的采集时间；后台沿用每 5 分钟刷新，页面“刷新”会重新取价，提醒发送前也单独取价。

币安请求失败或响应交易对、价格异常时明确报错。DCA 历史指标和历史收益曲线统一使用 `BTCUSDT` 日线，通过公共 `/api/v3/klines` 接口分页读取全部可用历史，以 UTC 划分交易日。2026-10-30 实测取得 2017-08-17 起的3362根日线；页面标明历史起点，分位按币安可用历史重新计算，不能与原 Yahoo BTC-USD 全历史分位视作相同口径。评分公式、倍率和预算规则保持不变。组合汇总继续按 1 USDT ≈ 1 USD 作为参考估值。

## 美股行情口径

CRCL、QQQM 和 VOO 的展示价、提醒价与当前持仓估值使用币安 Stocks 的原始美股代码，单位为 USD。读取[币安官方股票组件](https://www.binance.com/en/stocks-price-widget)同源的公开批量快照 `https://www.binance.com/bapi/equity/v1/public/equity/symbol/get-symbols-by-param?symbols=CRCL,QQQM,VOO`，无需 API Key 或新增依赖。按源数据的市场阶段读取盘中、盘前、盘后和可用夜盘价格，不用 QQQ、SPY 或代币化证券替代原始标的。页面只展示价格，提醒保留来源及北京时间的采集时间。

同轮计算批量获取三个标的，在进程内复用 30 秒。请求超时为 10 秒；缺失或无效的标的明确报错，有效标的仍可使用同批报价。该官网公开快照没有源成交时间字段，记录的是本次取价时间，不能把 `t`（STOCK/ETF 类型）当成时间戳；官网接口结构变化会明确报错，不回退为 Yahoo 实时报价。

CRCL、QQQM、VOO 的历史价格指标和收益曲线改用 FMP `historical-price-eod/full` 日线的 `close`，保留拆股复权、未计分红再投资的收盘价口径。使用原始标的代码，当前套餐按近5年范围读取；超出套餐范围明确报错。同一进程按标的缓存15分钟，避免仪表盘和多个收益曲线重复下载；调用方取得独立数据副本。

QQQM 的 PE 来自 Invesco 官方 QQQ 基金特征接口，使用 `priceToEarningsRatio`，不使用前瞻 PE。保留25/35的分层阈值和10个月均线降档规则。页面显示官方来源及披露日期；这是基金披露数据，不是每日实时估值。披露日期超过35天或源暂不可用且没有有效缓存时，不生成 QQQM 正式建议；行情和历史收益曲线仍可独立读取。

运行时不再导入 yfinance，也不访问 Yahoo。现有 `data/yfinance_cache/` 目录仅保留为已迁移 PE 与 BTC 减半状态的文件位置，无需删除或改名。切换后使用新的仪表盘与收益曲线缓存键，保留旧缓存和所有交易记录，不将旧 Yahoo 结果当作新来源的实时结果。

## 配置文件

本地运行和 VPS systemd 部署使用的配置模板不同：

- `.env.example`：本地开发模板。复制成项目根目录 `.env` 后，`python app.py` 会读取它。
- `deploy/three-bucket-dca.env.example`：Linux systemd 部署模板。首次部署时可复制为 `/home/ubuntu/three-bucket-dca/three-bucket-dca.env`，systemd 服务会读取它。

实际生效文件：

- 本地：当前项目目录下的 `.env`
- VPS systemd：`/home/ubuntu/three-bucket-dca/three-bucket-dca.env`

关键配置：

```env
DCA_WRITE_TOKEN=change-me
DCA_READ_TOKEN=
FMP_API_KEY=你的FMP_API_Key
WEWORK_BOT_WEBHOOK=https://example.com/CHANGE_ME
DCA_DB_PATH=data/dca_tracker.db
DCA_HOST=127.0.0.1
DCA_PORT=8020
BTC_BASE_AMOUNT=100
CRCL_BASE_AMOUNT=100
US_INDEX_MONTHLY_AMOUNT=500
DCA_UPDATE_MIGRATE_LEGACY=false
```

说明：

- `DCA_WRITE_TOKEN`：新增、编辑、删除交易时需要输入。部署前必须改成强随机值。
- `DCA_READ_TOKEN`：可选。为空时读接口开放；配置后前端会提示输入读 token。
- `FMP_API_KEY`：美股历史行情必需，可复用 AIStockRadar 已验证的 Starter Key。生产配置写入 `three-bucket-dca.env`，不要覆盖现有Token、预算和数据库路径。
- `WEWORK_BOT_WEBHOOK`：企业微信机器人 webhook。
- `DCA_UPDATE_MIGRATE_LEGACY`：默认 `false`。定时更新不重复迁移旧库，避免覆盖三仓里已编辑的记录。

## 本地运行

```bash
cd three-bucket-dca
copy .env.example .env
pip install -r requirements.txt
python scripts/migrate_legacy.py
python app.py
```

访问：

```text
http://127.0.0.1:8020
```

## VPS Linux 部署

现有97服务器升级时，先停止服务及更新定时器，对代码和数据库做备份，再应用增量补丁；不要重新运行旧库迁移或覆盖环境模板。把 `FMP_API_KEY` 加入现有的 `/home/ubuntu/three-bucket-dca/three-bucket-dca.env` 后，再启动服务和定时器。当前报价仍用币安，美股日线用 FMP，QQQ PE 用 Invesco；无需52机器代理，也不需要改域名、Nginx或数据库表结构。

推荐部署目录：

```text
/home/ubuntu/three-bucket-dca
```

推荐 systemd 环境文件：

```text
/home/ubuntu/three-bucket-dca/three-bucket-dca.env
```

### 1. 上传项目

将本项目上传到：

```bash
/home/ubuntu/three-bucket-dca
```

### 2. 安装依赖

```bash
cd /home/ubuntu/three-bucket-dca
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. 配置环境变量

```bash
cp deploy/three-bucket-dca.env.example three-bucket-dca.env
nano three-bucket-dca.env
```

按实际情况修改：

```env
DCA_WRITE_TOKEN=换成强随机token
DCA_READ_TOKEN=
WEWORK_BOT_WEBHOOK=你的企业微信webhook

DCA_DB_PATH=data/dca_tracker.db
DCA_HOST=127.0.0.1
DCA_PORT=8020

BTC_BASE_AMOUNT=100
CRCL_BASE_AMOUNT=100
US_INDEX_MONTHLY_AMOUNT=500
DCA_UPDATE_MIGRATE_LEGACY=false

LEGACY_BTC_DB=/opt/BTC_DDCA_old999/data/investments.db
LEGACY_CRCL_DB=/opt/CRCL_DCA/crcl_investments.db
LEGACY_US_INDEX_DB=/opt/US_INDEX_DCA/index_dca.db
```

如果不用 Nginx、想直接公网访问，可将 `DCA_HOST` 改为 `0.0.0.0`。更推荐保留 `127.0.0.1`，用 Nginx 反向代理。

### 4. 手动迁移旧数据库

确认 `/home/ubuntu/three-bucket-dca/three-bucket-dca.env` 里的 `LEGACY_*_DB` 路径正确后执行：

```bash
cd /home/ubuntu/three-bucket-dca
set -a
source three-bucket-dca.env
set +a
source .venv/bin/activate
python scripts/migrate_legacy.py
python scripts/update.py
```

### 5. 安装 systemd 服务

systemd 文件在 `deploy/` 目录：

- `three-bucket-dca.service`
- `three-bucket-dca-update.service`
- `three-bucket-dca-update.timer`
- `three-bucket-dca-halving.service`
- `three-bucket-dca-halving.timer`

服务使用现有的 `ubuntu` 用户。确保项目目录归该用户所有：

```bash
sudo chown -R ubuntu:ubuntu /home/ubuntu/three-bucket-dca
```

安装并启动：

```bash
sudo cp deploy/three-bucket-dca.service /etc/systemd/system/
sudo cp deploy/three-bucket-dca-update.service /etc/systemd/system/
sudo cp deploy/three-bucket-dca-update.timer /etc/systemd/system/
sudo cp deploy/three-bucket-dca-halving.service /etc/systemd/system/
sudo cp deploy/three-bucket-dca-halving.timer /etc/systemd/system/

sudo systemctl daemon-reload
sudo systemctl enable three-bucket-dca.service
sudo systemctl enable three-bucket-dca-update.timer
sudo systemctl enable three-bucket-dca-halving.timer

sudo systemctl start three-bucket-dca.service
sudo systemctl start three-bucket-dca-update.timer
sudo systemctl start three-bucket-dca-halving.timer
```

### 6. 检查状态

```bash
sudo systemctl status three-bucket-dca.service
sudo systemctl status three-bucket-dca-update.timer
sudo systemctl status three-bucket-dca-halving.timer
curl http://127.0.0.1:8020/api/health
```

查看定时更新日志：

```bash
sudo journalctl -u three-bucket-dca-update.service -f
```

## VPS 安全更新

项目数据库位于被 Git 忽略的 `data/`，环境文件 `three-bucket-dca.env` 也已被忽略；正常的 `git pull --ff-only` 不会覆盖它们。使用安全更新脚本执行停服、状态确认和数据库备份，全部成功后才会拉取代码：

```bash
cd /home/ubuntu/three-bucket-dca
bash scripts/safe_update.sh
```

脚本启用 `set -euo pipefail`。环境文件和 Python 虚拟环境会在停服前检查；任一服务未能停止或 SQLite 备份未实际生成时，更新都会立即中止，不会继续执行 `git pull`。停服后的拉取、依赖安装或 systemd 更新失败时，脚本会尝试恢复更新前正在运行的服务和定时器。更新时不要重新复制环境模板，不要删除 `data/` 或 `backups/`，也不要执行会清理被忽略文件的 `git clean -fdx`。保持 `DCA_UPDATE_MIGRATE_LEGACY=false`；安全更新脚本不会运行迁移，只有需要补导旧库时才手工运行迁移脚本，脚本会先备份现有数据库，且不会覆盖已经导入并编辑过的交易。

## 自动更新和提醒

完整数据更新定时器每 5 分钟运行一次：

```bash
python scripts/update.py
```

默认行为：

- 刷新 dashboard 缓存。
- 刷新收益曲线缓存。页面按北京时间显示到当天。净投入为累计买入额减累计卖出额，总盈亏为市值减净投入，收益率为总盈亏除以累计买入额。持仓均价按剩余持仓的移动加权成本计算。
- 在定投日发送企业微信提醒。
- 不重新迁移旧数据库。

微策略 BTC 持仓均价由上述后台任务每天检查一次，通过已安装的 Chrome/Chromium 无头读取 `https://www.strategy.com/ledger` 的 `__NEXT_DATA__.props.pageProps.bitcoinData`，取最新披露记录的 `average_price`。这是累计均价；`purchase_price` 是单笔买入价，不用于该展示。页面日期为账本披露日。

Linux 运行环境需要在 PATH 中提供 `google-chrome`、`google-chrome-stable`、`chromium` 或 `chromium-browser`；Windows 开发环境也支持标准安装目录中的 Chrome。浏览器以运行服务的普通用户执行，保留默认沙箱；本次不新增 Python 依赖。部署前应以同一用户确认 `google-chrome --version` 或 `chromium --version` 可用。

网页和手动刷新只读取均价缓存，不会启动浏览器；首次缓存由后台更新任务生成。采集失败保留最后有效值和披露日期，记录调用链并提示更新失败；失败尝试也记录每天的检查时间，避免每 5 分钟重复启动浏览器。旧版链研社缓存会保留到首次官方采集成功。浏览器采集上限为 90 秒；官网结构或访问策略改变时会明确报错，不用逐笔流水推算替代官方均价。

交易写入会立即失效总览和曲线缓存。曲线缓存 15 分钟内可复用，行情更新失败时会提示并展示当前交易记录对应的上次有效曲线。手动刷新也会重新获取行情。QQQM 在 FMP 发布已确认的月末收盘价后计算当月信号。

BTC 减半状态由独立轻量定时器每 1 分钟检查一次。距离目标区块较远时仍复用 6 小时缓存；接近目标区块或不足 6 个确认时按 1 分钟缓存复核，达到 6 个确认后固定最终结果。该任务只更新减半状态缓存，不重复下载完整行情或刷新收益曲线。

如果确实需要定时更新时顺带迁移旧库，可设置：

```env
DCA_UPDATE_MIGRATE_LEGACY=true
```

更推荐手动执行：

```bash
python scripts/migrate_legacy.py
```

## Nginx 反向代理示例

Web 服务使用 `--no-proxy-headers` 保留连接来源。Nginx 通过回环地址连接应用并覆盖 `X-Real-IP`，应用仅从回环代理读取该头，用作写操作限流的客户端地址。

```nginx
server {
    listen 80;
    server_name your-domain.com;

    location / {
        proxy_pass http://127.0.0.1:8020;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

然后：

```bash
sudo nginx -t
sudo systemctl reload nginx
```
