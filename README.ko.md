# anomaly-detection-sidecar

[English](README.md) | 한국어 | [简体中文](README.zh-CN.md)

anomaly-detection-sidecar는 Prometheus에 이상 탐지를 더해 주는 사이드카입니다. 메트릭마다 평소 패턴을 학습하고, 알림에 바로 쓸 수 있는 이상 점수를 내보냅니다.

에러로 드러나지 않는 장애를 잡으려고 만들었습니다. 요청은 전부 200이고 지연 시간도 정상인데 LLM이 두 토큰만 답하고 끝나거나, 트래픽이 절반으로 줄어든 경우입니다.

```text
Prometheus  --- PromQL --->  anomaly-detection-sidecar  --- /metrics --->  Prometheus  --->  Alertmanager
```

- 메트릭마다 임계값을 정할 필요가 없습니다. Prometheus에 쌓인 기록으로 학습합니다.
- 새로 운영할 시스템이 없습니다. 점수도 일반 메트릭이라 쓰던 알림 규칙과 대시보드를 그대로 사용합니다.
- 알림은 warning과 critical 두 단계입니다. 심각한 경우에만 사람을 호출하도록 나눌 수 있습니다.
- VictoriaMetrics, Thanos, Mimir 등 Prometheus HTTP API를 지원하는 저장소에 연결할 수 있습니다.

## 빠른 시작

데모를 실행하면 Prometheus와 탐지기, 21일 치 예제 데이터가 함께 준비됩니다. Docker와 Compose가 필요합니다.

```sh
git clone https://github.com/youjin1ee/anomaly-detection-sidecar.git
cd anomaly-detection-sidecar/examples/compose
docker compose up -d

# 시계열 4개가 모두 1이 될 때까지 기다립니다
curl -Gs localhost:9090/api/v1/query --data-urlencode 'query=anomaly_detector_ready'

# 15분 동안 요청량을 떨어뜨립니다
curl -X POST 'localhost:9100/fault?kind=request_drop&seconds=900'

# 1~2분 뒤 점수를 확인합니다
curl -Gs localhost:9090/api/v1/query --data-urlencode 'query=anomaly_score{detector="request_rate_drop"}'
```

## 사용 중인 Prometheus에 연결하기

`examples/quickstart/config.yaml`의 쿼리를 원하는 메트릭으로 바꾼 다음 실행합니다.

```sh
docker compose down   # examples/compose에서 실행해 데모를 내립니다. 같은 포트를 사용합니다
cd ../quickstart
export METRICS_URL=http://host.docker.internal:9090   # 이 장비에서 실행 중인 Prometheus
docker compose run --rm detector validate --config /etc/anomaly-detection/config.yaml --check
docker compose up -d
```

`validate --check`는 Prometheus에 연결되는지, 점수를 내기에 충분한 기록이 있는지 확인합니다. Kubernetes 배포, 인증 설정, Docker 없이 실행하는 방법은 [설치 가이드](docs/setup.md)를 참고하세요.

## 기록이 얼마나 필요한가요?

기본 모델은 5일 치가 필요합니다. Prometheus에 이미 쌓여 있다면 불러온 뒤 바로 점수가 나옵니다.

| 모델 | 최소 기록 | 시작할 때 불러오는 기본 기간 |
|---|---|---|
| `ensemble` (기본) | 5일 | 7일 |
| `seasonal`, 하루 주기 | 2일 | 15일 |
| `seasonal`, 일주일 주기 | 14일 | 15일 |
| `rcf` | 샘플 1061개 (1분 간격이면 약 18시간) | 1일 |
| `subpca` | 샘플 272개 (1분 간격이면 약 4시간 반) | 1일 |

기록이 부족하면 `anomaly_detector_ready`가 0이고 점수가 나오지 않습니다. 불러올 기간은 `backfill`로 바꿀 수 있으며, Prometheus 보관 기간이 그보다 길어야 합니다.

## 설정

