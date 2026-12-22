# anomaly-detection

用于发现静默故障的 Prometheus 边车（sidecar），例如 HTTP 全部返回 200，而 LLM 的输出长度却骤降。

[English](README.md) | [한국어](README.ko.md) | 简体中文

## 功能

它执行你的 PromQL 查询，为返回的每条时间序列维护一个模型，并把 `anomaly_score` 作为普通的 Prometheus 指标暴露出来，像其他指标一样抓取和告警即可。它适用于这样的指标：多低才算“过低”取决于一天中的时段或该序列的日常表现，因此很难设定一个固定阈值。任何提供 Prometheus HTTP API 的存储都可以读取，例如 Prometheus、VictoriaMetrics、Thanos 和 Mimir。

```text
 Prometheus-compatible API          anomaly-detection                    your store
 (query_range at start,    --->  one model per series      --->   scrapes /metrics
  instant query every            score, expected, band             alerts on anomaly_score
  interval)
```

查询失败或结果为空时，绝不会当作 0 处理。

## 运行演示

需要带 Compose 的 Docker。目前还没有公开的容器镜像，首次运行时会在本地构建。启动后有一个数据生成器、一个 Prometheus 和一个检测器，并带有 21 天的合成历史数据。

```sh
git clone https://github.com/youjin1ee/anomaly-detection.git
cd anomaly-detection/examples/compose
docker compose up -d --build
# Repeat until it returns four series with value 1.
curl -Gs localhost:9090/api/v1/query --data-urlencode 'query=anomaly_detector_ready'
# Inject a 15 minute drop in the request rate.
curl -X POST 'localhost:9100/fault?kind=request_drop&seconds=900'
# Wait a minute or two, then read the score.
curl -Gs localhost:9090/api/v1/query --data-urlencode 'query=anomaly_score{detector="request_rate_drop"}'
```

演示使用本机回环端口 9090、9100 和 8080。

## 接入自己的存储

```sh
docker compose down -v   # stop the demo, it uses port 8080 too
cd ../quickstart
# Edit config.yaml: replace the query with one of your own metrics.
export METRICS_URL=http://host.docker.internal:9090   # a store on this machine
docker compose build
docker compose run --rm detector validate --config /etc/anomaly-detection/config.yaml --check
docker compose up -d
```

`validate --check` 只做读取。它会针对每个检测器说明存储是否有响应、历史数据是否充足，以及大约何时开始打分。在 Linux 上，仅监听 `127.0.0.1` 的存储无法用这种方式访问。这种情况以及 Kubernetes、从源码用 Python 运行、认证和故障排查，见[安装指南](docs/setup.md)。

## 需要多少历史数据

样本数量不够之前，模型**不会给出分数**。每个检测器在启动时会从你的存储读取历史数据，所以**如果存储里已经有历史数据，就无需等待**。下表的样本数按默认的 `interval: 60s` 计算。

| 模型（`model:`） | 给出首个分数前的最低要求 | 建议 `backfill` | 默认 `backfill` |
|---|---|---|---|
| `ensemble`（没有 `model` 段） | **5 天**（7201 个样本） | `7d` | `7d` |
| `seasonal`，按天 | **2 天**（2873 个样本） | `7d` | `15d` |
| `seasonal`，仅按周 | **14 天**（20153 个样本） | `15d` 或更长 | `15d` |
| `awsrcf`（需要 JVM） | 65 个样本（65m） | `1d` | `1d` |
| `rcf` | 1061 个样本（17h41m） | `1d` | `1d` |
| `subpca` | 272 个样本（4h32m） | `1d` | `1d` |
| `static` | 1 个样本 | 任意 | `1d` |

- **历史数据少于最低要求时**，该序列没有 `anomaly_score`，`anomaly_detector_ready` 为 0。检测器会继续从实时样本中学习，但不保存任何状态：重启后只能从 `backfill` 读到的数据重新开始。
- **存储的数据保留时长至少要覆盖 backfill。** Prometheus 默认保留 15 天。
- 如果设置了 `defaults.backfill`，它会覆盖最后一列的所有默认值。

