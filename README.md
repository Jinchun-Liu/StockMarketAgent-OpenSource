# StockMarketAgent

StockMarketAgent 是面向 A 股研究与纸面验证的工作台。输入一个财务问题，限定可用材料和信息截点，研究过程中可以补充要求或暂停。报告将结论、计算和原表位置放在一起。需要日后验证的判断可以单独保存。

## 本地运行

### 无密钥演示

使用 Python 3.12、uv 和 GNU Make，在仓库根目录执行以下命令。首次安装需要下载依赖。安装后，合成演示与评测均可离线运行，无需数据库、Docker 或模型密钥。

```sh
uv sync --frozen --extra dev
uv run make demo
uv run python scripts/evaluate_v3_research.py
```

演示包含来源授权拒绝、远川制造更正前后的报告、部分交付、检查点恢复和判断核验。评测脚本向标准输出写入 JSONL，每组一行 JSON，适合保留分组结果和失败明细。

### Docker 工作台

使用带 Compose 插件的 Docker。在仓库根目录启动独立项目，等待数据库迁移和健康检查完成。首次构建需要访问容器镜像仓库、PyPI 和 npm。

```sh
docker compose -p sma_local -f deploy/compose.yaml up -d --build
docker compose -p sma_local -f deploy/compose.yaml ps -a
docker compose -p sma_local -f deploy/compose.yaml port web 3000
docker compose -p sma_local -f deploy/compose.yaml port api 8000
```

给第一条端口查询返回的地址加上 `http://`，在浏览器中打开。第二条返回 API 地址，可访问 `/api/v1/health/live`。默认仅在回环地址分配空闲端口，允许多个项目并存。一次性任务 `seaweedfs-configure` 与 `migrate` 应以 0 退出。迁移终点为 `20261215_0022`。

需要固定地址时，使用 Compose 2.24.4 或更高版本，在启动和管理命令中追加第二个配置文件。默认 Web 端口为 3000，API 端口为 8000，可通过环境变量 `WEB_PORT`、`API_PORT` 修改。

```sh
docker compose -p sma_local -f deploy/compose.yaml -f deploy/compose.ports.yaml up -d --build
```

停止默认项目并保留数据库和对象卷，请运行 `docker compose -p sma_local -f deploy/compose.yaml down`。只有在确定要清空该项目的全部本地数据时才追加 `-v`。

## 从问题到复盘

以下示例使用虚构公司「远川制造」的合成合并报表，金额单位为百万元。

1. **提问。** 在「新研究」选择「读最新财报」，或用「示例录音」转写并校对问题。输入「远川制造今年前三季度利润增长，经营现金净流量为什么减少？」。在「范围与方法」选择只看正式披露、一页摘要，将信息截点设为北京时间 2026-10-29 15:00，确认对象后发送。
2. **干预。** 任务运行时可以补充「把票据和应收账款分开看」，也可以暂停和恢复。经营性应收项目的范围比应收账款更广。缺少票据明细和应收账龄时，无法由现金减少推出客户拖欠。
3. **复算。** 摘要中利润增加 20，经营现金净流量减少 38。展开瀑布图和等价表格，按顺序复算 `110 + 20 − 55 − 8 + 7 − 2 = 72`。选择 −55 核查披露版本、页码、表格坐标和 `evidence_id`。现金净流量与净利润之比由 110% 降至 72 / 120 = 60%，下降 50 个百分点。
4. **追问与更正。** 先在报告内追问「这能证明客户拖欠吗」，需要新证据时再用「继续调查」核对范围和预算。将截点改为 2026-11-03 15:00 后重新研究，更正后的现金净流量为 78，比率为 65%。原截点仍应显示 72 和 60%。
5. **跟踪。** 保存「全年合并净利润为正时，经营现金净流量与净利润之比至少达到 90%」，填入事前概率 0.65。在「跟踪与复盘」选择合成年报回放。144 / 160 正好达到 90%，单项 Brier 分数为 0.1225。净利润为负时，判断不适用。比率达标仍不能解释回款原因。

## 服务如何协作

```mermaid
flowchart LR
  Web[Next.js 工作台] <-->|同源代理| API[FastAPI /api/v1 · v2 · v3]
  API <--> DB[(PostgreSQL 16 + pgvector)]
  DB -->|事务发件箱| Scheduler[调度器]
  Scheduler -->|研究、核验、清理| Broker[Valkey]
  Broker --> Worker[Celery Worker]
  Worker <--> DB
  Worker --> Harness[Python 研究编排]
  Harness --> Offline[确定性离线执行]
  Harness -.授权后.-> Model[gpt-6.3-astra · Responses API]
  Worker -.平台对象存储.-> S3[(SeaweedFS / S3)]
```

工作台通过同源路径调用 API。Next.js 在构建时写入容器内的 API 地址。数据库按模块和所有者隔离记录，调度器转发已提交的任务并触发到期核验与清理。Celery 执行研究，按检查点恢复进度。公开配置默认使用本地演示身份和合成资料。v3 演示在 PostgreSQL 中保存附件解析结果。SeaweedFS 提供平台对象存储服务。

## 可复核的检查

`uv run make public-check` 检查仓库策略、来源权限、架构与注册表、生成契约、静态类型、十组公开测试和演示。数据库集成测试与前端检查独立执行。本次候选验证通过了 106 项公开测试、187 项 v3 单元与契约测试、36 项数据库集成测试、26 项迁移测试和 92 项前端单元测试。前端可在 `apps/web` 运行 `npm ci`，再依次使用 `npm run` 执行 `api-types:check`、`web-boundary:check`、`lint`、`typecheck`、`test`、`build`。

离线集有 60 个不同问题，原文定位、跨表计算、异常归因、同行比较、事件更正、资料不足或权限冲突各 10 题。四组在同一套合成问题上运行。A、B 使用模拟的固定流程，C 使用动态规划，D 在 C 上加入截点前可用的经验。

| 离线组别 | 可答题完成 | 支持的事实 | 核心计算 | 引用 | 正确处理缺口 | 边界违规 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| A、B（各组） | 50/50 | 1070/1070 | 59/59 | 167/167 | 10/10 | 0 |
| C、D（各组） | 50/50 | 824/824 | 59/59 | 167/167 | 10/10 | 0 |

这些数字衡量合成样例上的自动检查。真实模型之间的差异、真实来源质量、用户阅读效率与前向预测效果仍需独立验证。

## 数据、授权与许可

本仓库是 Apache-2.0 公开源码分发版。公开仓库不继承原作者的账号、私有部署或来源授权。项目仅用于研究和纸面验证，不接入真实下单、不自动交易、不承诺收益。R1–R6 研究来源维持 `DEV_ONLY/UNVERIFIED` 标签，R7 来源授权失败关闭。缺少权限时返回 `blocked_rights`。

完整股票搜索及部分历史集成测试依赖另行授权的证券目录快照。该快照未随源码分发。数据准备与分发限制见[公开源码说明](docs/public-source-distribution.md)。模型权重、原始数据、私人研究报告和密钥不随仓库分发。

贡献前请阅读 [AGENTS.md](AGENTS.md)、[贡献指南](CONTRIBUTING.md)、[接口规范](docs/architecture/interface-standards.md)与[安全政策](SECURITY.md)。代码采用 [Apache License 2.0](LICENSE)。第三方许可见 [NOTICE](NOTICE) 与 [THIRD_PARTY.md](THIRD_PARTY.md)。代码许可不授予第三方数据、API、模型权重或商标的使用权。
