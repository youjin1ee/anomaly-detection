# anomaly-detection

HTTP 응답은 전부 200인데 LLM 출력 길이가 급감하는 것처럼, 조용히 지나가는 장애를 잡기 위한 Prometheus 사이드카입니다.

[English](README.md) | 한국어 | [简体中文](README.zh-CN.md)

## 하는 일

PromQL 쿼리를 실행하고 반환된 시계열마다 모델을 하나씩 두고 `anomaly_score`를 일반 Prometheus 메트릭으로 내보냅니다. 다른 메트릭과 똑같이 수집해서 알림을 걸면 됩니다. 얼마가 너무 낮은 값인지가 시간대나 그 시계열의 평소 움직임에 따라 달라서 고정 임계값 하나를 정하기 어려운 지표를 위해 만들었습니다. Prometheus, VictoriaMetrics, Thanos, Mimir처럼 Prometheus HTTP API를 제공하는 저장소라면 읽을 수 있습니다.

```text
 Prometheus-compatible API          anomaly-detection                    your store
 (query_range at start,    --->  one model per series      --->   scrapes /metrics
  instant query every            score, expected, band             alerts on anomaly_score
  interval)
```

쿼리가 실패하거나 결과가 비어 있어도 0으로 바꾸지 않습니다.

## 데모 실행

Docker와 Compose가 필요합니다. 공개된 컨테이너 이미지가 아직 없어서 처음 실행할 때 이미지를 빌드합니다. 생성기, Prometheus, 탐지기가 하나씩 뜨고 21일 치 합성 이력이 들어 있습니다.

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

데모는 로컬 루프백 포트 9090, 9100, 8080을 씁니다.

## 내 저장소에 연결

```sh
docker compose down -v   # stop the demo, it uses port 8080 too
cd ../quickstart
# Edit config.yaml: replace the query with one of your own metrics.
export METRICS_URL=http://host.docker.internal:9090   # a store on this machine
docker compose build
docker compose run --rm detector validate --config /etc/anomaly-detection/config.yaml --check
docker compose up -d
```

`validate --check`는 읽기만 합니다. 탐지기마다 저장소가 응답하는지, 이력이 충분한지, 점수가 대략 언제부터 나오는지 알려 줍니다. Linux에서는 `127.0.0.1`에서만 수신하는 저장소에는 이 방식으로 접속할 수 없습니다. 이 경우와 Kubernetes, Python 체크아웃 실행, 인증, 문제 해결은 [설치 가이드](docs/setup.md)에 있습니다.

## 필요한 이력 길이

모델은 표본이 충분히 쌓이기 전에는 **점수를 내지 않습니다.** 탐지기는 시작할 때 저장소에서 이력을 읽으므로, **저장소에 이미 이력이 있으면 기다릴 필요가 없습니다.** 표본 수는 기본값 `interval: 60s` 기준입니다.

| 모델 (`model:`) | 첫 점수까지 최소 이력 | 권장 `backfill` | 기본 `backfill` |
|---|---|---|---|
| `ensemble` (`model` 항목 없음) | **5일** (표본 7201개) | `7d` | `7d` |
| `seasonal`, 일 단위 | **2일** (표본 2873개) | `7d` | `15d` |
| `seasonal`, 주 단위만 | **14일** (표본 20153개) | `15d` 이상 | `15d` |
| `awsrcf` (JVM 필요) | 표본 65개 (65m) | `1d` | `1d` |
| `rcf` | 표본 1061개 (17h41m) | `1d` | `1d` |
| `subpca` | 표본 272개 (4h32m) | `1d` | `1d` |
| `static` | 표본 1개 | 제한 없음 | `1d` |

- **최소 이력보다 적으면** 해당 시계열에는 `anomaly_score`가 없고 `anomaly_detector_ready`가 0입니다. 실시간 표본으로 계속 학습하지만 아무것도 저장하지 않으므로, 재시작하면 `backfill`로 읽는 만큼에서 다시 시작합니다.
- **저장소의 보관 기간은 backfill 이상이어야 합니다.** Prometheus 기본 보관 기간은 15일입니다.
- `defaults.backfill`을 지정하면 마지막 열의 기본값을 모두 덮어씁니다.