```yaml
datasource:
  url: http://prometheus:9090
detectors:
  - name: request_rate_drop
    query: sum(rate(http_requests_total[5m]))
    direction: below    # above | below | both
    min_expected: 1     # 예상 트래픽이 이보다 적으면 감소를 무시합니다
```

알림은 다른 메트릭과 똑같이 설정합니다.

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

| 메트릭 | 설명 |
|---|---|
| `anomaly_score` | 0(정상)부터 1(이상)까지의 점수 |
| `anomaly_tier` | 0 없음, 1 warning, 2 critical |
| `anomaly_value`, `anomaly_expected` | 현재 값과 예상 값 |
| `anomaly_detector_ready` | 점수를 내고 있으면 1 |

전체 옵션과 메트릭은 [레퍼런스](docs/reference.md)에 있습니다.

## 벤치마크

NAB 데이터셋에서 기본 모델은 rrcf와 비슷한 수의 이상을 잡으면서 헛알림은 절반 수준이었습니다.

| NAB, warning 알림 | F1 | 잡은 이상 | 시계열당 하루 헛알림 |
|---|---|---|---|
| **ensemble (기본)** | **0.374** | 63% | **0.16** |
| AWS RCF | 0.285 | 74% | 0.37 |
| seasonal | 0.284 | 51% | 0.24 |
| 고정 임계값 | 0.282 | 23% | 0.03 |
| rrcf | 0.279 | 64% | 0.31 |
| Sub-PCA | 0.257 | 68% | 0.42 |

![F1 by data set and method](docs/assets/benchmark-f1.png)

데이터셋별 F1입니다. 높을수록 좋고, 가로선은 95% 구간입니다.

![Detection against false alerts](docs/assets/benchmark-tradeoff.png)

잡은 이상과 헛알림을 함께 나타낸 그래프입니다. 왼쪽 위에 있을수록 좋습니다.

다른 데이터셋에서는 결과가 엇갈립니다. NAB의 critical 알림은 다른 모델과 차이가 없었고, SMD 28대 전체의 warning 알림은 Sub-PCA와 고정 임계값이 더 좋았습니다. NAB의 warning 알림도 정밀도는 0.27이므로 알림 규칙은 환경에 맞게 조정해야 합니다. 기본 모델을 고를 때 NAB, SMD, PSM을 사용했기 때문에 기본 모델에 유리한 수치이고, LLM 메트릭은 포함되어 있지 않습니다.

샘플 하나를 처리하는 데 드는 CPU 시간은 기본 모델이 0.19ms, rrcf가 5.18ms입니다. 전체 결과와 재현 스크립트는 [docs/benchmark.md](docs/benchmark.md)에 있습니다.

## 모델

`ensemble`은 AWS Random Cut Forest, Sub-PCA, 과거 값으로 정한 정상 범위의 점수를 평균합니다. 하루 주기가 뚜렷한 메트릭에는 계절성 모델도 더합니다. `seasonal`, `rcf`, `awsrcf`, `subpca`, `static` 중 하나만 골라 쓸 수도 있고, `tspulse`와 `toto`는 실험 단계입니다. 자세한 내용은 [모델 설명](docs/reference.md#models)을 참고하세요.

## 한계

- 시계열을 하나씩 따로 봅니다. 여러 메트릭을 묶은 탐지나 원인 분석은 지원하지 않습니다.
- 장애가 오래 이어지면 그 상태를 정상으로 학습합니다.
- 시계열이 아예 사라지면 점수가 나오지 않습니다. 이때는 `absent_over_time`을 사용하세요.
- 상태를 메모리에만 두기 때문에 재시작하면 기록을 다시 불러옵니다.

## 문서

아래 문서는 영어로 작성되어 있습니다.

- [설치 가이드](docs/setup.md)
- [레퍼런스](docs/reference.md)
- [벤치마크](docs/benchmark.md)
- [설계](docs/design.md)

## 라이선스

Apache-2.0. 자세한 내용은 [LICENSE](LICENSE)를 참고하세요.
