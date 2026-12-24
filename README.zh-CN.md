# anomaly-detection-sidecar

[English](README.md) | [한국어](README.ko.md) | 简体中文

anomaly-detection-sidecar 是一个为 Prometheus 增加异常检测能力的 sidecar。它会学习每个指标平时的规律，并输出可以直接用于告警的异常分数。

它针对的是不会报错的故障：请求全部返回 200，延迟也正常，但 LLM 只回了两个 token 就结束，或者流量少了一半。

```text
Prometheus  --- PromQL --->  anomaly-detection-sidecar  --- /metrics --->  Prometheus  --->  Alertmanager
```

- 不用逐个指标设置阈值，直接从 Prometheus 已有的历史数据中学习。
- 不需要运维新的系统。分数就是普通指标，现有的告警规则和仪表盘照常使用。
- 告警分为 warning 和 critical 两级，可以只在严重时才通知值班人员。
- 支持所有兼容 Prometheus HTTP API 的存储，例如 VictoriaMetrics、Thanos 和 Mimir。

## 快速开始

演示环境包含 Prometheus、检测器和 21 天的示例数据，需要安装 Docker 和 Compose。

```sh
git clone https://github.com/youjin1ee/anomaly-detection-sidecar.git
cd anomaly-detection-sidecar/examples/compose
docker compose up -d

# 等待 4 条序列都变为 1
curl -Gs localhost:9090/api/v1/query --data-urlencode 'query=anomaly_detector_ready'

# 让请求量下降 15 分钟
curl -X POST 'localhost:9100/fault?kind=request_drop&seconds=900'

# 一两分钟后查看分数
curl -Gs localhost:9090/api/v1/query --data-urlencode 'query=anomaly_score{detector="request_rate_drop"}'
```

## 接入自己的 Prometheus

把 `examples/quickstart/config.yaml` 中的查询换成你的指标，然后运行：

```sh
docker compose down   # 仍在 examples/compose 中执行：停止演示环境，它占用同一个端口
cd ../quickstart
export METRICS_URL=http://host.docker.internal:9090   # 本机上的 Prometheus
docker compose run --rm detector validate --config /etc/anomaly-detection/config.yaml --check
docker compose up -d
```

`validate --check` 会检查能否连上 Prometheus，以及历史数据是否足够。Kubernetes 部署、认证配置以及不使用 Docker 的运行方式，请参阅[安装指南](docs/setup.md)。

## 需要多少历史数据？

默认模型需要 5 天。如果 Prometheus 中已经有这些数据，加载完成后就会开始打分。

| 模型 | 最少历史数据 | 启动时默认加载 |
|---|---|---|
| `ensemble`（默认） | 5 天 | 7 天 |
| `seasonal`，日周期 | 2 天 | 15 天 |
| `seasonal`，周周期 | 14 天 | 15 天 |
| `rcf` | 1061 个样本（1 分钟间隔约 18 小时） | 1 天 |
| `subpca` | 272 个样本（1 分钟间隔约 4.5 小时） | 1 天 |

数据不足时，`anomaly_detector_ready` 为 0，不会输出分数。加载时长由 `backfill` 设置，Prometheus 的数据保留时间需要覆盖这段时长。

## 配置

```yaml
datasource:
  url: http://prometheus:9090
detectors:
  - name: request_rate_drop
    query: sum(rate(http_requests_total[5m]))
    direction: below    # above | below | both
    min_expected: 1     # 预期流量低于该值时忽略下降
```

告警的写法和其他指标一样：

```yaml
groups:
  - name: anomaly-detection
    rules:
      - alert: MetricAnomaly
        expr: anomaly_tier >= 1   # 1: warning, 2: critical
        for: 3m
        labels: {severity: warning}
        annotations:
          summary: "{{ $labels.detector }} is outside its expected range"
```

| 指标 | 说明 |
|---|---|
| `anomaly_score` | 0（正常）到 1（异常） |
| `anomaly_tier` | 0 无，1 warning，2 critical |
| `anomaly_value`、`anomaly_expected` | 当前值和预期值 |
| `anomaly_detector_ready` | 正在打分时为 1 |

全部选项和指标见[参考文档](docs/reference.md)。

## 基准测试

在 NAB 数据集上，默认模型检出的异常数量与 rrcf 相近，误报约为其一半。

| NAB，warning 告警 | F1 | 检出的异常 | 每条序列每天误报 |
|---|---|---|---|
| **ensemble（默认）** | **0.374** | 63% | **0.16** |
| AWS RCF | 0.285 | 74% | 0.37 |
| seasonal | 0.284 | 51% | 0.24 |
| 静态阈值 | 0.282 | 23% | 0.03 |
| rrcf | 0.279 | 64% | 0.31 |
| Sub-PCA | 0.257 | 68% | 0.42 |

![F1 by data set and method](docs/assets/benchmark-f1.png)

各数据集的 F1，越高越好，横线为 95% 区间。

![Detection against false alerts](docs/assets/benchmark-tradeoff.png)

检出率与误报的关系，越靠左上越好。

其他数据集上的结果有好有坏。NAB 的 critical 告警与其他模型没有明显差别；在 SMD 全部 28 台机器的 warning 告警上，Sub-PCA 和静态阈值都优于默认模型。NAB 上 warning 告警的精确率也只有 0.27，告警规则需要按实际环境调整。选择默认模型时用到了 NAB、SMD 和 PSM，因此这些数字对它有利，而且其中不包含 LLM 指标。

处理一个样本的 CPU 时间，默认模型为 0.19 ms，rrcf 为 5.18 ms。完整结果和复现脚本见 [docs/benchmark.md](docs/benchmark.md)。

## 模型

`ensemble` 对 AWS Random Cut Forest、Sub-PCA 和根据历史值得出的正常范围的分数取平均，对有明显日周期的指标还会加入季节性模型。也可以单独使用 `seasonal`、`rcf`、`awsrcf`、`subpca` 或 `static`，`tspulse` 和 `toto` 仍处于实验阶段。详见[模型说明](docs/reference.md#models)。

## 局限

- 每条序列单独检测，不支持多指标联合检测和根因分析。
- 故障持续太久，模型会把它当成正常状态。
- 序列完全消失时不会有分数，请使用 `absent_over_time`。
- 状态只保存在内存中，重启后会重新加载历史数据。

## 文档

以下文档为英文。

- [安装指南](docs/setup.md)
- [参考文档](docs/reference.md)
- [基准测试](docs/benchmark.md)
- [设计](docs/design.md)

## 许可证

Apache-2.0，详见 [LICENSE](LICENSE)。