详见[安装指南](docs/setup.md#how-much-history-do-i-need)。

## 基准测试

**在 NAB 数据集的 warning 告警上，默认集成模型检出的事件比例与 rrcf 相近（63% 对 64%），误报约为其一半（每条序列每天 0.16 次对 0.31 次）。** 在其他数据集和 critical 告警上结果互有优劣，详见下文。

在三个公开数据集上，把默认的 `ensemble` 与单一模型做对比，逐个样本回放。warning 告警指分数达到 0.5 及以上，critical 告警指 0.9 及以上。这里要求连续 3 个样本超过阈值才算一次告警。

![F1 by data set and method](docs/assets/benchmark-f1.png)

越靠右越好。横线是 95% 区间，重叠较多时，差异可能并不真实存在。实心标记应用了规则层，空心标记没有应用。

![Detection against false alerts](docs/assets/benchmark-tradeoff.png)

越靠左上越好，即发现的事件更多、误报更少。各子图的横轴刻度不同，只应在同一子图内比较。

NAB 上的 warning 告警（56 条序列，100 个带标注的事件）：

| 方法 | F1 [95% 区间] | 检出事件比例（召回率） | 每条序列每天的误报数 |
|---|---|---|---|
| **ensemble（默认）** | **0.374** [0.318, 0.451] | 0.633 | 0.161 |
| AWS RCF | 0.285 [0.240, 0.344] | 0.740 | 0.365 |
| rrcf | 0.279 [0.233, 0.333] | 0.643 | 0.311 |
| Sub-PCA | 0.257 [0.213, 0.315] | 0.680 | 0.416 |
| seasonal | 0.284 [0.231, 0.348] | 0.510 | 0.237 |
| 静态阈值 | 0.282 [0.204, 0.370] | 0.230 | 0.033 |

在这组对比中，默认配置的 F1 是这六种方法里最高的。它的召回率与 rrcf 接近，误报大约只有一半。AWS RCF 和 Sub-PCA 检出的事件更多，但误报也更多；静态阈值的误报少得多，但检出的事件也少得多。绝对数值并不高：精确率为 0.27，也就是说大多数 warning 告警对不上任何标注事件。

**它并非在所有情况下都更好：**

- NAB 上的 critical 告警，与另外五种方法均无显著差异。
- 在 SMD 的 critical 告警（6 台和 28 台机器）以及 SMD 28 台机器的 warning 告警上，Sub-PCA 优于它。
- 在 SMD 28 台机器的 warning 告警上，静态阈值优于它。
- 在 PSM 的 critical 告警上，rrcf、Sub-PCA、AWS RCF 和 seasonal 的点估计更高（PSM 只有一台机器，因此没有区间）。
- 只看所有方法都能发出告警的 46 个 NAB 文件时（这项检查是在看到结果之后做的），它在 warning 告警上相对静态阈值的优势不再显著。
- **这不是样本外评估。** 默认配置的选取部分用到了这些数据集，结果对它有利。
- 这些数据集并不是 Prometheus 服务指标，本基准也没有测试上文所说的静默故障场景。
- 这里的单一模型是只含该成员的 ensemble，因此校准和告警规则相同。它与边车中的 `model: rcf` 或 `model: seasonal` 并不一样。

每个样本的 CPU 耗时：ensemble 为 0.194 ms，rrcf 为 5.18 ms（一条 1 分钟间隔的 SMD 序列，ARM64 Linux，仅用 CPU）。完整表格、方法和复现步骤见 [docs/benchmark.md](docs/benchmark.md)。

## 配置

```yaml
datasource:
  url: http://prometheus:9090
detectors:
  - name: request_rate_drop
    query: sum(rate(http_requests_total[5m]))   # aggregate: one model per returned series
    direction: below                            # above | below | both
    min_expected: 1                             # ignore drops in quiet hours
    # No model section: the default ensemble.
```

主要指标如下，都带有 `detector` 标签以及原序列的标签。

| 指标 | 含义 |
|---|---|
| `anomaly_score` | 0 表示正常，1 表示确定异常 |
| `anomaly_tier` | 仅 ensemble：0 无，1 warning 告警，2 critical 告警 |
| `anomaly_value`、`anomaly_expected` | 参与打分的值，以及模型的期望值 |
| `anomaly_upper_band`、`anomaly_lower_band` | 期望区间，仅能给出区间的模型才有（ensemble 没有） |
| `anomaly_detector_ready` | 已打分为 1；预热中或没有新数据时为 0 |

```yaml
groups:
  - name: anomaly-detection
    rules:
      - alert: MetricAnomaly
        expr: anomaly_tier >= 1     # 2 for critical alerts only
        for: 3m
        labels: {severity: warning}
        annotations:
          summary: "{{ $labels.detector }} is outside its expected range"
```

没有新数据的序列不会被导出，因此还需要为数据中断单独设置告警。全部选项、指标和告警规则见[参考文档](docs/reference.md)。

## 模型

默认的 `ensemble` 对 AWS Random Cut Forest、Sub-PCA 和由预热数据得出的上下限三者的校准分数取平均；对有日周期的序列，还会把季节性模型纳入平均。也可以只选用单一模型：`seasonal`、`rcf`、`subpca`、`awsrcf`、`static`，或实验性的 `tspulse` 和 `toto`。参见[模型说明](docs/reference.md#models)。

## 局限

- 一条序列对应一个模型：不做多变量检测，也不做根因分析。
- 不保存状态。重启后会重新读取 backfill。
- 持续时间足够长的故障会被当作新的常态。
- 序列消失不会被报告为异常，请使用 `absent_over_time`。
- 分数不是概率。阈值需要用你自己的数据检验。
- AWS RCF 成员需要 JVM，容器镜像里已经自带。
- `/metrics` 没有认证。

完整列表见[参考文档](docs/reference.md#limitations)。

## 文档

- [安装指南](docs/setup.md)：Docker、Kubernetes、Python、存储配置、故障排查
- [参考文档](docs/reference.md)：配置、模型、指标、告警
- [基准测试](docs/benchmark.md)、[评估方法与工具](docs/evaluation.md)
- [设计笔记](docs/design.md)（`docs/results/` 下的部分结果文档为韩文）

链接的文档均为英文。

## 许可证

Apache-2.0，见 [LICENSE](LICENSE)。