자세한 내용은 [설치 가이드](docs/setup.md#how-much-history-do-i-need)에 있습니다.

## 벤치마크

**NAB 데이터셋의 warning 알림 기준으로, 기본 앙상블은 rrcf와 비슷한 비율의 이상을 탐지하면서(63% 대 64%) 헛알림은 약 절반 수준입니다(시계열당 하루 0.16건 대 0.31건).** 다른 데이터셋과 critical 알림에서는 결과가 엇갈리며, 자세한 내용은 아래에 정리했습니다.

기본값인 `ensemble`을 단일 모델들과 공개 데이터셋 3개에서 비교했습니다. 표본을 하나씩 순서대로 재생했습니다. warning 알림은 점수 0.5 이상, critical 알림은 0.9 이상입니다. 여기서는 표본 3개가 연속으로 넘어야 알림 1건입니다.

![F1 by data set and method](docs/assets/benchmark-f1.png)

오른쪽에 있을수록 좋습니다. 가로선은 95% 구간이며, 많이 겹치면 실제 차이가 아닐 수 있습니다. 채운 점은 규칙 층을 적용한 결과, 빈 점은 적용하지 않은 결과입니다.

![Detection against false alerts](docs/assets/benchmark-tradeoff.png)

왼쪽 위에 있을수록 좋습니다. 이벤트를 더 많이 찾고 헛알림은 적다는 뜻입니다. 칸마다 가로축 눈금이 다르므로 같은 칸 안에서만 비교하세요.

NAB warning 알림 (시계열 56개, 라벨된 이벤트 100건):

| 방법 | F1 [95% 구간] | 탐지한 이벤트 비율 (재현율) | 시계열당 하루 헛알림 |
|---|---|---|---|
| **ensemble (기본값)** | **0.374** [0.318, 0.451] | 0.633 | 0.161 |
| AWS RCF | 0.285 [0.240, 0.344] | 0.740 | 0.365 |
| rrcf | 0.279 [0.233, 0.333] | 0.643 | 0.311 |
| Sub-PCA | 0.257 [0.213, 0.315] | 0.680 | 0.416 |
| seasonal | 0.284 [0.231, 0.348] | 0.510 | 0.237 |
| 고정 임계값 | 0.282 [0.204, 0.370] | 0.230 | 0.033 |

이 비교에서는 기본값의 F1이 6개 방법 중 가장 높습니다. 재현율은 rrcf와 비슷한데 헛알림은 절반 정도입니다. AWS RCF와 Sub-PCA는 이벤트를 더 많이 찾지만 헛알림도 더 많고 고정 임계값은 헛알림이 훨씬 적지만 찾는 이벤트도 훨씬 적습니다. 절대 수치는 낮습니다. 정밀도가 0.27이라 warning 알림 대부분은 라벨된 이벤트와 맞지 않습니다.

**모든 경우에 더 낫지는 않습니다.**

- NAB critical 알림은 나머지 5개 방법 모두와 차이가 없습니다.
- SMD critical 알림(머신 6대와 28대)과 SMD 28대 warning 알림에서는 Sub-PCA가 앞섭니다.
- SMD 28대 warning 알림에서는 고정 임계값이 앞섭니다.
- PSM critical 알림에서는 rrcf, Sub-PCA, AWS RCF, seasonal의 점추정치가 더 높습니다(PSM은 머신 1대라 구간이 없습니다).
- 모든 방법이 알림을 낼 수 있는 NAB 파일 46개만 보면(결과를 본 뒤에 확인했습니다), 고정 임계값 대비 warning 알림 우위는 더 이상 유의하지 않습니다.
- **독립된 데이터로 한 평가(out-of-sample)가 아닙니다.** 기본 설정은 이 데이터셋들을 일부 사용해 골랐으므로 기본값에 유리합니다.
- 이 데이터셋들은 Prometheus 서비스 메트릭이 아니고 위에서 말한 조용한 장애는 이 벤치마크로 검증하지 않았습니다.
- 여기서 단일 모델은 그 모델 하나만 멤버로 둔 앙상블이라 보정과 알림 규칙이 같습니다. 사이드카의 `model: rcf`, `model: seasonal`과는 다릅니다.

표본당 CPU 시간은 ensemble 0.194 ms, rrcf 5.18 ms입니다(1분 간격 SMD 시계열 1개, ARM64 Linux, CPU만 사용). 전체 표, 방법, 재현 절차는 [docs/benchmark.md](docs/benchmark.md)에 있습니다.

## 설정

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

주요 메트릭입니다. 모두 `detector` 라벨과 원본 시계열의 라벨이 붙습니다.

| 메트릭 | 의미 |
|---|---|
| `anomaly_score` | 0은 정상, 1은 확실한 이상 |
| `anomaly_tier` | ensemble만 해당. 0 없음, 1 warning 알림, 2 critical 알림 |
| `anomaly_value`, `anomaly_expected` | 점수를 매긴 값과 모델의 예상값 |
| `anomaly_upper_band`, `anomaly_lower_band` | 예상 범위. 범위를 내는 모델만 해당(ensemble은 없음) |
| `anomaly_detector_ready` | 점수가 나오면 1, 준비 중이거나 새 값이 없으면 0 |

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

새 값이 없는 시계열은 내보내지 않으므로, 값이 끊긴 경우에도 알림을 걸어야 합니다. 전체 옵션, 메트릭, 알림 규칙은 [레퍼런스](docs/reference.md)에 있습니다.

## 모델

기본값 `ensemble`은 AWS Random Cut Forest, Sub-PCA, 워밍업 데이터에서 잡은 상하한의 점수를 보정해 평균합니다. 일 주기가 있는 시계열에는 계절성 모델도 평균에 넣습니다. `seasonal`, `rcf`, `subpca`, `awsrcf`, `static`이나 실험 단계인 `tspulse`, `toto` 중 하나만 골라 쓸 수도 있습니다. [모델 설명](docs/reference.md#models)을 참고하세요.

## 한계

- 시계열 하나에 모델 하나입니다. 다변량 탐지와 원인 분석은 하지 않습니다.
- 상태를 저장하지 않습니다. 재시작하면 backfill을 다시 읽습니다.
- 장애가 오래 지속되면 그 상태를 정상으로 학습합니다.
- 시계열이 사라지는 것은 이상으로 보고하지 않습니다. `absent_over_time`을 쓰세요.
- 점수는 확률이 아닙니다. 임계값은 자신의 데이터로 확인하세요.
- AWS RCF 멤버는 JVM이 필요합니다. 컨테이너 이미지에는 들어 있습니다.
- `/metrics`에는 인증이 없습니다.

전체 목록은 [레퍼런스](docs/reference.md#limitations)에 있습니다.

## 문서

- [설치 가이드](docs/setup.md): Docker, Kubernetes, Python, 저장소 설정, 문제 해결
- [레퍼런스](docs/reference.md): 설정, 모델, 메트릭, 알림
- [벤치마크](docs/benchmark.md), [평가 방법과 도구](docs/evaluation.md)
- [설계 노트](docs/design.md) (`docs/results/`의 일부 결과 문서는 한국어입니다)

연결된 문서는 영어입니다.

## 라이선스

Apache-2.0, [LICENSE](LICENSE)를 참고하세요.
